from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from core.coordinator import Coordinator
from core.web_audit.capture import put_blob
from core.web_audit.profile import enqueue_profile
from core.web_audit.promotions import SCENARIO, WEB_SCENARIO
from core.web_audit.workflow import catalogue_results, enqueue_catalogue, handle_job


SCOPE = {"run_id": "promo-fixture", "site_id": "fixture-shop", "environment": "test"}
CONFIG = {"correlation_id": "promo-correlation", "limit_id": "limit-fixture",
          "coupon_id": "valid-fixture", "invalid_coupon_id": "invalid-fixture"}


def trace(abandoned_consumes=False):
    captured = int(abandoned_consumes)
    return {
        "context": {**SCOPE, "scenario_id": SCENARIO, "correlation_id": CONFIG["correlation_id"]},
        "confirmed": {
            "checkout_id": "checkout-confirmed", "limit_id": CONFIG["limit_id"], "entered_coupon_id": CONFIG["coupon_id"],
            "remaining_before": 3, "remaining_after": 2, "redemption_count": 1, "accepted": True,
            "order_confirmed": True, "order_id": "order-fixture", "redemption_order_id": "order-fixture",
        },
        "invalid": {
            "checkout_id": "checkout-invalid", "limit_id": CONFIG["limit_id"], "entered_coupon_id": CONFIG["invalid_coupon_id"],
            "remaining_before": 2, "remaining_after": 2, "redemption_count": 0, "accepted": False,
        },
        "abandoned": {
            "checkout_id": "checkout-abandoned", "limit_id": CONFIG["limit_id"], "entered_coupon_id": CONFIG["coupon_id"],
            "remaining_before": 2, "remaining_after": 2 - captured, "redemption_count": captured,
            "accepted": True, "checkout_abandoned": True, "order_confirmed": False, "settled": True,
        },
        "isolation": {"limit_id": CONFIG["limit_id"], "isolated_campaign": True, "external_redemptions": 0},
    }


def web_settings(root, verdict=True):
    observed = {"C2": True, "C3": True}
    if verdict is not None:
        observed["C1"] = verdict
    raw = json.dumps(observed).encode()
    file = Path(root) / "promotion-web.json"
    file.write_bytes(raw)
    digest = sha256(raw).hexdigest()
    keys = ("C1", "C2", "C3")
    return {
        "applicable": {key: {"operator": "eq", "expected": True} for key in keys},
        "evidence_bindings": {
            key: {"scalar": True, "cases": {"primary": {"file": file.name, "sha256": digest, "path": [key]}}}
            for key in keys
        },
    }


