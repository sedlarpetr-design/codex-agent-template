from __future__ import annotations
import re
from collections import Counter, deque
from typing import Any
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
BOILERPLATE_TAGS = ("nav", "header", "footer", "aside", "script", "style", "noscript")
CSRF_NAME_PATTERNS = ("csrf", "token", "_token", "nonce", "authenticity_token", "verificationtoken")
INLINE_EVENT_ATTRS = ("onclick", "onerror", "onload", "onmouseover", "onsubmit")


def strip_boilerplate_text(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup.find_all(BOILERPLATE_TAGS):
        tag.decompose()
    main = soup.find("main") or soup.find("article") or soup.body or soup
    return re.sub(r"\s+", " ", main.get_text(" ", strip=True)).strip()


def evaluate_c1_viewport_metrics(viewport_results: list[dict[str, Any]], mobile_fail_px: int = 10) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    verdict = "PASS"
    for item in viewport_results:
        vp = str(item.get("viewport", "")).lower()
        overflow = max(0, int(item.get("scroll_width", 0)) - int(item.get("client_width", 0)))
        broken = bool(item.get("broken_key_element", False))
        if broken or (vp == "mobile" and overflow > mobile_fail_px):
            verdict = "FAIL"
            findings.append({"viewport": vp, "overflow_px": overflow, "broken_key_element": broken, "severity": "FAIL"})
        elif overflow > 0 or broken:
            if verdict != "FAIL":
                verdict = "WARN"
            findings.append({"viewport": vp, "overflow_px": overflow, "broken_key_element": broken, "severity": "WARN"})
    return {"verdict": verdict, "findings": findings}


def check_c2_translation_and_typography(
    html_text: str,
    locale: str,
    cs_reference_text: str | None = None,
    untranslated_fail_ratio: float = 0.20,
) -> dict[str, Any]:
    has_mojibake = "\ufffd" in html_text or "Ã¡" in html_text or "Ä\x8d" in html_text
    has_lorem = bool(re.search(r"\blorem\s+ipsum\b", html_text, re.I))
    clean_text = strip_boilerplate_text(html_text)
    cs_leak_ratio = 0.0
    if locale.lower() != "cs" and cs_reference_text:
        cs_tokens = {w.lower() for w in re.findall(r"[a-zA-ZáčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]{4,}", cs_reference_text)}
        cur_words = re.findall(r"[a-zA-ZáčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]{4,}", clean_text)
        if cur_words and cs_tokens:
            matched = sum(1 for w in cur_words if w.lower() in cs_tokens)
            cs_leak_ratio = round(matched / len(cur_words), 4)
    if has_mojibake or has_lorem or (locale.lower() != "cs" and cs_leak_ratio > untranslated_fail_ratio):
        return {
            "verdict": "FAIL",
            "has_mojibake": has_mojibake,
            "has_lorem": has_lorem,
            "cs_leak_ratio": cs_leak_ratio,
            "anomaly": True,
        }
    warnings: list[str] = []
    if locale.lower() in ("cs", "sk"):
        orphan_matches = re.findall(r"(?i)(?<![\w.])([vksuzoua])\s+(?=[a-zA-ZáčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ0-9])", clean_text)
        if orphan_matches:
            warnings.append(f"orphan_prepositions:{len(orphan_matches)}")
    if "  " in clean_text:
        warnings.append("double_spaces")
    if cs_leak_ratio > 0.05:
        warnings.append("partial_cs_leak")
    return {
        "verdict": "WARN" if warnings else "PASS",
        "warnings": warnings,
        "cs_leak_ratio": cs_leak_ratio,
        "anomaly": bool(warnings),
    }


def inspect_c3_forms_static(html_text: str) -> dict[str, Any]:
    soup = BeautifulSoup(html_text, "html.parser")
    forms_out: list[dict[str, Any]] = []
    verdict = "PASS"
    for idx, form in enumerate(soup.find_all("form")):
        action = (form.get("action") or "").strip()
        method = (form.get("method") or "get").strip().upper()
        submit_el = form.find(["button", "input"], attrs={"type": re.compile(r"^submit$", re.I)}) or form.find("button")
        has_submit = submit_el is not None
        unlabeled: list[str] = []
        missing_maxlength: list[str] = []
        for inp in form.find_all(["input", "textarea", "select"]):
            inp_type = (inp.get("type") or "text").strip().lower()
            if inp_type in ("hidden", "submit", "button", "reset"):
                continue
            inp_id = inp.get("id")
            has_label = bool(inp_id and form.find("label", attrs={"for": inp_id})) or bool(inp.find_parent("label"))
            has_aria_or_ph = bool(inp.get("aria-label") or inp.get("placeholder"))
            name_or_id = inp.get("name") or inp_id or inp_type
            if not has_label and not has_aria_or_ph:
                unlabeled.append(str(name_or_id))
            if inp_type in ("text", "search", "email", "tel") and not inp.get("maxlength") and inp.name != "select":
                missing_maxlength.append(str(name_or_id))
        if not has_submit or action.lower().startswith("javascript:"):
            verdict = "FAIL"
        elif (unlabeled or missing_maxlength) and verdict != "FAIL":
            verdict = "WARN"
        forms_out.append(
            {
                "form_index": idx,
                "method": method,
                "action": action,
                "has_submit": has_submit,
                "unlabeled_fields": unlabeled,
                "missing_maxlength": missing_maxlength,
            }
        )
    return {"verdict": verdict, "forms_count": len(forms_out), "forms": forms_out}


def evaluate_d1_links(
    base_url: str,
    html_text: str,
    known_statuses: dict[str, int],
    probe_results: dict[str, dict[str, Any]],
    max_redirects_warn: int = 1,
    max_redirects_fail: int = 5,
) -> dict[str, Any]:
    soup = BeautifulSoup(html_text, "html.parser")
    element_ids = {el.get("id") for el in soup.find_all(id=True) if el.get("id")}
    broken_internal: list[dict[str, Any]] = []
    broken_external: list[dict[str, Any]] = []
    missing_anchors: list[str] = []
    redirect_warnings: list[dict[str, Any]] = []
    base_netloc = urlparse(base_url).netloc
    seen_targets: set[str] = set()
    unobserved = []
    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        if href.startswith("#"):
            anchor = href[1:]
            if anchor and anchor not in element_ids:
                missing_anchors.append(anchor)
            continue
        full_url = urljoin(base_url, href).split("#", 1)[0]
        if full_url in seen_targets:
            continue
        seen_targets.add(full_url)
        is_internal = urlparse(full_url).netloc == base_netloc
        if full_url in known_statuses:
            status = known_statuses[full_url]
            redirects = 0
        else:
            info = probe_results.get(full_url, {"status": 0, "redirects": 0, "is_internal": is_internal})
            status = int(info.get("status", 0))
            redirects = int(info.get("redirects", 0))
            is_internal = bool(info.get("is_internal", is_internal))
        if status <= 0:
            unobserved.append(full_url)
        elif redirects > max_redirects_fail:
            broken_internal.append({"url": full_url, "status": status, "redirects": redirects, "reason": "redirect_loop_or_too_many_hops"})
        elif is_internal and status >= 400:
            broken_internal.append({"url": full_url, "status": status, "redirects": redirects})
        elif not is_internal and status >= 400:
            broken_external.append({"url": full_url, "status": status, "redirects": redirects})
        elif redirects > max_redirects_warn:
            redirect_warnings.append({"url": full_url, "redirects": redirects})
    if broken_internal:
        verdict = "FAIL"
    elif broken_external or missing_anchors or redirect_warnings or unobserved:
        verdict = "WARN"
    else:
        verdict = "PASS"
    return {
        "verdict": verdict,
        "broken_internal": broken_internal,
        "broken_external": broken_external,
        "missing_anchors": sorted(set(missing_anchors)),
        "redirect_warnings": redirect_warnings,
        "unobserved_urls": unobserved,
    }


def audit_d2_forms_passive(html_text: str, session_cookie_samesite_ok: bool = False) -> dict[str, Any]:
    soup = BeautifulSoup(html_text, "html.parser")
    issues_fail: list[str] = []
    issues_warn: list[str] = []
    for idx, form in enumerate(soup.find_all("form")):
        method = (form.get("method") or "get").strip().upper()
        action = (form.get("action") or "").strip()
        for attr in INLINE_EVENT_ATTRS:
            if form.has_attr(attr):
                issues_fail.append(f"form[{idx}]:inline_{attr}")
        if action.lower().startswith("javascript:"):
            issues_fail.append(f"form[{idx}]:javascript_action")
        for inp in form.find_all(["input", "textarea"]):
            for attr in INLINE_EVENT_ATTRS:
                if inp.has_attr(attr):
                    issues_fail.append(f"form[{idx}]:input_inline_{attr}")
            val = inp.get("value") or ""
            if "<script" in val.lower() or "javascript:" in val.lower():
                issues_fail.append(f"form[{idx}]:reflected_xss_in_value")
        if method == "POST":
            hidden_inputs = form.find_all("input", attrs={"type": re.compile(r"^hidden$", re.I)})
            has_csrf = any(
                any(pat in ((h.get("name") or "") + " " + (h.get("id") or "")).lower() for pat in CSRF_NAME_PATTERNS)
                for h in hidden_inputs
            )
            if not has_csrf and not session_cookie_samesite_ok:
                issues_fail.append(f"form[{idx}]:missing_csrf_and_samesite")
            elif not has_csrf:
                issues_warn.append(f"form[{idx}]:missing_explicit_csrf_input")
    if issues_fail:
        verdict = "FAIL"
    elif issues_warn:
        verdict = "WARN"
    else:
        verdict = "PASS"
    return {"verdict": verdict, "fail_reasons": issues_fail, "warn_reasons": issues_warn}


def evaluate_e1_ux_metrics(
    interactive_elements_mobile: list[dict[str, Any]],
    not_found_status: int,
    has_not_found_nav: bool,
    min_touch_target_px: int = 32,
) -> dict[str, Any]:
    fail_items: list[str] = []
    warn_items: list[str] = []
    if not_found_status != 404 or not has_not_found_nav:
        fail_items.append(f"bad_404_page:{not_found_status}")
    for el in interactive_elements_mobile:
        w = float(el.get("width", 0))
        h = float(el.get("height", 0))
        overlapped = bool(el.get("overlapped", False))
        critical = bool(el.get("critical", False))
        name = str(el.get("label", "element"))
        if (w <= 0 or h <= 0 or overlapped) and critical:
            fail_items.append(f"unclickable_critical:{name}")
        elif w < min_touch_target_px or h < min_touch_target_px or overlapped:
            warn_items.append(f"small_or_tight_target:{name}({w}x{h})")
    if fail_items:
        verdict = "FAIL"
    elif warn_items:
        verdict = "WARN"
    else:
        verdict = "PASS"
    return {"verdict": verdict, "fail_reasons": fail_items, "warn_reasons": warn_items}


def analyze_e2_content_architecture(
    root_url: str,
    all_urls: list[str],
    internal_edges: dict[str, list[str]],
    nav_item_counts_by_url: dict[str, int],
    max_click_depth_warn: int = 4,
) -> dict[str, Any]:
    depth: dict[str, int] = {root_url: 0}
    queue: deque[str] = deque([root_url])
    while queue:
        cur = queue.popleft()
        cur_d = depth[cur]
        for nxt in internal_edges.get(cur, []):
            if nxt not in depth:
                depth[nxt] = cur_d + 1
                queue.append(nxt)
    orphan_urls = sorted([u for u in all_urls if u not in depth])
    deep_urls = sorted([u for u, d in depth.items() if d > max_click_depth_warn])
    missing_nav_urls = sorted([u for u in all_urls if nav_item_counts_by_url.get(u, 0) == 0])
    common_nav_count = Counter(c for c in nav_item_counts_by_url.values() if c > 0).most_common(1)
    expected_nav = common_nav_count[0][0] if common_nav_count else 0
    menu_drift_urls = sorted(
        [
            u
            for u in all_urls
            if nav_item_counts_by_url.get(u, 0) > 0
            and expected_nav > 0
            and abs(nav_item_counts_by_url[u] - expected_nav) > max(2, expected_nav // 2)
        ]
    )
    if len(missing_nav_urls) == len(all_urls) and all_urls:
        verdict = "FAIL"
    elif orphan_urls or deep_urls or missing_nav_urls or menu_drift_urls:
        verdict = "WARN"
    else:
        verdict = "PASS"
    return {
        "verdict": verdict,
        "click_depths": depth,
        "orphan_urls": orphan_urls,
        "deep_urls": deep_urls,
        "missing_nav_urls": missing_nav_urls,
        "menu_drift_urls": menu_drift_urls,
    }


def compare_e3_cross_browser(
    chromium_runs: list[dict[str, Any]],
    other_browser_runs: list[dict[str, Any]],
    overflow_warn_px: int = 10,
) -> dict[str, Any]:
    if not chromium_runs or not other_browser_runs:
        return {"verdict": "WARN", "status": "UNVERIFIED_OPTIONAL_ENGINE", "diffs": []}
    by_url_chr = {r["url"]: r for r in chromium_runs}
    diffs: list[dict[str, Any]] = []
    verdict = "PASS" if set(by_url_chr) == {item["url"] for item in other_browser_runs} else "WARN"
    for item in other_browser_runs:
        url = item["url"]
        chr_item = by_url_chr.get(url, {})
        if not item.get("rendered", False) or item.get("fatal_js_error", False) or not item.get("clickable_ok", True):
            verdict = "FAIL"
            diffs.append({"url": url, "reason": "render_or_fatal_js_or_click_failure", "severity": "FAIL"})
            continue
        ov = int(item.get("overflow_px", 0))
        h1_mismatch = bool(chr_item.get("h1") and item.get("h1") != chr_item.get("h1"))
        if ov > overflow_warn_px or h1_mismatch:
            if verdict != "FAIL":
                verdict = "WARN"
            diffs.append({"url": url, "overflow_px": ov, "h1_mismatch": h1_mismatch, "severity": "WARN"})
    return {"verdict": verdict, "diffs": diffs}
