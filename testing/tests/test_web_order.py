from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from core.coordinator import Coordinator
from core.web_audit.capture import put_blob
from core.web_audit.checkout import ORDER_BACKEND, ORDER_MAILBOX, ORDER_SUBMISSION, ORDER_WEB
from core.web_audit.profile import enqueue_profile
from core.web_audit.workflow import catalogue_results, handle_job


SCOPE = {"run_id": "order-fixture", "site_id": "fixture-shop", "environment": "test"}
ITEM = {"sku": "lamp-1", "variant": "black", "quantity": 1, "currency": "CZK", "unit_price": "125.00"}
CONFIG = {"item": ITEM, "checkout_total": "135.00", "correlation_id": "fixture-correlation"}


def trace(payment_mode):
    return {
        "context": {**SCOPE, "scenario_id": ORDER_SUBMISSION, "correlation_id": CONFIG["correlation_id"]},
        "checkout": {**ITEM, "total": "135.0"},
        "before_confirmation": {
            "requires_customer_confirmation": True, "orders_created": 0, "payments_created": 0,
            "fulfillments_started": 0,
        },
        "after_confirmation": {
            "confirmed_by_customer": True, "confirmation_id": "test-confirmation", "orders_created": 1,
            "live_payments": 0, "external_fulfillments": 0, "fulfillment_mode": "disabled",
            "payment_mode": payment_mode, "sandbox_payment_count": 1 if payment_mode == "sandbox" else 0,
            "sandbox_payment": {"order_id": "order-1", "currency": "CZK", "amount": "135.00"}
            if payment_mode == "sandbox" else None,
            "order": {**ITEM, "order_id": "order-1", "total": "135.00", "confirmation_id": "test-confirmation"},
            "confirmation_email": {"isolated_mailbox": True, "receipt_count": 1, "external_messages": 0,
                                   "order_id": "order-1"},
        },
    }


