"""Deterministic adapters for diagnostic blocks A1–E3."""

from inspect import signature

from . import base, extended


def _a1(urls, run_id, entity_key, robots, sitemap, llms=None, previous=None):
    snapshot = base.build_a1_snapshot(urls, run_id, entity_key)
    robots_verdict = base.evaluate_robots_txt(robots["status"], robots["body"])
    sitemap_verdict, sitemap_urls = base.evaluate_sitemap_xml(
        sitemap["status"], sitemap["body"].encode("utf-8")
    )
    verdict = "FAIL" if "FAIL" in (robots_verdict, sitemap_verdict) else (
        "WARN" if "WARN" in (robots_verdict, sitemap_verdict) else "PASS"
    )
    return {"verdict": verdict, "snapshot": snapshot, "sitemap_urls": sitemap_urls,
            "baseline": base.compute_baseline_diff(previous, snapshot["urls"]),
            "llms_status": llms["status"] if llms else None}


def _a2(final_url, html_text, headers, cookies):
    result = base.check_a2_html_security(final_url, html_text)
    policies = {key.lower() for key, value in headers.items() if value}
    result["missing_headers"] = sorted({
        "strict-transport-security", "content-security-policy", "x-content-type-options",
    } - policies)
    result["cookies_without_security_attributes"] = [
        cookie["name"] for cookie in cookies
        if not cookie.get("secure") or not cookie.get("http_only") or not cookie.get("same_site")
    ]
    if result["verdict"] == "PASS" and (result["missing_headers"] or result["cookies_without_security_attributes"]):
        result["verdict"] = "WARN"
    return result


def _a3(banner_visible, has_reject_control, cookies_before, cookies_after_reject, *, cookies_after_reload):
    verdict = base.evaluate_a3_cookie_state(
        banner_visible, has_reject_control, cookies_before, cookies_after_reject + cookies_after_reload,
    )
    return {"verdict": verdict}


BLOCKS = {
    "A1": _a1, "A2": _a2, "A3": _a3,
    "B1": base.check_b1_seo_meta, "B2": base.check_b2_headings_and_alt,
    "B3": base.check_b3_json_ld, "B4": base.check_b4_ai_citability,
    "C1": extended.evaluate_c1_viewport_metrics, "C2": extended.check_c2_translation_and_typography,
    "C3": extended.inspect_c3_forms_static, "D1": extended.evaluate_d1_links,
    "D2": extended.audit_d2_forms_passive, "E1": extended.evaluate_e1_ux_metrics,
    "E2": extended.analyze_e2_content_architecture, "E3": extended.compare_e3_cross_browser,
}

_REQUIRED_MEASUREMENTS = {
    "A1": ("urls", "robots", "sitemap"), "A2": ("final_url",),
    "C1": ("viewport_results",), "E1": ("interactive_elements_mobile",),
    "E2": ("all_urls",), "E3": ("chromium_runs", "other_browser_runs"),
}


def evaluate_block(block_id, *, inputs=None, evidence=(), complete=False):
    handler = BLOCKS[block_id]
    result = {"block_id": block_id, "coverage": "partial", "evidence": list(evidence),
              "verdict": "NEOVĚŘENO"}
    if not complete or not evidence or any(not isinstance(ref, str) or not ref.strip() for ref in evidence):
        return result
    if not inputs or any(not inputs.get(key) for key in _REQUIRED_MEASUREMENTS.get(block_id, ())):
        return result
    try:
        arguments = signature(handler).bind(**inputs)
    except TypeError:
        return result
    if block_id == "A1" and any(not inputs[key].get("status") for key in ("robots", "sitemap")):
        return result
    if block_id in {"B1", "E1"} and not inputs.get("status_code" if block_id == "B1" else "not_found_status"):
        return result
    details = handler(*arguments.args, **arguments.kwargs)
    result["details"] = details
    result["verdict"] = {"PASS": "SPLNĚNO", "FAIL": "NESPLNĚNO"}.get(details["verdict"], "NEOVĚŘENO")
    return result
