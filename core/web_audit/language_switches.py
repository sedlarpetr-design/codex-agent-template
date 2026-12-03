"""Exercise the language switcher for every eligible URL in a pinned snapshot."""

import json
from urllib.parse import urldefrag, urljoin

from .capture import put_blob, read_blob, scoped_url
from .transport import browser_collect


def verify_mapped_switches(descriptor, manifest, root):
    from bs4 import BeautifulSoup
    from bs4.exceptions import ParserRejectedMarkup

    scope = manifest["scope"]
    settings = descriptor["expected"]
    languages = set(scope.get("content_languages", ()))
    selector = scope.get("content_selector", "main")
    profile = descriptor["profile"]
    options = scope.get("browser_profiles", {}).get(profile, {})
    if not (scope.get("map_ref") or scope.get("setup_ref")) or len(languages) < 2:
        raise ValueError("Mapped language switching requires a pinned map and explicit languages")

    documents = {}
    incomplete = [gap["url"] for gap in manifest.get("gaps", ())
                  if gap["kind"] == "html" and gap["profile"] == "default"]
    for row in manifest["artifacts"]:
        if row["profile"] != "default" or row["kind"] != "html":
            continue
        try:
            page = BeautifulSoup(read_blob(root, row["sha256"]), "html.parser")
            if not page.select_one(selector):
                continue
        except (OSError, ValueError, ParserRejectedMarkup):
            incomplete.append(row["url"])
            continue
        links = {
            item["hreflang"].strip().lower().split("-", 1)[0]: urldefrag(urljoin(row["url"], item["href"]))[0]
            for item in page.select('link[rel~="alternate"][hreflang][href]')
        }
        language = (page.html.get("lang", "") if page.html else "").lower().split("-", 1)[0]
        if language not in languages:
            incomplete.append(row["url"])
            continue
        documents[row["url"]] = (language, links, row["sha256"])

    records = []
    for url, (language, links, digest) in sorted(documents.items()):
        targets = {code: links.get(code) for code in sorted(languages - {language})}
        pending = {}
        for code, target in targets.items():
            row = {"url": url, "source_language": language, "target_language": code,
                   "target_url": target, "evidence": [f"artifact://sha256/{digest}"]}
            if not target:
                records.append({**row, "state": "NEOVĚŘENO", "reason": "missing_expected_language_target"})
                continue
            try:
                scoped_url(target, scope)
            except ValueError:
                records.append({**row, "state": "NEOVĚŘENO", "reason": "target_outside_scope"})
                continue
            pending[code] = row
        if not pending:
            continue
        failure = {}
        captured = browser_collect(
            scope, url, (), engine=options.get("engine", "chromium"), viewport=options.get("viewport"),
            timeout=30, observe=lambda page, context: _switch_directions(page, url, pending, settings, selector),
            on_error=lambda error: failure.update(_browser_error(error)),
        )
        browser_rows = json.loads(captured["language_switches"]) if captured.get("language_switches") else {}
        browser_ref = "artifact://sha256/" + put_blob(root, captured["language_switches"]) if browser_rows else None
        for code, row in pending.items():
            measured = browser_rows.get(code)
            if measured is None:
                records.append({**row, "state": "NEOVĚŘENO", "reason": "browser_evidence_missing", **failure})
                continue
            records.append({**row, **measured, "evidence": row["evidence"] + [browser_ref]})

    evidence = list(dict.fromkeys(ref for row in records for ref in row["evidence"]))
    observations = {}
    for key, outcome in (("C1", "direction"), ("C2", "equivalent")):
        failed = any(row["state"] == "NESPLNĚNO" and not row.get(outcome, False) for row in records)
        unknown = bool(incomplete) or any(row["state"] == "NEOVĚŘENO" for row in records)
        observations[key] = {"complete": bool(evidence and (failed or not unknown)), "actual": not failed,
                             "evidence": evidence, "coverage": {"examined_pages": len(documents),
                             "unverified_sources": sorted(set(incomplete)), "directions": records}}
    return observations


def _browser_error(error):
    return {"error_type": type(error).__name__, "detail": str(error).splitlines()[0][:300] if str(error) else ""}


def _switch_directions(page, source_url, pending, settings, content_selector):
    from playwright.sync_api import Error

    output = {}
    for code, row in pending.items():
        try:
            output[code] = _switch_direction(page, source_url, code, row, settings, content_selector)
        except Error as error:
            output[code] = {"state": "NEOVĚŘENO", "reason": "browser_evidence_missing", **_browser_error(error)}
    return {"language_switches": json.dumps(output, ensure_ascii=False).encode("utf-8")}


def _switch_direction(page, source_url, code, row, settings, content_selector):
    from playwright.sync_api import TimeoutError

    identity = settings.get("identity_selector", content_selector)
    switcher = settings.get("switcher_selector", "a[href]")
    target = row["target_url"]
    if page.url != source_url:
        response = page.goto(source_url, wait_until="domcontentloaded")
        if response is None or not response.ok:
            return {"state": "NEOVĚŘENO", "reason": "source_unavailable"}
    links = page.locator(switcher)
    candidates = links.evaluate_all(
        "(links, target) => links.map((node, i) => node.href === target ? i : -1).filter(i => i >= 0)",
        target,
    )
    visible = next((links.nth(index) for index in candidates if links.nth(index).is_visible()), None)
    reason = "switch_control_missing"
    if visible is not None:
        try:
            visible.click(timeout=3000)
            page.wait_for_url(target, wait_until="domcontentloaded", timeout=3500)
        except TimeoutError as error:
            if page.url != target:
                raise error
        reason = "unexpected_destination"
    actual_lang = (page.locator("html").get_attribute("lang") or "").lower().split("-", 1)[0]
    switched = visible is not None and page.url == target and target != source_url
    equivalent = switched and actual_lang == code and page.locator(identity).first.is_visible()
    return {
        "actual_url": page.url, "actual_language": actual_lang, "direction": switched, "equivalent": equivalent,
        "state": "SPLNĚNO" if equivalent else "NESPLNĚNO",
        "reason": "verified" if equivalent else "target_identity_or_language_mismatch" if switched else reason,
    }
