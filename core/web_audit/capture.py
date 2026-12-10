"""Plan evidence collection and store immutable, checksummed artifacts."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urlsplit
from uuid import uuid4


KINDS = frozenset(("http", "html", "rendered_dom", "screenshot", "file"))


def scoped_url(url, scope):
    parsed = urlsplit(url)
    allowed = {host.casefold() for host in scope["allowed_hosts"]}
    if (parsed.scheme not in {"http", "https"} or parsed.hostname not in allowed
            or parsed.username is not None or parsed.password is not None
            or parsed.fragment or "\\" in url):
        raise ValueError(f"URL outside capture scope: {url!r}")
    default_port = 443 if parsed.scheme == "https" else 80
    if (parsed.port or default_port) not in scope.get("allowed_ports", [default_port]):
        raise ValueError("URL port outside capture scope")
    path = unquote(parsed.path or "/")
    if "%" in path or chr(92) in path or any(part in {".", ".."} for part in path.split("/")):
        raise ValueError("Ambiguous URL path")
    prefixes = scope.get("path_prefixes", ["/"])
    if not any(path == prefix.rstrip("/") or path.startswith(prefix.rstrip("/") + "/") for prefix in prefixes):
        raise ValueError("URL path outside capture scope")
    return url


def plan(requests, scope):
    merged = {}
    for item in requests:
        url = scoped_url(item["url"], scope)
        profile = item.get("profile", "default")
        kinds = set(item["kinds"])
        if not isinstance(profile, str) or not profile or not kinds or not kinds <= KINDS:
            raise ValueError("Invalid capture profile or evidence kinds")
        merged.setdefault((url, profile), set()).update(kinds)
    if not merged:
        raise ValueError("Capture requires at least one URL")
    return [{"url": url, "profile": profile, "kinds": sorted(kinds)}
            for (url, profile), kinds in sorted(merged.items())]


def _hash(data):
    return sha256(data).hexdigest()


def put_blob(root, data):
    checksum = _hash(data)
    folder = Path(root) / "artifacts"
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / checksum
    try:
        read_blob(root, checksum)
    except (OSError, ValueError):
        with NamedTemporaryFile(dir=folder, delete=False) as handle:
            handle.write(data)
        try:
            os.replace(handle.name, destination)
        finally:
            Path(handle.name).unlink(missing_ok=True)
    return checksum


def read_blob(root, checksum):
    if not isinstance(checksum, str) or len(checksum) != 64 or any(ch not in "0123456789abcdef" for ch in checksum):
        raise ValueError("Invalid artifact checksum")
    data = (Path(root) / "artifacts" / checksum).read_bytes()
    if _hash(data) != checksum:
        raise ValueError("Artifact checksum mismatch")
    return data


def _reusable(row, scope, item, kind, now):
    if any(row.get(key) != scope[key] for key in ("site_id", "environment")):
        return False
    if any(row.get(key) != item[key] for key in ("url", "profile")) or row.get("kind") != kind:
        return False
    if scope.get("revision") and scope["revision"] != row.get("revision"):
        return False
    try:
        stamp = datetime.fromisoformat(row["captured_at"])
    except (KeyError, TypeError, ValueError):
        return False
    if stamp.tzinfo is None or stamp > now:
        return False
    if scope.get("max_age_seconds") is not None:
        return (now - stamp).total_seconds() <= scope["max_age_seconds"]
    return bool(scope.get("revision") or row.get("run_id") == scope["run_id"])


def collect_snapshot(root, scope, requirements, collect, prior=(), *, now=None,
                     max_artifact_bytes=2_000_000, checkpoint=None, historical=(), historical_max_age_seconds=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None or max_artifact_bytes < 1:
        raise ValueError("Capture requires an aware clock and a positive artifact limit")
    prior_by_page = {}
    for previous in prior:
        prior_by_page.setdefault((previous.get("url"), previous.get("profile")), []).append(previous)
    historical_by_page = {}
    historical_scope = scope
    if historical_max_age_seconds is not None:
        scope_age = scope.get("max_age_seconds")
        age = historical_max_age_seconds if scope_age is None else min(scope_age, historical_max_age_seconds)
        historical_scope = {**scope, "max_age_seconds": age}
        for previous in historical:
            historical_by_page.setdefault((previous["url"], previous["profile"]), []).append(previous)
    records, gaps = [], []
    requests = plan(requirements, scope)
    for item in requests:
        page = (item["url"], item["profile"])
        compatible = prior_by_page.get(page, ())
        older = historical_by_page.get(page, ())
        if checkpoint is not None:
            def capture_item():
                return collect_snapshot(root, scope, [item], collect, compatible, now=now,
                                        max_artifact_bytes=max_artifact_bytes, historical=older,
                                        historical_max_age_seconds=historical_max_age_seconds)

            saved = checkpoint("capture", item, capture_item)
            records.extend(saved["artifacts"])
            gaps.extend(saved["gaps"])
            continue
        candidates = [(row, scope) for row in compatible]
        candidates.extend((row, historical_scope) for row in older)
        reuse = {}
        for kind in item["kinds"]:
            for row, reuse_scope in candidates:
                if _reusable(row, reuse_scope, item, kind, now):
                    try:
                        data = read_blob(root, row["sha256"])
                    except (OSError, ValueError, KeyError):
                        continue
                    if len(data) <= max_artifact_bytes:
                        reuse[kind] = row
                        break

        missing = set(item["kinds"]) - reuse.keys()
        if {"html", "rendered_dom"} <= set(item["kinds"]):
            html_origin = reuse.get("html", {}).get("collection_id")
            dom_origin = reuse.get("rendered_dom", {}).get("collection_id")
            if not html_origin or html_origin != dom_origin:
                # Keep source HTML and DOM from the same browser navigation.
                missing.update(("html", "rendered_dom"))
                reuse.pop("html", None)
                reuse.pop("rendered_dom", None)
        collection_id = uuid4().hex if missing else None
        try:
            fresh = collect(item["url"], item["profile"], sorted(missing)) if missing else {}
        except (OSError, TimeoutError, ValueError):
            fresh = {}
        for kind in item["kinds"]:
            if kind in reuse:
                records.append(reuse[kind])
                continue
            data = fresh.get(kind)
            if not isinstance(data, bytes) or len(data) > max_artifact_bytes:
                gaps.append({"url": item["url"], "profile": item["profile"],
                             "kind": kind, "reason": "capture_missing"})
                continue
            records.append({
                "site_id": scope["site_id"], "environment": scope["environment"],
                "revision": scope.get("revision"), "run_id": scope["run_id"],
                "captured_at": now.isoformat(), "url": item["url"], "profile": item["profile"],
                "kind": kind, "collection_id": collection_id, "sha256": put_blob(root, data),
            })
    manifest = {"schema_version": 1, "scope": scope, "published_at": now.isoformat(),
                "requested": requests, "artifacts": records, "gaps": gaps}
    return {**manifest, "snapshot_ref": snapshot_ref(manifest)}


def snapshot_ref(manifest):
    return _hash(json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode("utf-8"))
