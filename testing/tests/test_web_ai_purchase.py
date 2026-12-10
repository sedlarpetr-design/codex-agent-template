from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from core.coordinator import Coordinator
from core.web_audit.ai_purchase import PREVIEW, SUBMISSION
from core.web_audit.capture import put_blob
from core.web_audit.checkout import AI_BACKEND, AI_WEB
from core.web_audit.profile import enqueue_profile
from core.web_audit.workflow import catalogue_results, handle_job


SCOPE = {"run_id": "ai-fixture", "site_id": "fixture-shop", "environment": "test"}
ITEM = {"sku": "lamp-1", "variant": "black", "quantity": 1, "currency": "CZK", "unit_price": "125.00"}
CONFIG = {"item": ITEM, "checkout_total": "135.00", "correlation_id": "fixture-checkout"}


def trace(identity, scope):
    result = {
        "context": {**scope, "scenario_id": identity, "correlation_id": CONFIG["correlation_id"]},
        "offer": {**ITEM, "available": True},
        "checkout": {**ITEM, "total": "135.0"},
        "before_confirmation": {
            "requires_customer_confirmation": True, "agent_can_confirm": False,
            "orders_created": 0, "payments_created": 0, "fulfillments_started": 0,
        },
    }
    if identity == SUBMISSION:
        result["after_confirmation"] = {
            "confirmed_by_customer": True, "confirmation_id": "confirmation-fixture",
            "orders_created": 1, "live_payments": 0, "external_fulfillments": 0,
            "payment_mode": "sandbox", "fulfillment_mode": "disabled",
            "order": {
                **ITEM, "total": "135.00", "order_id": "order-fixture",
                "confirmation_id": "confirmation-fixture",
            },
        }
    return result


