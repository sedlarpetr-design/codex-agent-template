from __future__ import annotations
import hashlib
import json
import re
from typing import Any
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree
from bs4 import BeautifulSoup
XML_NAMESPACES = (
    "http://www.w3.org/",
    "https://www.w3.org/",
    "http://schema.org/",
    "https://schema.org/",
)
TRACKING_COOKIE_PREFIXES = ("_ga", "_gid", "_gat", "_gcl", "_fbp", "_fbc", "sklik", "_hj")


def build_a1_snapshot(urls: list[str], run_id: str, entity_key: str) -> dict[str, Any]:
    normalized = sorted({u.strip() for u in urls if u.strip()})
    snapshot_text = "\n".join(normalized) + ("\n" if normalized else "")
    manifest = {
        "run_id": run_id,
        "entity_key": entity_key,
        "url_count": len(normalized),
        "snapshot_sha256": hashlib.sha256(snapshot_text.encode("utf-8")).hexdigest(),
    }
    return {"snapshot_text": snapshot_text, "manifest": manifest, "urls": normalized}


def evaluate_robots_txt(status_code: int, body: str) -> str:
    if status_code >= 400 or status_code == 0:
        return "FAIL"
    has_wildcard_disallow_all = bool(
        re.search(r"(?im)^User-agent:\s*\*\s*(?:\r?\n[^\r\n]+)*?\r?\nDisallow:\s*/\s*$", body)
    )
    if has_wildcard_disallow_all:
        return "FAIL"
    if "sitemap:" not in body.lower():
        return "WARN"
    return "PASS"


def evaluate_sitemap_xml(status_code: int, xml_bytes: bytes) -> tuple[str, list[str]]:
    if status_code >= 400 or status_code == 0 or not xml_bytes:
        return "FAIL", []
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)", xml_bytes, re.I):
        return "FAIL", []
    try:
        root = ElementTree.fromstring(xml_bytes)
    except ElementTree.ParseError:
        return "FAIL", []
    locs = [el.text.strip() for el in root.findall(".//{*}loc") if el.text and el.text.strip()]
    return "PASS", locs


def compute_baseline_diff(prev_urls: list[str] | None, curr_urls: list[str]) -> dict[str, Any] | None:
    if prev_urls is None:
        return None
    prev_set = set(prev_urls)
    curr_set = set(curr_urls)
    return {
        "added": sorted(curr_set - prev_set),
        "removed": sorted(prev_set - curr_set),
        "common_count": len(prev_set & curr_set),
    }


def check_a2_html_security(final_url: str, html_text: str) -> dict[str, Any]:
    soup = BeautifulSoup(html_text, "html.parser")
    active_tags = [("script", "src"), ("link", "href"), ("iframe", "src"), ("form", "action")]
    passive_tags = [("img", "src"), ("video", "src"), ("audio", "src")]
    active_mixed: list[dict[str, str]] = []
    passive_mixed: list[dict[str, str]] = []
    for tag, attr in active_tags:
        for el in soup.find_all(tag):
            val = (el.get(attr) or "").strip()
            if val.lower().startswith("http://") and not val.lower().startswith(XML_NAMESPACES):
                active_mixed.append({"tag": tag, "attr": attr, "url": val})
    for tag, attr in passive_tags:
        for el in soup.find_all(tag):
            val = (el.get(attr) or "").strip()
            if val.lower().startswith("http://") and not val.lower().startswith(XML_NAMESPACES):
                passive_mixed.append({"tag": tag, "attr": attr, "url": val})
    is_https = final_url.lower().startswith("https://")
    verdict = "FAIL" if (not is_https or active_mixed) else ("WARN" if passive_mixed else "PASS")
    return {
        "is_https": is_https,
        "active_mixed_content": active_mixed,
        "passive_mixed_content": passive_mixed,
        "verdict": verdict,
    }


