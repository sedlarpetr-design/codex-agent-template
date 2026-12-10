"""Verify intercepted and isolated analytics events over pinned evidence."""

import json
import re

from .journey_evidence import observe_pinned_journey, run_context


PREVIEW = "WEB-MEASURE-02"
DELIVERY = "WEB-MEASURE-03"
WEB_DISPATCH = "WEB-MEASURE-04"
COLLECTOR = "WEB-MEASURE-05"
SCENARIOS = {PREVIEW, DELIVERY, WEB_DISPATCH, COLLECTOR}
PROFILE_FIELDS = dict.fromkeys(SCENARIOS, "analytics")
CRITERIA = {key: {"operator": "eq", "expected": True} for key in ("C1", "C2")}


def criteria(identity):
    return {"C1": CRITERIA["C1"]} if identity == COLLECTOR else CRITERIA


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Analytics identifiers must be nonempty text")
    return value


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Analytics counts must be nonnegative integers")
    return value


def _boolean(value):
    if type(value) is not bool:
        raise ValueError("Analytics isolation must be a boolean")
    return value


def _parameters(value):
    if not isinstance(value, dict) or any(not isinstance(key, str) or not key.strip() for key in value):
        raise ValueError("Analytics parameters must be a JSON object with nonempty names")
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def validate_settings(identity, settings):
    expected = criteria(identity)
    if settings.get("applicable", expected) != expected or any(settings.get(key) for key in (
        "observations", "measurements", "evidence_bindings", "interaction", "interaction_id", "variant",
    )):
        raise ValueError(f"{identity} uses fixed criteria and pinned analytics evidence")
    config = settings.get("analytics")
    keys = {"event_name", "parameters", "correlation_id", "evidence_sha256"}
    if identity != PREVIEW:
        keys.add("receiver_id")
    if not isinstance(config, dict) or set(config) - keys:
        raise ValueError(f"{identity} requires analytics settings")
    try:
        _text(config["event_name"])
        _text(config["correlation_id"])
        _parameters(config["parameters"])
        if identity != PREVIEW:
            _text(config["receiver_id"])
    except (KeyError, TypeError) as error:
        raise ValueError(f"Incomplete analytics target for {identity}") from error
    digest = config.get("evidence_sha256")
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("Expected analytics evidence SHA-256")


def context(identity, scope):
    return run_context(identity, scope, test_only=identity != PREVIEW)


def _matches_event(event, config):
    name = _text(event["name"])
    correlation = _text(event["correlation_id"])
    parameters = _parameters(event["parameters"])
    return (name == config["event_name"] and correlation == config["correlation_id"]
            and parameters == _parameters(config["parameters"]))


def _event(trace, config):
    return _matches_event(trace["event"], config)


def _before_delivery(trace, _config):
    capture = trace["capture"]
    blocked = _boolean(capture["blocked_before_network"])
    intercepted = _count(capture["intercepted_count"])
    forwarded = _count(capture["forwarded_count"])
    return blocked and intercepted == 1 and forwarded == 0 and trace.get("receipt") is None


def receiver_outcome(receipt, receiver_id, correlation_id):
    isolated = _boolean(receipt["isolated_receiver"])
    receiver = _text(receipt["receiver_id"])
    correlation = _text(receipt["correlation_id"])
    count = _count(receipt["count"])
    external = _count(receipt["external_deliveries"])
    return isolated and receiver == receiver_id and correlation == correlation_id, count, external


def _isolated_delivery(trace, config):
    receipt = trace["receipt"]
    matches, count, external = receiver_outcome(receipt, config["receiver_id"], config["correlation_id"])
    return matches and count == 1 and external == 0 and _matches_event(receipt["event"], config)


def _isolated_dispatch(trace, config):
    dispatch = trace["dispatch"]
    receiver = _text(dispatch["receiver_id"])
    isolated = _boolean(dispatch["isolated_receiver"])
    forwarded = _count(dispatch["forwarded_count"])
    external = _count(dispatch["external_requests"])
    return isolated and receiver == config["receiver_id"] and forwarded == 1 and external == 0


_CHECKS = {
    PREVIEW: (_event, _before_delivery),
    DELIVERY: (_event, _isolated_delivery),
    WEB_DISPATCH: (_event, _isolated_dispatch),
    COLLECTOR: (_isolated_delivery,),
}


def observations(root, identity, config, scope):
    return observe_pinned_journey(root, identity, config, context(identity, scope), _CHECKS[identity])
