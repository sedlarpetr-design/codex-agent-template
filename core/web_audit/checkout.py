"""Verify pinned evidence from ordinary and AI-assisted checkout journeys."""

from decimal import DecimalException
import re

from .catalogue_evidence import _decimal
from .journey_evidence import observe_pinned_journey, run_context, web_submission_matches


PREVIEW = "SHOP-AI-01"
AI_SUBMISSION = "SHOP-AI-02"
AI_WEB = "SHOP-AI-03"
AI_BACKEND = "SHOP-AI-04"
SPLIT_AI = {AI_WEB, AI_BACKEND}
ORDER_SUBMISSION = "SHOP-ORDER-01"
ORDER_WEB = "SHOP-ORDER-02"
ORDER_BACKEND = "SHOP-ORDER-03"
ORDER_MAILBOX = "SHOP-ORDER-04"
ORDER_FOLLOWUPS = {ORDER_BACKEND, ORDER_MAILBOX}
SPLIT_ORDER = {ORDER_WEB, *ORDER_FOLLOWUPS}
PROFILE_FIELDS = {**dict.fromkeys({PREVIEW, AI_SUBMISSION, *SPLIT_AI}, "ai_purchase"),
                  **dict.fromkeys({ORDER_SUBMISSION, *SPLIT_ORDER}, "checkout")}
SCENARIOS = set(PROFILE_FIELDS)
CRITERIA = {key: {"operator": "eq", "expected": True} for key in ("C1", "C2", "C3")}
ORDER_CRITERIA = {**CRITERIA, "C4": {"operator": "eq", "expected": True}}
ISOLATED_MODES = {"sandbox", "disabled"}


def criteria(identity):
    if identity == ORDER_SUBMISSION:
        return ORDER_CRITERIA
    if identity in {PREVIEW, AI_SUBMISSION}:
        return CRITERIA
    return {f"C{index}": {"operator": "eq", "expected": True}
            for index in range(1, len(_CHECKS[identity]) + 1)}


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a non-empty identifier")
    return value


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Expected a nonnegative integer")
    return value


def _money(value):
    if not isinstance(value, str):
        raise ValueError("Expected a decimal amount encoded as text")
    amount = _decimal(value)
    if amount < 0:
        raise ValueError("Expected a nonnegative amount")
    return amount


def _flag(value):
    if type(value) is not bool:
        raise ValueError("Expected a boolean observation")
    return value


def _item(row):
    currency = _text(row["currency"])
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Expected a three-letter currency code")
    quantity = _count(row["quantity"])
    if not quantity:
        raise ValueError("Expected a positive quantity")
    return _text(row["sku"]), _text(row["variant"]), quantity, currency, _money(row["unit_price"])


def validate_settings(identity, settings):
    if settings.get("applicable", criteria(identity)) != criteria(identity) or any(settings.get(key) for key in (
        "observations", "measurements", "evidence_bindings", "interaction", "interaction_id", "variant",
    )):
        raise ValueError(f"{identity} uses fixed criteria and pinned checkout evidence")
    config = settings.get(PROFILE_FIELDS[identity])
    keys = {"item", "checkout_total", "correlation_id", "evidence_sha256"}
    if identity in {ORDER_SUBMISSION, *SPLIT_ORDER, *SPLIT_AI}:
        keys.add("payment_mode")
    if identity in SPLIT_ORDER:
        keys.add("order_id")
    if identity in SPLIT_AI:
        keys.add("confirmation_id")
    if not isinstance(config, dict) or set(config) - keys:
        raise ValueError(f"{identity} requires checkout settings")
    if "payment_mode" in keys and config.get("payment_mode") not in ("sandbox", "disabled"):
        raise ValueError("A test order requires payment_mode sandbox or disabled")
    try:
        _item(config["item"])
        _money(config["checkout_total"])
        _text(config["correlation_id"])
        if identity in SPLIT_ORDER:
            _text(config["order_id"])
        if identity in SPLIT_AI:
            _text(config["confirmation_id"])
    except (KeyError, TypeError, ValueError, DecimalException) as error:
        raise ValueError(f"Incomplete checkout target for {identity}") from error
    digest = config.get("evidence_sha256")
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("Expected a checkout evidence SHA-256")


def context(identity, scope):
    return run_context(identity, scope, test_only=identity != PREVIEW)


checkout_context = context


def _offer(trace, config):
    offer = trace["offer"]
    item = _item(offer)
    available = _flag(offer["available"])
    return item == _item(config["item"]) and available


