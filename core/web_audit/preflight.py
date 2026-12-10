"""Determine scenario applicability and language pairs from observed site coverage."""

import json
import re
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


def _language_variants(tags):
    tags = {tag.strip().casefold() for tag in tags if tag.strip()}
    regional = {_language(tag) for tag in tags if "-" in tag}
    return sorted(tag for tag in tags if tag not in regional)


def site_variants(observed, expected, optional_sitemap):
    coverage = observed["coverage"]
    pages = [row for row in observed["inventory"] if "variants" in row]
    irrelevant_urls = {row["url"] for row in observed["inventory"] if row["status"] in {404, 410}
                       or (row.get("html_gap") == "non_html_content_type"
                           and isinstance(row["status"], int) and 200 <= row["status"] < 300)}
    harmless_gaps = irrelevant_urls - set(coverage["sitemaps"])
    if optional_sitemap in coverage.get("missing_sitemaps", []):
        harmless_gaps.add(optional_sitemap)
    truncated = coverage.get("truncated", coverage["limit_reached"])
    complete = bool(pages and not truncated and not coverage["sitemap_limit_reached"]
                    and not (set(coverage["unavailable"]) - harmless_gaps)
                    and all("variants" in row or row["url"] in irrelevant_urls for row in observed["inventory"]))
    result = {}
    for kind, normalize in (("languages", _language_variants), ("currencies", lambda values: sorted(set(values)))):
        evidence = {row["url"]: row["variants"][kind] for row in pages if row["variants"][kind]}
        found = normalize(value for values in evidence.values() for value in values)
        configured = sorted({value.strip() for value in expected[kind]})
        if kind == "languages":
            configured = sorted({tag.casefold() for tag in configured})
        candidates = normalize([*found, *configured])
        unresolved = any(kind in row["variants"]["unresolved"] for row in pages)
        missing_language = kind == "languages" and any(not row["variants"][kind] for row in pages)
        if len(configured) > 1 or len(candidates) > 1:
            state = "multiple"
        elif complete and len(found) == 1 and not unresolved and not missing_language:
            state = "single"
        else:
            state = "unknown"
        result[kind] = {"state": state, "observed": found, "configured": configured, "evidence": evidence}
    return result


def _probe_czech_and_slovak(root, scope, seed, languages, fetch, checkpoint):
    from .discovery import observe_page

    hosts = [urlsplit(seed).hostname, *scope["allowed_hosts"]]
    relevant = any(_language(tag) in {"cs", "sk"} for tag in languages["observed"] + languages["configured"])
    relevant |= any(host.lower().endswith((".cz", ".sk")) for host in hosts)
    if languages["state"] == "multiple" or not relevant:
        return
    try:
        entry = scoped_url(urljoin(seed, "/"), scope)
    except ValueError:
        entry = seed

    probes = []
    for locale in ("cs-CZ", "sk-SK"):
        def inspect():
            try:
                observation = observe_page(root, scope, entry, lambda *args: fetch(*args, locale=locale))
            except TypeError:
                # A caller-supplied mapping adapter may only support ordinary requests.
                return {"locale": locale, "entry_url": entry, "languages": [], "redirects": []}
            row = observation["row"]
            evidence = observation.get("artifact", {}).get("sha256")
            variants = row.get("variants", {})
            return {"locale": locale, "entry_url": entry, "final_url": row.get("final_url"),
                    "languages": variants.get("languages", []),
                    "unresolved": "languages" in variants.get("unresolved", []),
                    "redirects": [hop["location"] for hop in row.get("redirects", [])], "sha256": evidence}

        probe = checkpoint("locale", [entry, locale], inspect) if checkpoint else inspect()
        probes.append(probe)

    languages["locale_probes"] = probes
    probed_languages = [tag for probe in probes for tag in probe["languages"]]
    languages["observed"] = _language_variants(languages["observed"] + probed_languages)
    candidates = _language_variants(languages["observed"] + languages["configured"])
    routes = {(probe.get("final_url"), tuple(probe["redirects"])) for probe in probes}
    if len(candidates) > 1:
        languages["state"] = "multiple"
    elif len(routes) > 1 or any(not probe["languages"] or probe.get("unresolved") for probe in probes):
        languages["state"] = "unknown"


_VARIANT_PROMPTS = {
    "languages": "Potvrďte všechny jazyky tohoto webu.",
    "currencies": "Potvrďte všechny měny tohoto webu.",
}


