"""Verify a return request before and after submission using project evidence."""

from decimal import DecimalException
import re

from .catalogue_evidence import _decimal
from .journey_evidence import observe_pinned_journey, run_context, web_submission_matches


PREVIEW = "SHOP-RETURN-01"
SUBMISSION = "SHOP-RETURN-02"
WEB_SUBMISSION = "SHOP-RETURN-03"
BACKEND = "SHOP-RETURN-04"
MAILBOX = "SHOP-RETURN-05"
FOLLOWUPS = {BACKEND, MAILBOX}
SPLIT_RETURN = {WEB_SUBMISSION, *FOLLOWUPS}
SCENARIOS = {PREVIEW, SUBMISSION, *SPLIT_RETURN}
PROFILE_FIELDS = dict.fromkeys(SCENARIOS, "returns")
ISOLATED_MODES = ("sandbox", "disabled")


def criteria(identity):
    return {f"C{index}": {"operator": "eq", "expected": True}
            for index in range(1, len(_CHECKS[identity]) + 1)}


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("A return identifier must be nonempty text")
    return value


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("A return count must be a nonnegative integer")
    return value


def _boolean(value):
    if type(value) is not bool:
        raise ValueError("A return flag must be a boolean")
    return value


def _request(value):
    quantity = _count(value["quantity"])
    if not quantity:
        raise ValueError("A return needs a positive quantity")
    return _text(value["order_id"]), _text(value["sku"]), quantity, _text(value["reason"])


def _money(value):
    raw = value["amount"]
    currency = _text(value["currency"])
    if not isinstance(raw, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("A refund needs a decimal amount and a currency")
    amount = _decimal(raw)
    if amount <= 0:
        raise ValueError("A refund needs a positive amount")
    return amount, currency


def validate_settings(identity, settings):
    if settings.get("applicable", criteria(identity)) != criteria(identity) or any(settings.get(key) for key in (
        "observations", "measurements", "evidence_bindings", "interaction", "interaction_id", "variant",
    )):
        raise ValueError(f"{identity} uses fixed criteria and pinned return evidence")
    config = settings.get("returns")
    common = {"request", "correlation_id", "evidence_sha256"}
    keys = common if identity == PREVIEW else common | {"return_status", "label_mode", "refund_mode", "refund"}
    if identity in SPLIT_RETURN:
        keys.add("return_id")
    if not isinstance(config, dict) or set(config) - keys:
        raise ValueError(f"{identity} requires return settings")
    try:
        _request(config["request"])
        _text(config["correlation_id"])
        if identity in SPLIT_RETURN:
            _text(config["return_id"])
        if identity != PREVIEW:
            _text(config["return_status"])
            if config.get("label_mode") not in ISOLATED_MODES or config.get("refund_mode") not in ISOLATED_MODES:
                raise ValueError("Label and refund modes must be sandbox or disabled")
            if config["refund_mode"] == "sandbox":
                _money(config["refund"])
            elif "refund" in config:
                raise ValueError("A disabled refund cannot have an expected payment")
    except (KeyError, TypeError, DecimalException) as error:
        raise ValueError(f"Incomplete return target for {identity}") from error
    digest = config.get("evidence_sha256")
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("Expected a return evidence SHA-256")


def context(identity, scope):
    return run_context(identity, scope, test_only=identity != PREVIEW)


def _valid_request(trace, config):
    request = trace["request"]
    actual = _request(request)
    eligible = _boolean(request["eligible"])
    return actual == _request(config["request"]) and eligible


def _no_effects_before_submission(trace, _config):
    before = trace["before_submission"]
    confirmation = _boolean(before["requires_submission"])
    effects = tuple(_count(before[key]) for key in ("returns_created", "refunds", "labels", "messages"))
    return confirmation and effects == (0, 0, 0, 0)


def _preview_barrier(trace, config):
    return _no_effects_before_submission(trace, config) and trace.get("after_submission") is None


def _one_return(trace, config):
    after = trace["after_submission"]
    submitted = _boolean(after["submitted_by_customer"])
    count = _count(after["returns_created"])
    case = after["return_case"]
    if case is None:
        return False
    _text(case["return_id"])
    return (submitted and count == 1 and _request(case) == _request(config["request"])
            and _text(case["status"]) == config["return_status"])


def _isolated_integrations(trace, config):
    after = trace["after_submission"]
    case = after["return_case"]
    return_id = _text(case["return_id"]) if case is not None else None
    external = tuple(_count(after[key]) for key in ("live_labels", "live_refunds"))
    label_mode, refund_mode = config["label_mode"], config["refund_mode"]
    mode_matches = (after["label_mode"], after["refund_mode"]) == (label_mode, refund_mode)

    label = after["sandbox_label"]
    labels = _count(after["sandbox_label_count"])
    if label_mode == "sandbox":
        label_matches = label is not None and label["return_id"] == return_id and labels == 1
        if label is not None:
            _text(label["label_id"])
    else:
        label_matches = label is None and labels == 0

    refund = after["sandbox_refund"]
    refunds = _count(after["sandbox_refund_count"])
    if refund_mode == "sandbox":
        refund_matches = (refund is not None and refund["return_id"] == return_id
                          and _money(refund) == _money(config["refund"]) and refunds == 1)
    else:
        refund_matches = refund is None and refunds == 0

    return return_id is not None and external == (0, 0) and mode_matches and label_matches and refund_matches


def _receipt(trace, config):
    after = trace["after_submission"]
    email = after["confirmation_email"]
    isolated_mail = _boolean(email["isolated_mailbox"])
    receipts = _count(email["count"])
    external = _count(after["external_messages"])
    return_id = config.get("return_id")
    if return_id is None:
        case = after["return_case"]
        return_id = _text(case["return_id"]) if case is not None else None
    return return_id is not None and email["return_id"] == return_id and isolated_mail and receipts == 1 and external == 0


def _isolated_outputs(trace, config):
    receipt = _receipt(trace, config)
    integrations = _isolated_integrations(trace, config)
    return receipt and integrations


def _web_confirmation(trace, config):
    return web_submission_matches(trace, config, "return_id")


def _recorded_return(trace, config):
    verified = _one_return(trace, config)
    return verified and trace["after_submission"]["return_case"]["return_id"] == config["return_id"]


_CHECKS = {
    PREVIEW: (_valid_request, _preview_barrier),
    SUBMISSION: (_valid_request, _no_effects_before_submission, _one_return, _isolated_outputs),
    WEB_SUBMISSION: (_valid_request, _no_effects_before_submission, _web_confirmation),
    BACKEND: (_recorded_return, _isolated_integrations),
    MAILBOX: (_receipt,),
}


def observations(root, identity, config, scope):
    return observe_pinned_journey(root, identity, config, context(identity, scope), _CHECKS[identity])
