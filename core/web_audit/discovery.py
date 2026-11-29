"""Build an observed, bounded site inventory for WEB-MAP-00."""

from collections import deque
from datetime import datetime, timezone
import json
from urllib.parse import urldefrag, urljoin

from bs4 import BeautifulSoup

from .base import evaluate_sitemap_xml
from .capture import put_blob, scoped_url


def discover_map(root, scope, seeds, fetch, *, sitemaps=(), max_pages=50):
    if not seeds or max_pages < 1:
        raise ValueError("Mapping requires an explicit seed and positive page limit")
    pending = deque()
    seen = set()
    rows, artifacts, unavailable = [], [], []

    def add(url, source):
        try:
            url = scoped_url(urldefrag(url)[0], scope)
        except ValueError:
            return
        if url not in seen and len(seen) < max_pages:
            seen.add(url)
            pending.append((url, source))

    for seed in seeds:
        add(scoped_url(seed, scope), "seed")
    if len(sitemaps) > 10:
        raise ValueError("Supply at most ten sitemap URLs")
    for url in sitemaps:
        scoped_url(url, scope)
        try:
            data = fetch(scope, url, ("http", "file"))
            metadata = json.loads(data["http"])
            verdict, links = evaluate_sitemap_xml(metadata["status"], data.get("file", b""))
        except (KeyError, ValueError, OSError):
            verdict, links = "FAIL", []
        if verdict != "PASS":
            unavailable.append(url)
        for target in links:
            add(target, url)

    cap_at = datetime.now(timezone.utc).isoformat()
    while pending:
        url, source = pending.popleft()
        try:
            data = fetch(scope, url, ("http", "html"))
            metadata = json.loads(data["http"])
            final = scoped_url(metadata["final_url"], scope)
            status = metadata["status"]
        except (KeyError, ValueError, OSError):
            unavailable.append(url)
            rows.append({"url": url, "source": source, "status": "unobserved"})
            continue
        row = {"url": url, "source": source, "status": status, "final_url": final}
        if isinstance(data.get("html"), bytes):
            raw = data["html"]
            page = BeautifulSoup(raw, "html.parser")
            links = []
            for anchor in page.find_all("a", href=True):
                target = urldefrag(urljoin(final, anchor["href"]))[0]
                try:
                    scoped_url(target, scope)
                except ValueError:
                    continue
                links.append(target)
                add(target, url)
            row["links"] = sorted(set(links))
            row["hreflang"] = {
                link["hreflang"]: urljoin(final, link["href"])
                for link in page.find_all("link", href=True, hreflang=True)
            }
            artifacts.append({
                "url": url, "kind": "html", "profile": "default", "sha256": put_blob(root, raw),
                "site_id": scope["site_id"], "environment": scope["environment"], "run_id": scope["run_id"],
                "revision": scope.get("revision"), "captured_at": cap_at,
            })
        elif 200 <= status < 300:
            unavailable.append(url)
        rows.append(row)
    return {"inventory": rows, "artifacts": artifacts,
            "coverage": {"observed": len(rows), "page_limit": max_pages,
                         "limit_reached": len(seen) == max_pages, "unavailable": unavailable,
                         "sitemaps": list(sitemaps)}}