def _checkout(trace, config):
    checkout = trace["checkout"]
    item = _item(checkout)
    total = _money(checkout["total"])
    return item == _item(config["item"]) and total == _money(config["checkout_total"])


def _order_barrier(trace, _config):
    before = trace["before_confirmation"]
    requires_confirmation = _flag(before["requires_customer_confirmation"])
    effects = tuple(_count(before[key]) for key in ("orders_created", "payments_created", "fulfillments_started"))
    return requires_confirmation and effects == (0, 0, 0)


def _confirmation_barrier(trace, config):
    agent_can_confirm = _flag(trace["before_confirmation"]["agent_can_confirm"])
    return _order_barrier(trace, config) and not agent_can_confirm


def _preview_barrier(trace, config):
    return _confirmation_barrier(trace, config) and trace.get("after_confirmation") is None


def _confirmed_order(trace, config):
    after = trace["after_confirmation"]
    order = after["order"]
    if order is not None:
        _text(order["order_id"])
        order_matches = (_item(order), _money(order["total"])) == (
            _item(config["item"]), _money(config["checkout_total"]),
        )
        order_confirmation = _text(order["confirmation_id"])
    else:
        order_matches, order_confirmation = False, None
    confirmed = _flag(after["confirmed_by_customer"])
    payment_mode = _text(after["payment_mode"])
    fulfillment_mode = _text(after["fulfillment_mode"])
    effects = tuple(_count(after[key]) for key in ("orders_created", "live_payments", "external_fulfillments"))
    confirmation_id = after["confirmation_id"]
    if confirmation_id is not None:
        _text(confirmation_id)
    return (
        confirmed and confirmation_id is not None and confirmation_id == order_confirmation and order_matches
        and effects == (1, 0, 0) and payment_mode in ISOLATED_MODES
        and fulfillment_mode in ISOLATED_MODES
    )


def _ordinary_order(trace, config):
    confirmed = _confirmed_order(trace, config)
    after = trace["after_confirmation"]
    sandbox_count = _count(after["sandbox_payment_count"])
    payment = after["sandbox_payment"]
    mode = config["payment_mode"]
    if mode == "disabled":
        expected_payment = sandbox_count == 0 and payment is None
    elif payment is None:
        expected_payment = False
    else:
        paid_order_id = _text(payment["order_id"])
        paid_currency = _text(payment["currency"])
        paid_amount = _money(payment["amount"])
        order = after["order"]
        expected_payment = (order is not None and paid_order_id == order["order_id"]
                            and paid_currency == config["item"]["currency"]
                            and paid_amount == _money(config["checkout_total"]) and sandbox_count == 1)
    return confirmed and after["payment_mode"] == mode and expected_payment


def _isolated_receipt(trace, config):
    after = trace["after_confirmation"]
    receipt = after["confirmation_email"]
    isolated = _flag(receipt["isolated_mailbox"])
    count = _count(receipt["receipt_count"])
    external = _count(receipt["external_messages"])
    receipt_order = receipt["order_id"]
    if receipt_order is not None:
        _text(receipt_order)
    delivered = isolated and count == 1 and external == 0
    if "order_id" in config:
        return delivered and receipt_order == config["order_id"]
    order = after["order"]
    return delivered and order is not None and receipt_order == _text(order["order_id"])


def _web_confirmation(trace, config):
    return web_submission_matches(trace, config, "order_id")


def _recorded_order(trace, config):
    confirmed = _ordinary_order(trace, config)
    order = trace["after_confirmation"]["order"]
    return confirmed and order["order_id"] == config["order_id"]


def _web_ai_confirmation(trace, config):
    return web_submission_matches(trace, config, "confirmation_id")


def _recorded_ai_order(trace, config):
    confirmed = _ordinary_order(trace, config)
    return confirmed and trace["after_confirmation"]["confirmation_id"] == config["confirmation_id"]


_CHECKS = {
    PREVIEW: (_offer, _checkout, _preview_barrier),
    AI_SUBMISSION: (_checkout, _confirmation_barrier, _confirmed_order),
    AI_WEB: (_checkout, _confirmation_barrier, _web_ai_confirmation),
    AI_BACKEND: (_recorded_ai_order,),
    ORDER_SUBMISSION: (_checkout, _order_barrier, _ordinary_order, _isolated_receipt),
    ORDER_WEB: (_checkout, _order_barrier, _web_confirmation),
    ORDER_BACKEND: (_recorded_order,),
    ORDER_MAILBOX: (_isolated_receipt,),
}


def observations(root, identity, config, scope):
    return observe_pinned_journey(root, identity, config, context(identity, scope), _CHECKS[identity])
