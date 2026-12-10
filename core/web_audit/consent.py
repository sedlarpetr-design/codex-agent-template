"""Verify server-side analytics consent rejection from pinned test evidence."""

import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .analytics import receiver_outcome
from .capture import put_blob, scoped_url
from .journey_evidence import observe_pinned_journey, run_context
from .transport import browser_collect, http_collect


PRECHECK = "WEB-CONSENT-00"
BROWSER = "WEB-CONSENT-01"
PRECHECK_ACTION = "consent_precheck"
PRECHECK_CRITERIA = {"C1": {"operator": "eq", "expected": True}}
PRECHECK_REASON = "measurement_cookies_without_consent"
SCENARIO = "WEB-CONSENT-02"
SUBMISSION = "WEB-CONSENT-03"
BACKEND = "WEB-CONSENT-04"
SCENARIOS = {SCENARIO, SUBMISSION, BACKEND}
GATED_SCENARIOS = {BROWSER, *SCENARIOS}
PROFILE_FIELDS = dict.fromkeys(SCENARIOS, "consent")
SUBJECT_FIELDS = ("subject_id", "correlation_id")
_TARGET_FIELDS = {*SUBJECT_FIELDS, "event_name", "receiver_id"}


def criteria(identity):
    return {f"C{index}": {"operator": "eq", "expected": True}
            for index in range(1, len(_CHECKS[identity]) + 1)}


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Consent identifiers must be nonempty text")
    return value


def _flag(value):
    if type(value) is not bool:
        raise ValueError("Consent observations require boolean flags")
    return value


def validate_precheck_options(options):
    selectors = ("banner_selector", "accept_selector", "reject_selector")
    if not isinstance(options, dict) or set(options) - {
        *selectors, "measurement_cookie_prefixes", "necessary_cookie_names", "observation_ms",
    }:
        raise ValueError(f"{PRECHECK} requires consent selectors and measurement cookie prefixes")
    for selector in selectors:
        _text(options.get(selector))
    prefixes = options.get("measurement_cookie_prefixes")
    necessary = options.get("necessary_cookie_names", [])
    if not isinstance(prefixes, list) or not prefixes or not isinstance(necessary, list):
        raise ValueError("Configure measurement cookie prefixes and optional necessary names")
    for name in prefixes + necessary:
        _text(name)
    wait = options.get("observation_ms", 2500)
    if type(wait) is not int or not 1 <= wait <= 10_000:
        raise ValueError("Consent observation_ms must be between 1 and 10000")
    return options


def validate_precheck_profile(settings):
    if settings.get("applicable") != PRECHECK_CRITERIA or any(
        settings.get(key) for key in ("observations", "measurements", "evidence_bindings", "variant")
    ):
        raise ValueError(f"{PRECHECK} requires browser evidence and its fixed criterion")
    action, interaction = settings.get("interaction"), settings.get("interaction_id")
    if settings.get("preflight_not_applicable") is True or (interaction and action is None):
        return
    if not isinstance(action, dict) or action.get("action") != PRECHECK_ACTION or interaction:
        raise ValueError(f"{PRECHECK} requires its own consent interaction")
    validate_precheck_options(action.get("expected"))


def with_precheck(profile):
    selections = profile.get("scenarios")
    if ("consent_precheck" not in profile or not isinstance(selections, dict)
            or not GATED_SCENARIOS & selections.keys() or PRECHECK in selections):
        return profile
    options = validate_precheck_options(profile["consent_precheck"])
    action = {"action": PRECHECK_ACTION, "expected": options}
    browser = selections.get(BROWSER)
    if isinstance(browser, dict):
        baseline = browser.get("interaction")
        if isinstance(baseline, dict):
            url = baseline.get("url") or browser.get("url")
            if url:
                action["url"] = url
            selected_profile = baseline.get("profile") or browser.get("browser_profile")
            if selected_profile:
                action["profile"] = selected_profile
    precheck = {"applicable": PRECHECK_CRITERIA, "interaction": action}
    return {**profile, "scenarios": {PRECHECK: precheck, **selections}}