def _variant_questions(variants, confirmed, *, required=()):
    questions = []
    for kind, prompt in _VARIANT_PROMPTS.items():
        result = variants[kind]
        values = sorted({value.casefold() if kind == "languages" else value
                         for value in confirmed.get(kind, [])})
        observed = result["observed"]
        configured = result["configured"]
        if kind == "languages":
            confirmed_bases = {_language(tag) for tag in values}
            uncovered = {tag for tag in observed + configured
                         if tag not in values and _language(tag) not in values and tag not in confirmed_bases}
        else:
            uncovered = set(observed + configured) - set(values)
        conflict = bool(values and (uncovered or (result["state"] == "multiple" and len(values) == 1)))
        if values and not conflict:
            result["confirmed"] = values
            result["source"] = "manual"
            result["state"] = "single" if len(values) == 1 else "multiple"
        elif conflict or kind in required or result["state"] == "unknown":
            if conflict and result["state"] == "single":
                result["state"] = "unknown"
            reason = "confirmation_conflict" if conflict else (
                "confirmation_required" if kind in required else "detection_inconclusive"
            )
            questions.append({"field": f"preflight.confirmed_variants.{kind}", "prompt": prompt,
                              "reason": reason,
                              "observed": observed, "configured": configured, "submitted": values})
    return questions


def validate_confirmed_variants(confirmed):
    if not isinstance(confirmed, dict) or set(confirmed) - _VARIANT_PROMPTS.keys():
        raise ValueError("confirmed_variants accepts languages and currencies")
    for kind, values in confirmed.items():
        pattern = r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*" if kind == "languages" else r"[A-Z]{3}"
        if not isinstance(values, list) or not values or not all(
            isinstance(value, str) and re.fullmatch(pattern, value) for value in values
        ):
            raise ValueError(f"confirmed_variants.{kind} requires a nonempty list of valid codes")


def validate_preflight(scope, config):
    website_type = config.get("website_type")
    if not isinstance(website_type, str) or not website_type.strip():
        raise ValueError("Preflight requires a website type")
    languages = scope.get("content_languages", [])
    if not isinstance(languages, list) or not all(isinstance(item, str) and item.strip() for item in languages):
        raise ValueError("Content languages must be a list of language tags")
    currencies = scope.get("content_currencies", [])
    if not isinstance(currencies, list) or not all(
        isinstance(code, str) and re.fullmatch(r"[A-Z]{3}", code) for code in currencies
    ):
        raise ValueError("Content currencies must be a list of three-letter currency codes")
    validate_confirmed_variants(config.get("confirmed_variants", {}))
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


def prepare(root, scope, config, *, fetch=http_collect, checkpoint=None, require_variant_confirmation=False):
    from .discovery import discover_map

    website_type, languages, required_locales, features, seed, sitemaps, max_pages, error_limit = validate_preflight(
        scope, config,
    )
    optional_sitemap = None
    if sitemaps is None:
        candidate = urljoin(seed, "/sitemap.xml")
        try:
            optional_sitemap = scoped_url(candidate, scope)
            sitemaps = [optional_sitemap]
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
                    if candidate == optional_sitemap:
                        optional_sitemap = None
                    if candidate not in sitemaps:
                        sitemaps.append(candidate)
        except (OSError, ValueError):
            pass
    if not isinstance(sitemaps, list) or not all(isinstance(url, str) for url in sitemaps):
        raise ValueError("Preflight sitemaps must be a list of URLs")
    observed = discover_map(root, scope, [seed], fetch, sitemaps=sitemaps,
                            max_pages=max_pages, error_limit=error_limit, checkpoint=checkpoint)
    variants = site_variants(observed, {"languages": [*languages, *required_locales],
                                        "currencies": scope.get("content_currencies", [])}, optional_sitemap)
    _probe_czech_and_slovak(root, scope, seed, variants["languages"], fetch, checkpoint)
    for variant in variants.values():
        variant["detected_state"] = variant["state"]
    confirmed = config.get("confirmed_variants", {})
    required = [kind for kind in _VARIANT_PROMPTS if require_variant_confirmation and kind not in confirmed
                and (kind != "currencies" or features.get("commerce") is not False)]
    questions = _variant_questions(variants, confirmed, required=required)
    if features.get("commerce") is False:
        questions = [item for item in questions if item["field"] != "preflight.confirmed_variants.currencies"]
    effective_languages = variants["languages"].get("confirmed") or languages or variants["languages"]["observed"]
    languages_found, pairs = language_inventory(scope, observed["inventory"], effective_languages, required_locales)
    return {"schema_version": 1, "run_id": scope["run_id"], "website_type": website_type,
            "expected_languages": languages, "required_locales": required_locales,
            "language_dictionary": languages_found, "configured_features": features,
            "site_variants": variants, "effective_languages": effective_languages,
            "configuration_questions": questions,
            **({"required_variant_confirmations": required} if required else {}),
            "pairs": pairs, **observed}


def save_setup(root, setup):
    data = json.dumps(setup, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return put_blob(root, data)


def scenario_evidence(root, setup_ref, identity, manifest):
    setup = json.loads(read_blob(root, setup_ref))
    spec = setup["scenario_evidence"][identity]
    if spec["state"] == "not_applicable":
        return [{key: value for key, value in spec.items() if key != "requests"}]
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
