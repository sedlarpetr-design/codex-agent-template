"""Default read-only handler for the shared queue lifecycle."""

import json
import os
from pathlib import Path

from .capture import put_blob
from .consent import PRECHECK_ACTION as CONSENT_PRECHECK_ACTION, collect_precheck
from .content_review import review_locally
from .registration import registration_preview, registration_submission
from .shop_search import shop_search_journey
from .journeys import criterion_journey, cross_browser_journey, keyboard_journey, language_switch, isolated_form_submission, secure_navigation
from .transport import browser_collect, http_collect
from .workflow import handle_job


def collect(scope, url, profile, kinds):
    browser_needed = profile != "default" or bool({"rendered_dom", "screenshot"} & set(kinds))
    if not browser_needed:
        return http_collect(scope, url, kinds)
    profiles = scope.get("browser_profiles", {})
    if profile != "default" and profile not in profiles:
        raise ValueError("Capture requested an unknown browser profile")
    options = profiles.get(profile, {})
    captured = {}
    browser_kinds = set(kinds) - {"file"}
    if browser_kinds:
        captured.update(browser_collect(
            scope, url, browser_kinds, engine=options.get("engine", "chromium"),
            viewport=options.get("viewport"),
        ))
    if "file" in kinds:
        captured.update(http_collect(scope, url, {"file"}))
    return captured


def handle(queue, job):
    artifact_root = os.environ.get("CODEX_WEB_AUDIT_ARTIFACTS")
    if not artifact_root:
        raise ValueError("Set CODEX_WEB_AUDIT_ARTIFACTS to the audit artifact directory")
    root = Path(artifact_root)

    def interact(descriptor, manifest):
        collector = {
            "reject_consent": collect_consent,
            CONSENT_PRECHECK_ACTION: collect_precheck,
            "keyboard_journey": keyboard_journey,
            "language_switch": language_switch,
            "criterion_journey": criterion_journey,
            "isolated_form_submission": isolated_form_submission,
            "registration_preview": registration_preview,
            "registration_submission": registration_submission,
            "shop_search": shop_search_journey,
            "secure_navigation": secure_navigation,
            "cross_browser_journey": cross_browser_journey,
        }.get(descriptor.get("action"))
        if manifest is None:
            return {}
        if descriptor.get("action") == "mapped_language_switch":
            from .language_switches import verify_mapped_switches

            scope = manifest["scope"]
            if any(descriptor[key] != scope[key] for key in ("environment", "run_id")):
                return {}
            return verify_mapped_switches(descriptor, manifest, root)
        if collector is None:
            return {}
        scope = manifest["scope"]
        if any(descriptor[key] != scope[key] for key in ("environment", "run_id")):
            return {}
        receipt_only = descriptor.get("action") == "isolated_form_submission" and descriptor.get("receipt_only") is True
        if not receipt_only and not any(
            row["url"] == descriptor.get("url") and row["profile"] == descriptor["profile"]
            for row in manifest["artifacts"]
        ):
            return {}
        if descriptor['action'] == 'shop_search':
            return shop_search_journey(descriptor, scope, root, manifest=manifest)
        return collector(descriptor, scope, root)

    payload = json.loads(job["payload"])
    route = payload.get("content_route") or {}
    from .language_checks import CHECKS

    if payload.get("scenario_id") in CHECKS:
        model = None
        if route.get("provider") == "local":
            if job["phase"] == "verify_cpu":
                # A local route is configured. Do not contact the endpoint during planning.
                model = True
            else:
                from core.local_llm import local_generator

                model = local_generator(route)
        return handle_job(queue, job, artifact_root=root, collect=collect, model=model)
    review = None
    if route.get("provider") == "local":
        def review(requests):
            return review_locally(requests, route)
    return handle_job(queue, job, artifact_root=root, collect=collect, interact=interact, review=review)


def collect_consent(descriptor, scope, root):
    """Observe the configured consent UI and same-host measurement cookies."""
    from playwright.sync_api import TimeoutError

    settings = descriptor["expected"]
    reject = settings["reject_selector"]
    rejected = settings["rejected_state_selector"]
    prefix = tuple(settings.get("measurement_cookie_prefixes") or ())
    if not reject or not rejected or any(not item for item in prefix):
        raise ValueError("Invalid consent selectors or cookie prefixes")
    url = descriptor["url"]

    def observe(page, context):
        def cookies():
            return sorted({item["name"] for item in context.cookies([url])})

        before = cookies()
        button = page.locator(reject)
        try:
            button.wait_for(state="visible", timeout=2500)
        except TimeoutError:
            return {"consent": json.dumps({"control_found": False, "before": before}).encode()}
        button.click()
        after = cookies()
        response = page.reload(wait_until="load")
        if response is None or not response.ok:
            return {}
        try:
            page.locator(rejected).wait_for(state="visible", timeout=2500)
            persisted = True
        except TimeoutError:
            persisted = False
        return {"consent": json.dumps({
            "control_found": True, "before": before, "after": after,
            "reloaded": cookies(), "persisted": persisted,
        }).encode()}

    result = browser_collect(scope, url, (), timeout=25, observe=observe)
    if "consent" not in result:
        return {}
    raw = result["consent"]
    actual = json.loads(raw)
    evidence = [f"artifact://sha256/{put_blob(root, raw)}"]
    observations = {"C1": {
        "complete": True, "actual": actual.get("persisted", False), "evidence": evidence,
    }}
    if prefix and actual["control_found"]:
        names = actual["before"] + actual["after"] + actual["reloaded"]
        observations["C2"] = {
            "complete": True, "actual": not any(name.startswith(prefix) for name in names),
            "evidence": evidence,
        }
    return observations