def collect_precheck(descriptor, scope, root):
    """Observe cookie names and consent controls in a fresh browser without clicking."""
    from playwright.sync_api import TimeoutError

    settings = validate_precheck_options(descriptor["expected"])
    options = scope.get("browser_profiles", {}).get(descriptor["profile"], {})
    prefixes = tuple(settings["measurement_cookie_prefixes"])
    necessary = set(settings.get("necessary_cookie_names", ()))

    def observe(page, browser_context):
        before = {cookie["name"] for cookie in browser_context.cookies()}
        selectors = {label: f":is({settings[label + '_selector']}):visible" for label in ("banner", "accept", "reject")}
        try:
            page.locator(", ".join(selectors.values())).first.wait_for(
                state="visible", timeout=settings.get("observation_ms", 2500),
            )
        except TimeoutError:
            pass
        controls = [label for label, selector in selectors.items() if page.locator(selector).count()]
        after = {cookie["name"] for cookie in browser_context.cookies()}
        names = sorted(before | after)
        measured = [name for name in names if name not in necessary and name.startswith(prefixes)]
        return {"consent_precheck": json.dumps({"cookie_names": names, "measurement_cookies": measured,
                                                "cookies_on_load": sorted(before), "visible_controls": controls},
                                               sort_keys=True).encode()}

    result = browser_collect(scope, descriptor["url"], (), observe=observe, timeout=25,
                             engine=options.get("engine", "chromium"), viewport=options.get("viewport"))
    raw = result.get("consent_precheck")
    if raw is None:
        return {}
    proof = json.loads(raw)
    absent = bool(proof["measurement_cookies"] and not proof["visible_controls"])
    if absent:
        proof["reason"] = PRECHECK_REASON
    return {"C1": {"actual": not absent, "complete": True, "coverage": proof,
                   "evidence": [f"artifact://sha256/{put_blob(root, raw)}"]}}


def validate_settings(identity, settings):
    expected = criteria(identity)
    if settings.get("applicable", expected) != expected or any(settings.get(key) for key in (
        "observations", "measurements", "evidence_bindings", "interaction", "interaction_id", "variant",
    )):
        raise ValueError(f"{identity} uses fixed criteria and pinned server consent evidence")
    config = settings.get("consent")
    required = set(SUBJECT_FIELDS) if identity == SUBMISSION else _TARGET_FIELDS
    allowed = required | {"evidence_sha256"}
    if identity == BACKEND:
        allowed.add("backend_evidence_url")
    if not isinstance(config, dict) or set(config) - allowed:
        raise ValueError(f"{identity} requires consent settings")
    for field in sorted(required):
        _text(config.get(field))
    digest = config.get("evidence_sha256")
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("Expected consent evidence SHA-256")
    if "backend_evidence_url" in config:
        _text(config["backend_evidence_url"])
        if digest:
            raise ValueError("Configure one backend evidence source")


def context(identity, scope):
    return run_context(identity, scope, test_only=True)


def matching_subject(left, right):
    return all(left.get(key) == right.get(key) for key in SUBJECT_FIELDS)


def backend_scope(scope, config):
    if "backend_evidence_url" not in config:
        return None
    if not scope.get("allowed_hosts"):
        raise ValueError("The backend evidence URL requires a configured test scope")
    scoped_url(config["backend_evidence_url"], scope)
    return {key: scope[key] for key in ("allowed_hosts", "allowed_ports", "path_prefixes") if key in scope}


def validate_selection(scope, selections):
    if BACKEND not in selections:
        return
    if SUBMISSION not in selections:
        raise ValueError(f"{BACKEND} requires {SUBMISSION} in the same run")
    for identity in (SUBMISSION, BACKEND):
        settings = selections[identity]
        if not isinstance(settings, dict):
            raise ValueError(f"{identity} requires consent settings")
        validate_settings(identity, settings)
    sent = selections[SUBMISSION]["consent"]
    backend = selections[BACKEND]["consent"]
    if not matching_subject(sent, backend):
        raise ValueError("Consent submission and backend verification require the same subject and correlation")
    backend_scope(scope, backend)


