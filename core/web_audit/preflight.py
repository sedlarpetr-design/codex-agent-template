"""Derive the language inventory and expected checks from observed site coverage."""

import json
from urllib.parse import urljoin, urlsplit

from .capture import put_blob, read_blob, scoped_url
from .transport import http_collect


def _language(tag):
    return tag.strip().casefold().split("-", 1)[0]


def language_inventory(scope, inventory, expected_languages, required_locales=()):
    """Retain observed declarations separately from project expectations."""
    expected = {_language(tag) for tag in expected_languages}
    required = {}
    for locale in required_locales:
        required.setdefault(_language(locale), set()).add(locale.casefold())
    dictionary, pairs = {}, []
    for page in inventory:
        source_tag = page.get("html_lang", "")
        source_language = _language(source_tag)
        if source_language not in expected:
            continue
        entry = dictionary.setdefault(source_language, {"html_lang": set(), "url_prefixes": set(),
                                                         "hreflang": set()})
        entry["html_lang"].add(source_tag)
        path = urlsplit(page["url"]).path.strip("/").split("/")
        if len(path) > 1:
            entry["url_prefixes"].add(path[0])
        candidates = {}
        for alternate in page.get("alternates", []):
            tag = alternate["language"].casefold()
            base = _language(tag)
            if base not in expected:
                continue
            dictionary.setdefault(base, {"html_lang": set(), "url_prefixes": set(),
                                         "hreflang": set()})["hreflang"].add(tag)
            targets = candidates.setdefault(base, {}).setdefault(tag, set())
            targets.add(alternate["url"])
        relevant_languages = (expected - {source_language}) | candidates.keys() | required.keys()
        for language in sorted(relevant_languages):
            variants = dict(candidates.get(language, {}))
            for locale in required.get(language, ()):
                variants.setdefault(locale, set())
            if not variants:
                variants[language] = set()
            for tag, targets in sorted(variants.items()):
                if language == source_language and (tag == source_tag.casefold() or targets == {page["url"]}):
                    continue
                target = next(iter(targets)) if len(targets) == 1 else None
                finding = "ambiguous_target" if targets else "missing_target"
                if target is not None:
                    try:
                        scoped_url(target, scope)
                    except ValueError:
                        finding = "target_outside_scope"
                        target = None
                pairs.append({
                    "url": page["url"], "target_url": target, "source_language": source_tag,
                    "target_language": tag, "target_hreflang": tag,
                    **({"target_required_locale": tag} if tag in required.get(language, ()) else {}),
                    **({"verify_reciprocal": True} if target else {"mapping_issue": finding, "observed_targets": sorted(targets)}),
                })
    return {key: {field: sorted(values) for field, values in entry.items()}
            for key, entry in sorted(dictionary.items())}, pairs


def validate_preflight(scope, config):
    website_type = config.get("website_type")
    if not isinstance(website_type, str) or not website_type.strip():
        raise ValueError("Preflight requires a website type")
    languages = scope.get("content_languages", [])
    if not isinstance(languages, list) or not all(isinstance(item, str) and item.strip() for item in languages):
        raise ValueError("Content languages must be a list of language tags")
    max_pages = config.get("max_pages", 10_000)
    if type(max_pages) is not int or max_pages < 1:
        raise ValueError("Preflight max_pages must be a positive integer")
    error_limit = config.get("mapping_error_limit")
    if error_limit is not None and (type(error_limit) is not int or error_limit < 2):
        raise ValueError("Preflight mapping_error_limit must be at least two")
    required_locales = config.get("required_locales", [])
    if not isinstance(required_locales, list) or not all(
        isinstance(locale, str) and "-" in locale and _language(locale) in {_language(tag) for tag in languages}
        for locale in required_locales
    ):
        raise ValueError("Required locales must be variants of configured content languages")
    features = config.get("features", {})
    if not isinstance(features, dict) or any(type(value) is not bool for value in features.values()):
        raise ValueError("Preflight features must be true or false")
    seed = scoped_url(scope["primary_url"], scope)
    sitemaps = config.get("sitemaps")
    if sitemaps is not None:
        if not isinstance(sitemaps, list) or len(sitemaps) > 10:
            raise ValueError("Preflight requires at most ten sitemap URLs")
        for url in sitemaps:
            scoped_url(url, scope)
    return website_type, languages, required_locales, features, seed, sitemaps, max_pages, error_limit


def prepare(root, scope, config, *, fetch=http_collect, checkpoint=None):
    from .discovery import discover_map

    website_type, languages, required_locales, features, seed, sitemaps, max_pages, error_limit = validate_preflight(
        scope, config,
    )
    if sitemaps is None:
        candidate = urljoin(seed, "/sitemap.xml")
        try:
            sitemaps = [scoped_url(candidate, scope)]
        except ValueError:
            sitemaps = []
        try:
            robots_url = scoped_url(urljoin(seed, "/robots.txt"), scope)
            def find_sitemaps():
                value = fetch(scope, robots_url, ("file",))
                return value.get("file", b"").decode("utf-8", errors="replace")

            robots_text = checkpoint("robots", robots_url, find_sitemaps) if checkpoint else find_sitemaps()
            for line in robots_text.splitlines():
                field, _, value = line.partition(":")
                if field.casefold() == "sitemap" and value.strip() and len(sitemaps) < 10:
                    try:
                        candidate = scoped_url(urljoin(robots_url, value.strip()), scope)
                    except ValueError:
                        continue
                    if candidate not in sitemaps:
                        sitemaps.append(candidate)
        except (OSError, ValueError):
            pass
    if not isinstance(sitemaps, list) or not all(isinstance(url, str) for url in sitemaps):
        raise ValueError("Preflight sitemaps must be a list of URLs")
    observed = discover_map(root, scope, [seed], fetch, sitemaps=sitemaps,
                            max_pages=max_pages, error_limit=error_limit, checkpoint=checkpoint)
    languages_found, pairs = language_inventory(scope, observed["inventory"], languages, required_locales)
    return {"schema_version": 1, "run_id": scope["run_id"], "website_type": website_type,
            "expected_languages": languages, "required_locales": required_locales,
            "language_dictionary": languages_found, "configured_features": features,
            "pairs": pairs, **observed}


def save_setup(root, setup):
    data = json.dumps(setup, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return put_blob(root, data)


def scenario_evidence(root, setup_ref, identity, manifest):
    setup = json.loads(read_blob(root, setup_ref))
    spec = setup["scenario_evidence"][identity]
    if spec["state"] == "not_applicable":
        return [{"state": "not_applicable", "reason": spec["reason"]}]
    artifacts = {(entry["url"], entry["profile"], entry["kind"]): entry["sha256"]
                 for entry in manifest["artifacts"]} if manifest else {}
    gaps = {(entry["url"], entry["profile"], entry["kind"]): entry["reason"]
            for entry in manifest["gaps"]} if manifest else {}
    coverage = []
    for item in spec["requests"]:
        url, profile, kinds = item["url"], item["profile"], item["kinds"]
        required = [(url, profile, kind) for kind in kinds]
        missing = {key[2]: gaps.get(key, "capture_missing") for key in required if key not in artifacts}
        coverage.append({"url": url, "profile": profile, "state": "blocked" if missing else "ready",
                         "missing": missing, "evidence": {key[2]: f"artifact://sha256/{artifacts[key]}"
                                                          for key in required if key in artifacts}})
    return coverage
