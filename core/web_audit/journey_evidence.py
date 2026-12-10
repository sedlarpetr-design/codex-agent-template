"""Read a checksummed project journey bound to a single scenario and run."""

from decimal import DecimalException
import json

from .capture import read_blob


def run_context(identity, scope, *, test_only):
    context = {key: scope.get(key) for key in ("run_id", "site_id", "environment")}
    if any(not isinstance(value, str) or not value.strip() for value in context.values()):
        raise ValueError(f"{identity} requires the project site, run and environment")
    if test_only and context["environment"] != "test":
        raise ValueError(f"{identity} requires environment test")
    return context


def same_journey_settings(first, second):
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    settings = ({key: value for key, value in item.items() if key != "evidence_sha256"} for item in (first, second))
    try:
        previous, current = (json.dumps(item, sort_keys=True, allow_nan=False) for item in settings)
    except (TypeError, ValueError):
        return False
    return previous == current


def web_submission_matches(trace, config, id_field):
    submitted = trace["web_submission"]
    customer = submitted["submitted_by_customer"]
    visible = submitted["confirmation_visible"]
    if type(customer) is not bool or type(visible) is not bool:
        raise ValueError("Expected boolean web submission observations")
    return customer and visible and submitted[id_field] == config[id_field]


def observe_pinned_journey(root, identity, config, context, checks):
    digest = config.get("evidence_sha256")
    if not digest:
        return {}
    try:
        trace = json.loads(read_blob(root, digest))
    except (OSError, ValueError):
        return {}
    expected = {**context, "scenario_id": identity, "correlation_id": config["correlation_id"]}
    if not isinstance(trace, dict) or trace.get("context") != expected:
        return {}

    evidence = [f"artifact://sha256/{digest}"]
    result = {}
    for key, check in enumerate(checks, start=1):
        try:
            actual = check(trace, config)
        except (KeyError, TypeError, ValueError, DecimalException):
            continue
        result[f"C{key}"] = {"actual": actual, "complete": True, "evidence": evidence}
    return result