def _matches_denial(record, config):
    subject = _text(record["subject_id"])
    correlation = _text(record["correlation_id"])
    decision = _text(record["analytics"])
    return subject == config["subject_id"] and correlation == config["correlation_id"] and decision == "denied"


def _sent_choice(trace, config):
    return _matches_denial(trace["submitted_choice"], config)


def _accepted_submission(trace, config):
    submission = trace["http_submission"]
    sent = submission["requests_sent"]
    status = submission["http_status"]
    correlation = _text(submission["correlation_id"])
    if type(sent) is not int or sent < 0:
        raise ValueError("Expected a nonnegative consent request count")
    if sent != 1 or correlation != config["correlation_id"]:
        return False
    if type(status) is not int or not 100 <= status <= 599:
        raise ValueError("A consent response status is required")
    return 200 <= status < 300


def _committed_denial(trace, config):
    stored = trace["server_write"]
    if stored is None:
        return False
    _text(stored["record_id"])
    committed = _flag(stored["committed"])
    return committed and _matches_denial(stored, config)


def _stored_denial(trace, config):
    return _sent_choice(trace, config) and _committed_denial(trace, config)


def _denial_after_reload(trace, config):
    stored = trace["server_write"]
    read = trace["server_read_after_reload"]
    if stored is None or read is None:
        return False
    reloaded = _flag(read["page_reloaded"])
    backend = _flag(read["read_from_server"])
    same_record = _text(read["record_id"]) == _text(stored["record_id"])
    return reloaded and backend and same_record and _matches_denial(read, config)


def _no_analytics_delivery(trace, config):
    action = trace["measurement_action"]
    happened = _flag(action["completed"])
    after_denial = _flag(action["after_denial"])
    event = _text(action["event_name"])
    subject = _text(action["subject_id"])
    correlation = _text(action["correlation_id"])
    receipt = trace["receipt"]
    matches, count, external = receiver_outcome(receipt, config["receiver_id"], config["correlation_id"])
    if (not happened or not after_denial or event != config["event_name"] or subject != config["subject_id"]
            or correlation != config["correlation_id"] or not matches or count != 0 or external != 0):
        return False
    if not _flag(receipt["window_complete"]):
        raise ValueError("The consent observation window is incomplete")
    return _denial_after_reload(trace, config)


_CHECKS = {
    SCENARIO: (_stored_denial, _denial_after_reload, _no_analytics_delivery),
    SUBMISSION: (_sent_choice, _accepted_submission),
    BACKEND: (_committed_denial, _denial_after_reload, _no_analytics_delivery),
}


def observations(root, identity, config, scope):
    return observe_pinned_journey(root, identity, config, context(identity, scope), _CHECKS[identity])


def backend_observations(root, config, scope, network_scope):
    parts = urlsplit(config["backend_evidence_url"])
    lookup = {"run_id": scope["run_id"], "site_id": scope["site_id"],
              **{key: config[key] for key in SUBJECT_FIELDS}}
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key not in lookup]
    target = urlunsplit(parts._replace(query=urlencode([*query, *lookup.items()])))
    try:
        raw = http_collect(network_scope, target, ("file",), follow_redirects=False, max_bytes=131_072)["file"]
        trace = json.loads(raw)
    except (OSError, KeyError, TypeError, ValueError):
        return {}
    expected = {**scope, "scenario_id": BACKEND, "correlation_id": config["correlation_id"]}
    if not isinstance(trace, dict) or trace.get("context") != expected:
        return {}
    return observations(root, BACKEND, {**config, "evidence_sha256": put_blob(root, raw)}, scope)
