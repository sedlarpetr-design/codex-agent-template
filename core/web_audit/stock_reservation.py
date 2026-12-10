"""Verify creation and release of stock reservations in isolated test carts."""

from datetime import datetime
import re

from .journey_evidence import observe_pinned_journey, run_context


SCENARIO = "SHOP-STOCK-01"
WEB_SCENARIO = "UX-WIKI-03"
SCENARIOS = {SCENARIO}
PROFILE_FIELDS = {SCENARIO: "stock_reservation"}
CRITERIA = {key: {"operator": "eq", "expected": True} for key in ("C1", "C2", "C3", "C4")}
_ITEM_FIELDS = ("sku", "variant", "warehouse_id")


def criteria(_identity):
    return CRITERIA


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Stock reservation identifiers must be nonempty text")
    return value


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Stock quantities must be nonnegative integers")
    return value


def _moment(value):
    moment = datetime.fromisoformat(_text(value))
    if moment.utcoffset() is None:
        raise ValueError("Stock reservation times require a time zone")
    return moment


def _item(record):
    return tuple(_text(record[field]) for field in _ITEM_FIELDS)


def validate_settings(identity, settings):
    if settings.get("applicable", CRITERIA) != CRITERIA or any(settings.get(key) for key in (
        "observations", "measurements", "evidence_bindings", "interaction", "interaction_id", "variant",
    )):
        raise ValueError(f"{identity} uses fixed criteria and pinned stock reservation evidence")
    config = settings.get("stock_reservation")
    allowed = {*_ITEM_FIELDS, "quantity", "correlation_id", "evidence_sha256"}
    if not isinstance(config, dict) or set(config) - allowed:
        raise ValueError(f"{identity} requires stock reservation settings")
    for field in (*_ITEM_FIELDS, "correlation_id"):
        _text(config.get(field))
    if _count(config.get("quantity")) == 0:
        raise ValueError("Select a positive reservation quantity")
    digest = config.get("evidence_sha256")
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("Expected stock reservation evidence SHA-256")


def context(identity, scope):
    return run_context(identity, scope, test_only=True)


def _reservation_matches(case, config):
    reservation = case["reserved"]
    _text(reservation["reservation_id"])
    cart_id = _text(reservation["cart_id"])
    quantity = _count(reservation["quantity"])
    before = _count(case["available_before"])
    after = _count(reservation["available"])
    created = _moment(reservation["created_at"])
    expires = _moment(reservation["expires_at"])
    return (_item(reservation) == _item(config) and cart_id == _text(case["cart_id"])
            and reservation["state"] == "active" and created < expires
            and quantity == config["quantity"] and before - after == quantity)


def _reservation_created(trace, config):
    return all(_reservation_matches(trace[name], config) for name in ("removed", "expired"))


def _released(case, config, reason, trigger_at):
    original = case["reserved"]
    receipt = case["after"]
    checked = _moment(receipt["checked_at"])
    state = _text(receipt["state"])
    if checked < trigger_at:
        if state == "released":
            return False
        raise ValueError("Release was checked before the expected trigger")
    if state != "released":
        return False
    released = _moment(receipt["released_at"])
    return (_item(receipt) == _item(config) and _text(receipt["cart_id"]) == _text(case["cart_id"])
            and _text(receipt["reservation_id"]) == _text(original["reservation_id"])
            and _text(receipt["reason"]) == reason and trigger_at <= released <= checked
            and _count(receipt["reserved_quantity"]) == 0
            and _count(receipt["available"]) == _count(case["available_before"]))


def _released_after_removal(trace, config):
    case = trace["removed"]
    removal = _moment(case["removed_at"])
    creation = _moment(case["reserved"]["created_at"])
    expiration = _moment(case["reserved"]["expires_at"])
    return creation <= removal < expiration and _released(case, config, "cart_removed", removal)


def _released_after_expiry(trace, config):
    case = trace["expired"]
    expiration = _moment(case["reserved"]["expires_at"])
    return _released(case, config, "expired", expiration)


def _isolated_carts(trace, config):
    isolation = trace["isolation"]
    isolated = isolation["sandbox_inventory"]
    if type(isolated) is not bool:
        raise ValueError("Stock isolation requires a boolean observation")
    warehouse = _text(isolation["warehouse_id"])
    outside = _count(isolation["external_reservations"])
    orders = _count(isolation["orders_created"])
    carts = [trace[name] for name in ("removed", "expired")]
    distinct_carts = len({_text(case["cart_id"]) for case in carts}) == 2
    distinct_reservations = len({_text(case["reserved"]["reservation_id"]) for case in carts}) == 2
    return (isolated and warehouse == config["warehouse_id"] and outside == 0 and orders == 0
            and distinct_carts and distinct_reservations)


_CHECKS = (_reservation_created, _released_after_removal, _released_after_expiry, _isolated_carts)


def observations(root, identity, config, scope):
    return observe_pinned_journey(root, identity, config, context(identity, scope), _CHECKS)
