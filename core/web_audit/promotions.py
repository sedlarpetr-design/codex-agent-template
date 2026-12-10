"""Verify limited coupon redemption in an isolated ecommerce test."""

import re

from .journey_evidence import observe_pinned_journey, run_context


WEB_SCENARIO = "SHOP-PROMO-01"
SCENARIO = "SHOP-PROMO-02"
SCENARIOS = {SCENARIO}
PROFILE_FIELDS = {SCENARIO: "promotion"}
CRITERIA = {key: {"operator": "eq", "expected": True} for key in ("C1", "C2", "C3", "C4")}
_TARGET_FIELDS = ("correlation_id", "limit_id", "coupon_id", "invalid_coupon_id")


def criteria(_identity):
    return CRITERIA


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Promotion identifiers must be nonempty text")
    return value


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Promotion counters must be nonnegative integers")
    return value


def _flag(value):
    if type(value) is not bool:
        raise ValueError("Promotion observations require boolean flags")
    return value


def validate_settings(identity, settings):
    if settings.get("applicable", CRITERIA) != CRITERIA or any(settings.get(key) for key in (
        "observations", "measurements", "evidence_bindings", "interaction", "interaction_id", "variant",
    )):
        raise ValueError(f"{identity} uses fixed criteria and pinned coupon limit evidence")
    config = settings.get("promotion")
    if not isinstance(config, dict) or set(config) - {*_TARGET_FIELDS, "abandoned_consumes", "evidence_sha256"}:
        raise ValueError(f"{identity} requires promotion settings")
    for field in _TARGET_FIELDS:
        _text(config.get(field))
    if config["coupon_id"] == config["invalid_coupon_id"]:
        raise ValueError("Use distinct test identifiers for the valid and invalid coupons")
    _flag(config.get("abandoned_consumes"))
    digest = config.get("evidence_sha256")
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("Expected coupon limit evidence SHA-256")


def context(identity, scope):
    return run_context(identity, scope, test_only=True)


def _redemption_matches(case, config, coupon_id, expected_count):
    limit = _text(case["limit_id"])
    applied_code = _text(case["entered_coupon_id"])
    before = _count(case["remaining_before"])
    after = _count(case["remaining_after"])
    actual_count = _count(case["redemption_count"])
    return (limit == config["limit_id"] and applied_code == coupon_id and before > 0
            and actual_count == expected_count and before - after == expected_count)


def _confirmed_order_consumes_once(trace, config):
    case = trace["confirmed"]
    applied = _flag(case["accepted"])
    confirmed = _flag(case["order_confirmed"])
    order = _text(case["order_id"]) if case["order_id"] is not None else None
    redemption_order = _text(case["redemption_order_id"]) if case["redemption_order_id"] is not None else None
    return (applied and confirmed and order is not None and order == redemption_order
            and _redemption_matches(case, config, config["coupon_id"], 1))


def _invalid_code_preserves_limit(trace, config):
    case = trace["invalid"]
    accepted = _flag(case["accepted"])
    return not accepted and _redemption_matches(case, config, config["invalid_coupon_id"], 0)


def _abandoned_checkout_follows_policy(trace, config):
    case = trace["abandoned"]
    accepted = _flag(case["accepted"])
    abandoned = _flag(case["checkout_abandoned"])
    confirmed = _flag(case["order_confirmed"])
    if not (accepted and abandoned) or confirmed:
        return False
    if not _flag(case["settled"]):
        raise ValueError("The configured abandonment window is still open")
    return _redemption_matches(case, config, config["coupon_id"], int(config["abandoned_consumes"]))


def _isolated_checkout_sessions(trace, config):
    isolation = trace["isolation"]
    isolated = _flag(isolation["isolated_campaign"])
    limit_id = _text(isolation["limit_id"])
    external = _count(isolation["external_redemptions"])
    sessions = {_text(trace[case]["checkout_id"]) for case in ("confirmed", "invalid", "abandoned")}
    return isolated and limit_id == config["limit_id"] and external == 0 and len(sessions) == 3


_CHECKS = (_confirmed_order_consumes_once, _invalid_code_preserves_limit, _abandoned_checkout_follows_policy,
           _isolated_checkout_sessions)


def observations(root, identity, config, scope):
    return observe_pinned_journey(root, identity, config, context(identity, scope), _CHECKS)
