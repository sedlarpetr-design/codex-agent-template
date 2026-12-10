"""Build an observed, bounded site inventory for WEB-MAP-00."""

from collections import deque
from datetime import datetime, timezone
import json
import re
from urllib.parse import urldefrag, urljoin
from xml.etree import ElementTree

from bs4 import BeautifulSoup
from bs4.exceptions import ParserRejectedMarkup

from .base import evaluate_sitemap_xml
from .capture import put_blob, scoped_url


class MappingErrorLimit(ValueError):
    def __init__(self, count, limit, last_reason):
        super().__init__("Mapping error limit reached")
        self.details = {"error_count": count, "error_limit": limit, "last_reason": last_reason}


def discover_map(root, scope, seeds, fetch, *, sitemaps=(), max_pages=50, error_limit=None, checkpoint=None):
    if not seeds or max_pages < 1:
        raise ValueError("Mapping requires an explicit seed and positive page limit")
    pending = deque()
    seen = set()
    rows, artifacts, unavailable = [], [], []
    recoverable_errors = 0
    truncated = False

    def add(url, source):
        nonlocal truncated
        try:
            url = scoped_url(urldefrag(url)[0], scope)
        except ValueError:
            return
        if url in seen:
            return
        if len(seen) == max_pages:
            truncated = True
            return
        seen.add(url)
        pending.append((url, source))

    for seed in seeds:
        add(scoped_url(seed, scope), "seed")
    if len(sitemaps) > 10:
        raise ValueError("Supply at most ten sitemap URLs")
    sitemap_queue = deque(sitemaps)
    visited_sitemaps, missing_sitemaps = [], []
    while sitemap_queue and len(visited_sitemaps) < 10:
        url = sitemap_queue.popleft()
        if url in visited_sitemaps:
            continue
        try:
            scoped_url(url, scope)
        except ValueError:
            continue
        visited_sitemaps.append(url)
        result = read_sitemap(scope, url, fetch) if checkpoint is None else checkpoint(
            "sitemap", url, lambda: read_sitemap(scope, url, fetch),
        )
        if result is None or result.get("missing"):
            unavailable.append(url)
            if result is not None:
                missing_sitemaps.append(url)
        elif result["is_index"]:
            sitemap_queue.extend(result["links"][:10])
        else:
            for target in result["links"]:
                add(target, url)

    while pending:
        url, source = pending.popleft()
        result = observe_page(root, scope, url, fetch) if checkpoint is None else checkpoint(
            "url", url, lambda: observe_page(root, scope, url, fetch),
        )
        row = {**result["row"], "source": source}
        rows.append(row)
        if artifact := result.get("artifact"):
            artifacts.append(artifact)
        if "html_gap" in row:
            unavailable.append(url)
            if row["severity"] == "warning":
                recoverable_errors += 1
                if error_limit is not None and recoverable_errors >= error_limit:
                    raise MappingErrorLimit(recoverable_errors, error_limit, row["html_gap"])
        for target in result["discovered"]:
            add(target, url)
    return {"inventory": rows, "artifacts": artifacts,
            "coverage": {"observed": len(rows), "page_limit": max_pages,
                         "limit_reached": len(seen) == max_pages, "truncated": truncated, "unavailable": unavailable,
                         "recoverable_errors": recoverable_errors,
                         "sitemaps": visited_sitemaps, "missing_sitemaps": missing_sitemaps,
                         "sitemap_limit_reached": bool(sitemap_queue)}}

def read_sitemap(scope, url, fetch):
    try:
        data = fetch(scope, url, ("http", "file"))
        metadata = json.loads(data["http"])
        if metadata["status"] in {404, 410}:
            return {"missing": True}
        raw = data.get("file", b"")
        verdict, links = evaluate_sitemap_xml(metadata["status"], raw)
        if verdict == "PASS":
            return {"links": links,
                    "is_index": ElementTree.fromstring(raw).tag.rsplit("}", 1)[-1] == "sitemapindex"}
    except (KeyError, ValueError, OSError, ElementTree.ParseError):
        pass
    return None


def _variant_options(page, selector, pattern):
    values = set()
    unresolved = False
    for control in page.select(selector):
        options = [option for option in control.select("option") if not option.has_attr("disabled")]
        codes = set()
        for option in options:
            raw = option.get("value", option.get_text(strip=True)).strip()
            if pattern.fullmatch(raw):
                codes.add(raw)
            elif raw:
                unresolved = True
        values.update(codes)
        unresolved |= not codes
    return values, unresolved