class PromotionLimitTests(TestCase):
    def run_scenario(self, record, *, abandoned_consumes=False):
        with TemporaryDirectory() as root, Coordinator() as queue:
            settings = {**CONFIG, "abandoned_consumes": abandoned_consumes}
            if record is not None:
                settings["evidence_sha256"] = put_blob(root, json.dumps(record).encode())
            plan = enqueue_profile(queue, SCOPE, {
                "scenarios": {SCENARIO: {"promotion": settings}, WEB_SCENARIO: web_settings(root)},
                "finalize_report": True,
            })
            self.assertIsNone(plan["capture_id"])

            def unexpected(*_args):
                self.fail("Promotion verification must only read pinned project evidence")

            while job := queue.claim("local"):
                inspect_override = unexpected if job["id"] == plan["jobs"][SCENARIO] else None
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=unexpected, observe=inspect_override,
                                           interact=unexpected, review=unexpected))
            outcome = catalogue_results(queue, plan["jobs"])[SCENARIO]["result"]
            report = json.loads(queue.get_job(plan["report_job_id"])["artifact"])
            saved = json.loads((Path(root) / report["path"]).read_text())
            self.assertEqual(saved["tests"][SCENARIO]["result"], outcome)
            return outcome

    def test_exactly_one_redemption_on_order_and_both_supported_abandonment_policies(self):
        for consumed in (False, True):
            with self.subTest(consumed=consumed):
                result = self.run_scenario(trace(consumed), abandoned_consumes=consumed)
                self.assertEqual(result["verdict"], "SPLNĚNO")
                self.assertEqual([row["verdict"] for row in result["criteria"]], ["SPLNĚNO"] * 4)
                self.assertTrue(all(row["evidence"][0].startswith("artifact://sha256/") for row in result["criteria"]))

    def test_confirmed_order_and_invalid_code_must_match_the_same_limit(self):
        for case, field, value, criterion in (
            ("confirmed", "redemption_count", 2, 0), ("confirmed", "redemption_order_id", "another-order", 0),
            ("confirmed", "remaining_after", 3, 0), ("confirmed", "limit_id", "another-limit", 0),
            ("invalid", "remaining_after", 1, 1), ("invalid", "accepted", True, 1),
            ("invalid", "entered_coupon_id", "unrelated-fixture", 1),
        ):
            with self.subTest(case=case, field=field):
                record = trace()
                record[case][field] = value
                result = self.run_scenario(record)
                self.assertEqual(result["criteria"][criterion]["verdict"], "NESPLNĚNO")

    def test_rejecting_an_invalid_code_does_not_prove_a_limit_that_was_already_empty(self):
        record = trace()
        record["invalid"].update(remaining_before=0, remaining_after=0)
        self.assertEqual(self.run_scenario(record)["criteria"][1]["verdict"], "NESPLNĚNO")

    def test_abandoned_checkout_needs_settled_evidence_and_expected_quota(self):
        self.assertEqual(self.run_scenario(trace(True))["criteria"][2]["verdict"], "NESPLNĚNO")
        self.assertEqual(self.run_scenario(trace(), abandoned_consumes=True)["criteria"][2]["verdict"], "NESPLNĚNO")
        record = trace()
        record["abandoned"]["settled"] = False
        self.assertEqual(self.run_scenario(record)["criteria"][2]["verdict"], "NEOVĚŘENO")
        record["abandoned"]["order_confirmed"] = True
        self.assertEqual(self.run_scenario(record)["criteria"][2]["verdict"], "NESPLNĚNO")

    def test_independent_checkout_sessions_and_sandbox_campaign_are_required(self):
        for section, key, value in (
            ("invalid", "checkout_id", "checkout-confirmed"), ("isolation", "isolated_campaign", False),
            ("isolation", "limit_id", "another-limit"), ("isolation", "external_redemptions", 1),
        ):
            with self.subTest(key=key):
                record = trace()
                record[section][key] = value
                self.assertEqual(self.run_scenario(record)["criteria"][3]["verdict"], "NESPLNĚNO")

    def test_foreign_or_missing_evidence_is_unverified(self):
        record = trace()
        record["context"]["run_id"] = "previous-run"
        self.assertEqual(self.run_scenario(record)["verdict"], "NEOVĚŘENO")
        self.assertEqual(self.run_scenario(None)["verdict"], "NEOVĚŘENO")

    def test_production_and_inline_results_are_rejected_before_jobs_are_created(self):
        for environment, options, error in (
            ("production", {}, "requires environment test"),
            ("test", {"observations": {"C1": {"actual": True}}}, "fixed criteria"),
        ):
            with self.subTest(environment=environment), TemporaryDirectory() as root, Coordinator() as queue:
                with self.assertRaisesRegex(ValueError, error):
                    enqueue_profile(queue, {**SCOPE, "environment": environment}, {
                        "scenarios": {
                            WEB_SCENARIO: web_settings(root),
                            SCENARIO: {"promotion": {**CONFIG, "abandoned_consumes": False}, **options},
                        },
                        "notify": True,
                    })
                self.assertIsNone(queue.claim("local"))

    def test_server_waits_for_a_passing_web_result_in_the_same_run(self):
        for observed, verdict in ((True, "SPLNĚNO"), (False, "NESPLNĚNO"), (None, "NEOVĚŘENO")):
            with self.subTest(verdict=verdict), TemporaryDirectory() as root, Coordinator() as queue:
                digest = put_blob(root, json.dumps(trace()).encode())
                promotion = {**CONFIG, "abandoned_consumes": False, "evidence_sha256": digest}
                run = enqueue_profile(queue, SCOPE, {
                    "scenarios": {SCENARIO: {"promotion": promotion}, WEB_SCENARIO: web_settings(root, observed)},
                    "finalize_report": True,
                })
                with patch("core.web_audit.promotions.observations", return_value={}) as server:
                    first = queue.claim("local")
                    self.assertEqual(first["id"], run["jobs"][WEB_SCENARIO])
                    self.assertTrue(handle_job(queue, first, artifact_root=root, collect=None))
                    self.assertEqual(queue.get_job(first["id"])["verdict"], verdict)
                    server.assert_not_called()
                    while job := queue.claim("local"):
                        self.assertTrue(handle_job(queue, job, artifact_root=root, collect=None))
                    row = catalogue_results(queue, run["jobs"])[SCENARIO]
                    if observed is True:
                        server.assert_called_once()
                    else:
                        server.assert_not_called()
                        self.assertEqual(row["state"], "blocked")
                        self.assertEqual(row["blocked_by"], {"job_id": first["id"], "verdict": verdict})
                        report = json.loads(queue.get_job(run["report_job_id"])["artifact"])
                        saved = json.loads((Path(root) / report["path"]).read_text())
                        self.assertEqual(saved["tests"][SCENARIO]["blocked_by"], row["blocked_by"])

    def test_web_can_run_alone_then_server_evidence_can_be_enqueued_afterward(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            preview = enqueue_profile(queue, SCOPE, {"scenarios": {WEB_SCENARIO: web_settings(root)}})
            job = queue.claim("local")
            self.assertEqual(job["id"], preview["jobs"][WEB_SCENARIO])
            self.assertTrue(handle_job(queue, job, artifact_root=root, collect=None))
            self.assertEqual(queue.get_job(job["id"])["verdict"], "SPLNĚNO")
            digest = put_blob(root, json.dumps(trace()).encode())
            settings = {**CONFIG, "abandoned_consumes": False, "evidence_sha256": digest}
            jobs = enqueue_catalogue(queue, SCOPE["run_id"], {SCENARIO: {"promotion": settings}}, scope=SCOPE)
            self.assertTrue(handle_job(queue, queue.claim("local"), artifact_root=root, collect=None))
            self.assertEqual(catalogue_results(queue, jobs)[SCENARIO]["verdict"], "SPLNĚNO")

    def test_server_profile_rejects_missing_web_scenario_before_jobs_are_created(self):
        with Coordinator() as queue:
            with self.assertRaisesRegex(ValueError, "requires SHOP-PROMO-01 in the same run"):
                enqueue_profile(queue, SCOPE, {
                    "scenarios": {SCENARIO: {"promotion": {**CONFIG, "abandoned_consumes": False}}}, "notify": True,
                })
            self.assertIsNone(queue.claim("local"))

    def test_an_old_queued_server_job_without_web_result_does_not_evaluate(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            identity = f"{SCOPE['run_id']}-{SCENARIO}"
            queue.enqueue(id=identity, task=identity, role="overovatel", resource="verify_cpu", phase="verify_cpu",
                          domain="web_tester", payload={
                              "kind": "web_scenario", "scenario_id": SCENARIO,
                              "journey_evidence": {"context": SCOPE, "settings": {**CONFIG, "abandoned_consumes": False}},
                          })
            with patch("core.web_audit.promotions.observations") as server:
                self.assertTrue(handle_job(queue, queue.claim("local"), artifact_root=root, collect=None))
                server.assert_not_called()
            result = catalogue_results(queue, {SCENARIO: identity})[SCENARIO]
            self.assertEqual(result["verdict"], "NEOVĚŘENO")
            self.assertEqual(result["result"]["reason"], "promotion_web_pass_required")