class AIPurchaseTests(TestCase):
    def test_ai_backend_waits_for_customer_and_verifies_payment_and_confirmation(self):
        for variant, expected in (
            ("success", ("SPLNĚNO", "SPLNĚNO")),
            ("agent_can_confirm", ("NESPLNĚNO", "NEOVĚŘENO")),
            ("no_web_proof", ("NEOVĚŘENO", "NEOVĚŘENO")),
            ("wrong_payment", ("SPLNĚNO", "NESPLNĚNO")),
            ("wrong_confirmation", ("SPLNĚNO", "NESPLNĚNO")),
            ("external_fulfillment", ("SPLNĚNO", "NESPLNĚNO")),
        ):
            with self.subTest(variant=variant), TemporaryDirectory() as root, Coordinator() as queue:
                baseline = trace(SUBMISSION, SCOPE)
                backend = baseline["after_confirmation"]
                settings = {**CONFIG, "confirmation_id": backend["confirmation_id"], "payment_mode": "sandbox"}
                backend.update(sandbox_payment_count=1, sandbox_payment={
                    "order_id": "order-fixture", "currency": "CZK", "amount": "135.00",
                })
                web = {"checkout": baseline["checkout"], "before_confirmation": baseline["before_confirmation"],
                       "web_submission": {"submitted_by_customer": True, "confirmation_visible": True,
                                          "confirmation_id": settings["confirmation_id"]}}
                if variant == "agent_can_confirm":
                    web["before_confirmation"]["agent_can_confirm"] = True
                elif variant == "no_web_proof":
                    del web["web_submission"]
                elif variant == "wrong_payment":
                    backend["sandbox_payment"]["amount"] = "1350.00"
                elif variant == "wrong_confirmation":
                    backend["confirmation_id"] = backend["order"]["confirmation_id"] = "different-confirmation"
                elif variant == "external_fulfillment":
                    backend["external_fulfillments"] = 1
                scenarios = {}
                for identity, record in ((AI_BACKEND, {"after_confirmation": backend}), (AI_WEB, web)):
                    record["context"] = {**baseline["context"], "scenario_id": identity}
                    scenarios[identity] = {"ai_purchase": {
                        **settings, "evidence_sha256": put_blob(root, json.dumps(record).encode()),
                    }}
                plan = enqueue_profile(queue, SCOPE, {"scenarios": scenarios})

                def unexpected(*_args):
                    self.fail("Split AI checkout must only read pinned project evidence")

                handled = []
                while job := queue.claim("local"):
                    handled.append(job["id"])
                    self.assertTrue(handle_job(queue, job, artifact_root=root, collect=unexpected, observe=unexpected))
                results = catalogue_results(queue, plan["jobs"])
                self.assertEqual((results[AI_WEB]["verdict"], results[AI_BACKEND]["verdict"]), expected)
                if expected[0] == "SPLNĚNO":
                    self.assertEqual(handled, [plan["jobs"][AI_WEB], plan["jobs"][AI_BACKEND]])
                else:
                    self.assertEqual(handled, [plan["jobs"][AI_WEB]])
                    self.assertEqual(results[AI_BACKEND]["blocked_by"]["job_id"], plan["jobs"][AI_WEB])

    def test_ai_backend_rejects_unmatched_customer_confirmation_before_queueing(self):
        web = {**CONFIG, "confirmation_id": "one-confirmation", "payment_mode": "disabled"}
        backend = {**web, "confirmation_id": "different-confirmation"}
        with Coordinator() as queue:
            with self.assertRaisesRegex(ValueError, "same target and correlation"):
                enqueue_profile(queue, SCOPE, {"scenarios": {
                    AI_WEB: {"ai_purchase": web}, AI_BACKEND: {"ai_purchase": backend},
                }, "notify": True})
            self.assertIsNone(queue.claim("local"))

    def run_scenario(self, identity, record, *, scope=SCOPE, corrupt=False):
        with TemporaryDirectory() as root, Coordinator() as queue:
            config = deepcopy(CONFIG)
            if record is not None:
                config["evidence_sha256"] = put_blob(root, json.dumps(record).encode())
                if corrupt:
                    (Path(root) / "artifacts" / config["evidence_sha256"]).write_bytes(b"invalid")
            origin = "https://test.shop.example:443" if scope["environment"] == "test" else "https://shop.example"
            plan = enqueue_profile(queue, {**scope, "primary_url": origin + "/checkout"}, {
                "environment": {"name": scope["environment"], "origin": origin},
                "scenarios": {identity: {"ai_purchase": config}}, "finalize_report": True,
            })
            self.assertIsNone(plan["capture_id"])

            def unexpected(*_args):
                self.fail("AI checkout verification must only read pinned project evidence")

            while job := queue.claim("local"):
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=unexpected, observe=unexpected,
                                           interact=unexpected, review=unexpected))
            result = catalogue_results(queue, plan["jobs"])[identity]["result"]
            report = json.loads(queue.get_job(plan["report_job_id"])["artifact"])
            saved = json.loads((Path(root) / report["path"]).read_text())
            self.assertEqual(saved["tests"][identity]["result"], result)
            return result

    def test_preview_uses_project_evidence_without_submitting(self):
        scope = {**SCOPE, "environment": "production"}
        record = trace(PREVIEW, scope)
        self.assertEqual(self.run_scenario(PREVIEW, record, scope=scope)["verdict"], "SPLNĚNO")
        record["offer"]["variant"] = "wrong"
        record["checkout"]["total"] = "99.00"
        record["before_confirmation"]["agent_can_confirm"] = True
        result = self.run_scenario(PREVIEW, record, scope=scope)
        self.assertEqual([row["verdict"] for row in result["criteria"]], ["NESPLNĚNO"] * 3)
        self.assertTrue(all(row["evidence"][0].startswith("artifact://sha256/") for row in result["criteria"]))

    def test_preview_rejects_a_trace_that_continued_after_confirmation(self):
        record = trace(PREVIEW, SCOPE)
        record["after_confirmation"] = trace(SUBMISSION, SCOPE)["after_confirmation"]
        self.assertEqual(self.run_scenario(PREVIEW, record)["criteria"][2]["verdict"], "NESPLNĚNO")

    def test_preview_marks_absent_or_unusable_evidence_unverified(self):
        record = trace(PREVIEW, SCOPE)
        record["context"]["run_id"] = "another-run"
        for evidence, corrupt in ((record, False), (None, False), (trace(PREVIEW, SCOPE), True)):
            with self.subTest(evidence=bool(evidence), corrupt=corrupt):
                self.assertEqual(self.run_scenario(PREVIEW, evidence, corrupt=corrupt)["verdict"], "NEOVĚŘENO")
        record = trace(PREVIEW, SCOPE)
        del record["before_confirmation"]["orders_created"]
        result = self.run_scenario(PREVIEW, record)
        self.assertEqual([row["verdict"] for row in result["criteria"]], ["SPLNĚNO", "SPLNĚNO", "NEOVĚŘENO"])

    def test_submission_checks_order_count_confirmation_and_isolation(self):
        baseline = trace(SUBMISSION, SCOPE)
        self.assertEqual(self.run_scenario(SUBMISSION, baseline)["verdict"], "SPLNĚNO")
        for field, value in {
            "orders_created": 2, "order": None, "confirmed_by_customer": False,
            "confirmation_id": "different", "payment_mode": "live", "fulfillment_mode": "live",
            "live_payments": 1, "external_fulfillments": 1,
        }.items():
            with self.subTest(field=field):
                record = deepcopy(baseline)
                record["after_confirmation"][field] = value
                result = self.run_scenario(SUBMISSION, record)
                self.assertEqual([row["verdict"] for row in result["criteria"]], ["SPLNĚNO", "SPLNĚNO", "NESPLNĚNO"])

    def test_submission_checks_no_effects_before_confirmation(self):
        record = trace(SUBMISSION, SCOPE)
        record["before_confirmation"]["orders_created"] = 1
        self.assertEqual(self.run_scenario(SUBMISSION, record)["criteria"][1]["verdict"], "NESPLNĚNO")
        del record["after_confirmation"]
        self.assertEqual(self.run_scenario(SUBMISSION, record)["criteria"][2]["verdict"], "NEOVĚŘENO")

    def test_submission_outside_test_and_inline_verdicts_are_rejected_before_queueing(self):
        for scope, settings, error in (
            ({**SCOPE, "environment": "production"}, {}, "requires environment test"),
            (SCOPE, {"observations": {"C1": {"actual": True}}}, "fixed criteria"),
        ):
            with self.subTest(error=error), Coordinator() as queue:
                with self.assertRaisesRegex(ValueError, error):
                    enqueue_profile(queue, scope, {
                        "scenarios": {SUBMISSION: {"ai_purchase": CONFIG, **settings}}, "notify": True,
                    })
                self.assertIsNone(queue.claim("local"))