def detect_locales_from_urls_and_hreflang(urls: list[str], hreflang_codes: list[str] | None = None) -> list[str]:
    locales: set[str] = set()
    for code in hreflang_codes or []:
        clean = code.strip().lower().split("-")[0]
        if clean and code.strip().lower() != "x-default":
            locales.add(clean)
    for url in urls:
        path = urlparse(url).path.strip("/")
        first_seg = path.split("/")[0].lower() if path else ""
        if re.fullmatch(r"[a-z]{2}", first_seg):
            locales.add(first_seg)
    return sorted(locales)


def evaluate_a3_cookie_state(
    banner_visible: bool,
    has_reject_control: bool,
    cookies_before: list[dict[str, Any]],
    cookies_after_reject: list[dict[str, Any]],
) -> str:
    def _has_tracker(cookies: list[dict[str, Any]]) -> bool:
        for c in cookies:
            name = str(c.get("name", "")).lower()
            if any(name.startswith(p) for p in TRACKING_COOKIE_PREFIXES):
                return True
        return False
    if not banner_visible or not has_reject_control or _has_tracker(cookies_before) or _has_tracker(cookies_after_reject):
        return "FAIL"
    return "PASS"


def check_b1_seo_meta(
    status_code: int,
    html_text: str,
    current_url: str,
    canonical_url: str | None,
    locale: str,
    reference_title_cs: str | None = None,
    reference_desc_cs: str | None = None,
    response_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    soup = BeautifulSoup(html_text, "html.parser")
    title_el = soup.find("title")
    title_text = title_el.get_text(strip=True) if title_el else ""
    meta_desc = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    desc_text = (meta_desc.get("content") or "").strip() if meta_desc else ""
    robots_el = soup.find("meta", attrs={"name": re.compile(r"^robots$", re.I)})
    robots_val = (robots_el.get("content") or "").lower() if robots_el else ""
    html_el = soup.find("html")
    html_lang = ((html_el.get("lang") or "") if html_el else "").strip().lower()
    canonical = soup.find("link", rel="canonical")
    if canonical_url is None and canonical and canonical.get("href"):
        canonical_url = urljoin(current_url, canonical["href"])
    hreflang = {link["hreflang"]: link["href"] for link in soup.find_all("link", hreflang=True, href=True)}
    header_robots = {key.lower(): value for key, value in (response_headers or {}).items()}.get("x-robots-tag", "")
    if status_code >= 400 or status_code == 0 or not title_text or "noindex" in (robots_val + " " + header_robots.lower()):
        return {"verdict": "FAIL", "title": title_text, "description": desc_text, "html_lang": html_lang}
    if canonical_url and urlparse(canonical_url).netloc and urlparse(canonical_url).netloc != urlparse(current_url).netloc:
        return {"verdict": "FAIL", "title": title_text, "description": desc_text, "html_lang": html_lang}
    warnings: list[str] = []
    if not (15 <= len(title_text) <= 65):
        warnings.append("title_length_out_of_range")
    if not desc_text:
        warnings.append("missing_description")
    elif not (50 <= len(desc_text) <= 160):
        warnings.append("description_length_out_of_range")
    if html_lang and not html_lang.startswith(locale.lower()):
        warnings.append("html_lang_mismatch")
    if locale.lower() != "cs":
        if reference_title_cs and title_text == reference_title_cs:
            warnings.append("untranslated_title_vs_cs")
        if reference_desc_cs and desc_text and desc_text == reference_desc_cs:
            warnings.append("untranslated_description_vs_cs")
    return {
        "verdict": "WARN" if warnings else "PASS",
        "warnings": warnings,
        "title": title_text,
        "description": desc_text,
        "html_lang": html_lang,
        "canonical": canonical_url,
        "hreflang": hreflang,
    }


def check_b2_headings_and_alt(html_text: str) -> dict[str, Any]:
    soup = BeautifulSoup(html_text, "html.parser")
    h1_list = [h.get_text(" ", strip=True) for h in soup.find_all("h1") if h.get_text(" ", strip=True)]
    if len(h1_list) != 1:
        return {"verdict": "FAIL", "h1_count": len(h1_list), "anomaly": True}
    warnings: list[str] = []
    levels = [int(tag.name[1]) for tag in soup.find_all(re.compile(r"^h[1-6]$", re.I))]
    for prev, curr in zip(levels, levels[1:]):
        if curr - prev > 1:
            warnings.append(f"heading_skip_h{prev}_to_h{curr}")
    missing_alt_count = 0
    empty_alt_count = 0
    for img in soup.find_all("img"):
        if img.get("role") == "presentation" or img.get("aria-hidden") == "true":
            continue
        if not img.has_attr("alt"):
            missing_alt_count += 1
        elif not (img.get("alt") or "").strip():
            empty_alt_count += 1
    if missing_alt_count > 0:
        return {
            "verdict": "FAIL",
            "h1": h1_list[0],
            "missing_alt_count": missing_alt_count,
            "empty_alt_count": empty_alt_count,
            "warnings": warnings,
            "anomaly": bool(warnings or empty_alt_count),
        }
    if empty_alt_count > 0:
        warnings.append("empty_alt_present")
    return {
        "verdict": "WARN" if warnings else "PASS",
        "h1": h1_list[0],
        "missing_alt_count": 0,
        "empty_alt_count": empty_alt_count,
        "warnings": warnings,
        "anomaly": bool(warnings),
    }


def check_b3_json_ld(html_text: str) -> dict[str, Any]:
    soup = BeautifulSoup(html_text, "html.parser")
    scripts = soup.find_all("script", attrs={"type": re.compile(r"^application/ld\+json$", re.I)})
    if not scripts:
        return {"verdict": "WARN", "blocks_count": 0, "types": [], "warnings": ["missing_json_ld"]}
    parsed_blocks: list[Any] = []
    for sc in scripts:
        raw = (sc.string or sc.get_text() or "").strip()
        if not raw:
            return {"verdict": "FAIL", "error": "empty_json_ld"}
        try:
            parsed_blocks.append(json.loads(raw))
        except json.JSONDecodeError as exc:
            return {"verdict": "FAIL", "error": f"invalid_json_ld: {exc}"}
    found_types: list[str] = []
    product_issues: list[str] = []
    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, dict):
            t = node.get("@type")
            types_here = [t] if isinstance(t, str) else (t if isinstance(t, list) else [])
            for th in types_here:
                found_types.append(str(th))
            if any(str(th).lower() == "product" for th in types_here):
                if not node.get("name"):
                    product_issues.append("missing_product_name")
                if not node.get("offers"):
                    product_issues.append("missing_product_offers")
            for v in node.values():
                if isinstance(v, (dict, list)):
                    _walk(v)
    for blk in parsed_blocks:
        _walk(blk)
    if any(issue.startswith("missing_product_") for issue in product_issues):
        return {"verdict": "FAIL", "types": found_types, "issues": product_issues}
    return {"verdict": "PASS", "types": found_types, "issues": []}


def check_b4_ai_citability(html_text: str, min_words_fail: int = 20, thin_words_warn: int = 80) -> dict[str, Any]:
    raw_len = max(len(html_text), 1)
    soup = BeautifulSoup(html_text, "html.parser")
    for noise in soup.find_all(["nav", "header", "footer", "aside", "script", "style", "noscript"]):
        noise.decompose()
    main_node = soup.find("main") or soup.find("article") or soup.body or soup
    clean_text = re.sub(r"\s+", " ", main_node.get_text(" ", strip=True)).strip()
    words = [w for w in clean_text.split(" ") if w]
    word_count = len(words)
    ratio = round(len(clean_text) / raw_len, 4)
    if word_count < min_words_fail:
        return {"verdict": "FAIL", "word_count": word_count, "text_to_html_ratio": ratio}
    warnings: list[str] = []
    if word_count < thin_words_warn:
        warnings.append("thin_content")
    if ratio < 0.05:
        warnings.append("low_text_to_html_ratio")
    return {
        "verdict": "WARN" if warnings else "PASS",
        "word_count": word_count,
        "text_to_html_ratio": ratio,
        "warnings": warnings,
    }