def _variant_signals(page, headers):
    language_tag = re.compile(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})*", re.IGNORECASE)
    currency_code = re.compile(r"[A-Z]{3}")
    languages, unknown_languages = _variant_options(
        page, 'select[name="language" i],select[name="locale" i],select[data-language-switcher]', language_tag,
    )
    currencies, unknown_currencies = _variant_options(
        page, 'select[name="currency" i],select[data-currency-switcher]', currency_code,
    )
    unknown_languages |= page.select_one("[data-language-switcher]:not(select)") is not None
    unknown_currencies |= page.select_one("[data-currency-switcher]:not(select)") is not None
    declared = page.html.get("lang", "") if page.html else ""
    languages.add(declared.strip())
    languages.update(tag.strip() for tag in headers.get("content-language", "").split(","))
    languages.update(link["hreflang"].strip() for link in page.select("link[hreflang],a[hreflang]"))
    for element in page.select('[itemprop="priceCurrency"],[property="product:price:currency"],'
                               '[property="og:price:currency"],[data-currency]'):
        currencies.add(element.get("data-currency") or element.get("content") or element.get_text(strip=True))
    for script in page.select('script[type="application/ld+json"]'):
        try:
            nodes = [json.loads(script.string or "")]
        except (ValueError, RecursionError):
            continue
        while nodes:
            node = nodes.pop()
            if isinstance(node, dict):
                if isinstance(node.get("priceCurrency"), str):
                    currencies.add(node["priceCurrency"])
                nodes.extend(node.values())
            elif isinstance(node, list):
                nodes.extend(node)
    return {
        "languages": sorted({tag.lower() for tag in languages if language_tag.fullmatch(tag)
                             and tag.lower() not in {"und", "mul", "zxx", "mis"}}),
        "currencies": sorted({code.strip() for code in currencies if currency_code.fullmatch(code.strip())}),
        "unresolved": [kind for kind, unknown in (("languages", unknown_languages), ("currencies", unknown_currencies))
                       if unknown],
    }


def observe_page(root, scope, url, fetch):
    try:
        data = fetch(scope, url, ("http", "html"))
        metadata = json.loads(data["http"])
        final = scoped_url(metadata["final_url"], scope)
        status = metadata["status"]
    except (KeyError, ValueError, OSError):
        return {"row": {"url": url, "status": "unobserved", "html_gap": "fetch_failed",
                        "severity": "warning"}, "discovered": []}
    row = {"url": url, "status": status, "final_url": final}
    if metadata.get("redirects"):
        row["redirects"] = metadata["redirects"]
    result = {"row": row, "discovered": []}

    def gap(reason, severity="warning"):
        row.update(html_gap=reason, severity=severity)
        return result

    raw = data.get("html")
    content_type = metadata.get("headers", {}).get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type and content_type not in {"text/html", "application/xhtml+xml"}:
        return gap("non_html_content_type", "info")
    if not isinstance(raw, bytes):
        if 200 <= status < 300:
            return gap("html_missing")
        if status >= 500 or status == 429:
            return gap("http_unavailable")
        return result
    try:
        page = BeautifulSoup(raw, "html.parser")
    except ParserRejectedMarkup:
        return gap("html_parser_rejected")
    links = []
    for anchor in page.find_all("a", href=True):
        target = urldefrag(urljoin(final, anchor["href"]))[0]
        try:
            scoped_url(target, scope)
        except ValueError:
            continue
        links.append(target)
    row["links"] = sorted(set(links))
    row["html_lang"] = page.html.get("lang", "").strip() if page.html else ""
    if 200 <= status < 300:
        row["variants"] = _variant_signals(page, metadata.get("headers", {}))
    row["observed_features"] = [
        feature for feature, selector in (
            ("form", "form"), ("search", 'input[type="search"],[role="search"]'),
            ("headings", "h1,h2,h3,h4,h5,h6"), ("main_content", "main,[role=main]"),
        ) if page.select_one(selector) is not None
    ]
    row["alternates"] = [
        {"language": link["hreflang"].strip(), "url": urldefrag(urljoin(final, link["href"]))[0]}
        for link in page.select('link[rel~="alternate"][hreflang][href]')
    ]
    row["hreflang"] = {link["language"]: link["url"] for link in row["alternates"]}
    result["discovered"] = [*links, *(link["url"] for link in row["alternates"])]
    result["artifact"] = {
        "url": url, "kind": "html", "profile": "default", "sha256": put_blob(root, raw),
        "site_id": scope["site_id"], "environment": scope["environment"], "run_id": scope["run_id"],
        "revision": scope.get("revision"), "captured_at": datetime.now(timezone.utc).isoformat(),
    }
    return result