class ShopOrderTests(TestCase):
    def test_split_order_checks_use_separate_evidence_and_wait_for_web_confirmation(self):
        baseline = trace("sandbox")
        for web_visible, expected, backend_count in (
            (True, ("SPLNĚNO", "SPLNĚNO", "SPLNĚNO"), 1),
            (True, ("SPLNĚNO", "NESPLNĚNO", "SPLNĚNO"), 2),
            (False, ("NESPLNĚNO", "NEOVĚŘENO", "NEOVĚŘENO"), 1),
            (None, ("NEOVĚŘENO", "NEOVĚŘENO", "NEOVĚŘENO"), 1),
        ):
            with self.subTest(web_visible=web_visible, backend_count=backend_count):
                with TemporaryDirectory() as root, Coordinator() as queue:
                    backend = {**baseline["after_confirmation"], "orders_created": backend_count}
                    mail = backend.pop("confirmation_email")
                    records = {
                        ORDER_MAILBOX: {"after_confirmation": {"confirmation_email": mail}},
                        ORDER_BACKEND: {"after_confirmation": backend},
                        ORDER_WEB: {"checkout": baseline["checkout"], "before_confirmation": baseline["before_confirmation"],
                                    "web_submission": {"submitted_by_customer": True, "confirmation_visible": web_visible,
                                                       "order_id": "order-1"}},
                    }
                    scenarios = {}
                    for identity, record in records.items():
                        record["context"] = {**baseline["context"], "scenario_id": identity}
                        scenarios[identity] = {"checkout": {**CONFIG, "payment_mode": "sandbox", "order_id": "order-1",
                                                           "evidence_sha256": put_blob(root, json.dumps(record).encode())}}
                    plan = enqueue_profile(queue, SCOPE, {"scenarios": scenarios})

                    def unexpected(*_args):
                        self.fail("Split checkout must only read pinned project evidence")

                    while job := queue.claim("local"):
                        self.assertTrue(handle_job(queue, job, artifact_root=root, collect=unexpected,
                                                   observe=unexpected, interact=unexpected))
                    results = catalogue_results(queue, plan["jobs"])
                    for identity, verdict in zip((ORDER_WEB, ORDER_BACKEND, ORDER_MAILBOX), expected, strict=True):
                        self.assertEqual(results[identity]["verdict"], verdict, results[identity])
                        if verdict == "NEOVĚŘENO" and identity != ORDER_WEB:
                            self.assertEqual(results[identity]["blocked_by"]["job_id"], plan["jobs"][ORDER_WEB])

    def test_split_order_rejects_another_target_before_queueing(self):
        settings = {**CONFIG, "payment_mode": "sandbox", "order_id": "order-1"}
        with Coordinator() as queue:
            with self.assertRaisesRegex(ValueError, "same target and correlation"):
                enqueue_profile(queue, SCOPE, {"scenarios": {
                    ORDER_WEB: {"checkout": settings},
                    ORDER_MAILBOX: {"checkout": {**settings, "order_id": "different-order"}},
                }})
            self.assertIsNone(queue.claim("local"))

    def run_scenario(self, record, payment_mode="sandbox"):
        with TemporaryDirectory() as root, Coordinator() as queue:
            config = {**CONFIG, "payment_mode": payment_mode}
            if record is not None:
                config["evidence_sha256"] = put_blob(root, json.dumps(record).encode())
            plan = enqueue_profile(queue, SCOPE, {
                "scenarios": {ORDER_SUBMISSION: {"checkout": config}}, "finalize_report": True,
            })
            self.assertIsNone(plan["capture_id"])

            def unexpected(*_args):
                self.fail("Checkout evidence verification must not perform an external action")

            while job := queue.claim("local"):
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=unexpected, observe=unexpected,
                                           interact=unexpected, review=unexpected))
            report_ref = json.loads(queue.get_job(plan["report_job_id"])["artifact"])
            report = json.loads((Path(root) / report_ref["path"]).read_text())
            result = catalogue_results(queue, plan["jobs"])[ORDER_SUBMISSION]["result"]
            self.assertEqual(report["tests"][ORDER_SUBMISSION]["result"], result)
            return result

    def test_isolated_order_with_and_without_sandbox_payment(self):
        for mode in ("sandbox", "disabled"):
            with self.subTest(mode=mode):
                result = self.run_scenario(trace(mode), mode)
                self.assertEqual(result["verdict"], "SPLNĚNO")
                self.assertEqual([row["verdict"] for row in result["criteria"]], ["SPLNĚNO"] * 4)
                self.assertTrue(all(row["evidence"][0].startswith("artifact://sha256/") for row in result["criteria"]))

    def test_early_side_effects_and_wrong_checkout_are_reported(self):
        record = trace("sandbox")
        record["checkout"]["total"] = "136.00"
        record["before_confirmation"]["payments_created"] = 1
        self.assertEqual([row["verdict"] for row in self.run_scenario(record)["criteria"]],
                         ["NESPLNĚNO", "NESPLNĚNO", "SPLNĚNO", "SPLNĚNO"])

    def test_order_and_payment_must_match_and_stay_isolated(self):
        for overrides in (
            {"orders_created": 2}, {"live_payments": 1}, {"external_fulfillments": 1},
            {"confirmation_id": "wrong"}, {"sandbox_payment_count": 2},
            {"sandbox_payment": {"order_id": "wrong", "currency": "CZK", "amount": "135.00"}},
            {"sandbox_payment": {"order_id": "order-1", "currency": "EUR", "amount": "135.00"}},
            {"sandbox_payment": {"order_id": "order-1", "currency": "CZK", "amount": "13.50"}},
        ):
            with self.subTest(overrides=overrides):
                record = trace("sandbox")
                record["after_confirmation"].update(overrides)
                self.assertEqual(self.run_scenario(record)["criteria"][2]["verdict"], "NESPLNĚNO")
        self.assertEqual(self.run_scenario(trace("sandbox"), "disabled")["criteria"][2]["verdict"], "NESPLNĚNO")

    def test_receipt_must_be_unique_isolated_and_for_the_same_order(self):
        baseline = trace("sandbox")
        for field, value in (("order_id", "wrong"), ("receipt_count", 0), ("receipt_count", 2),
                             ("isolated_mailbox", False), ("external_messages", 1)):
            with self.subTest(field=field, value=value):
                record = deepcopy(baseline)
                record["after_confirmation"]["confirmation_email"][field] = value
                self.assertEqual(self.run_scenario(record)["criteria"][3]["verdict"], "NESPLNĚNO")
        del baseline["after_confirmation"]["confirmation_email"]
        self.assertEqual(self.run_scenario(baseline)["criteria"][3]["verdict"], "NEOVĚŘENO")

    def test_absent_or_foreign_evidence_is_unverified(self):
        record = trace("sandbox")
        record["context"]["scenario_id"] = "SHOP-AI-02"
        self.assertEqual(self.run_scenario(record)["verdict"], "NEOVĚŘENO")
        self.assertEqual(self.run_scenario(None)["verdict"], "NEOVĚŘENO")

    def test_rejects_production_and_live_payment_profile_before_queueing(self):
        for environment, mode, reason in (
            ("production", "sandbox", "requires environment test"), ("test", "live", "payment_mode sandbox or disabled"),
        ):
            with self.subTest(environment=environment), Coordinator() as queue:
                with self.assertRaisesRegex(ValueError, reason):
                    enqueue_profile(queue, {**SCOPE, "environment": environment}, {
                        "scenarios": {ORDER_SUBMISSION: {"checkout": {**CONFIG, "payment_mode": mode}}},
                        "notify": True,
                    })
                self.assertIsNone(queue.claim("local"))
