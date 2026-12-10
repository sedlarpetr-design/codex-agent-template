from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from core.coordinator import Coordinator
from core.web_audit.analytics import COLLECTOR, DELIVERY, PREVIEW, WEB_DISPATCH
from core.web_audit.capture import put_blob
from core.web_audit.profile import enqueue_profile
from core.web_audit.workflow import catalogue_results, handle_job


SCOPE = {"run_id": "analytics-fixture", "site_id": "fixture-shop", "environment": "test"}
EVENT = {"name": "view_item", "correlation_id": "analytics-correlation",
         "parameters": {"currency": "CZK", "items": [{"sku": "lamp-1", "quantity": 1}]}}
RECEIVER = "analytics-sandbox"


def config(identity):
    value = {"event_name": EVENT["name"], "correlation_id": EVENT["correlation_id"],
             "parameters": deepcopy(EVENT["parameters"])}
    if identity != PREVIEW:
        value["receiver_id"] = RECEIVER
    return value


def trace(identity, scope=SCOPE):
    result = {"context": {**scope, "scenario_id": identity, "correlation_id": EVENT["correlation_id"]},
              "event": deepcopy(EVENT)}
    if identity == PREVIEW:
        result["capture"] = {"blocked_before_network": True, "intercepted_count": 1, "forwarded_count": 0}
    else:
        result["receipt"] = {"receiver_id": RECEIVER, "correlation_id": EVENT["correlation_id"],
                             "isolated_receiver": True, "count": 1, "external_deliveries": 0,
                             "event": deepcopy(EVENT)}
    return result


class AnalyticsTests(TestCase):
    def test_collector_waits_for_matching_successful_dispatch(self):
        for dispatch_count, collector_count, expected in (
            (1, 1, ("SPLNĚNO", "SPLNĚNO")),
            (1, 2, ("SPLNĚNO", "NESPLNĚNO")),
            (2, 1, ("NESPLNĚNO", "NEOVĚŘENO")),
            (None, 1, ("NEOVĚŘENO", "NEOVĚŘENO")),
        ):
            with self.subTest(dispatch_count=dispatch_count, collector_count=collector_count):
                with TemporaryDirectory() as root, Coordinator() as queue:
                    web = {"event": EVENT, "dispatch": {"receiver_id": RECEIVER, "isolated_receiver": True,
                                                       "forwarded_count": dispatch_count, "external_requests": 0}}
                    receipt = trace(DELIVERY)["receipt"]
                    receipt["count"] = collector_count
                    scenarios = {}
                    for identity, record in ((COLLECTOR, {"receipt": receipt}), (WEB_DISPATCH, web)):
                        record["context"] = {**SCOPE, "scenario_id": identity, "correlation_id": EVENT["correlation_id"]}
                        settings = {**config(identity), "evidence_sha256": put_blob(root, json.dumps(record).encode())}
                        scenarios[identity] = {"analytics": settings}
                    plan = enqueue_profile(queue, SCOPE, {"scenarios": scenarios})

                    def unexpected(*_args):
                        self.fail("Split analytics must only read pinned project evidence")

                    handled = []
                    while job := queue.claim("local"):
                        handled.append(job["id"])
                        self.assertTrue(handle_job(queue, job, artifact_root=root, collect=unexpected, observe=unexpected))
                    results = catalogue_results(queue, plan["jobs"])
                    self.assertEqual((results[WEB_DISPATCH]["verdict"], results[COLLECTOR]["verdict"]), expected)
                    if dispatch_count == 1:
                        self.assertEqual(handled, [plan["jobs"][WEB_DISPATCH], plan["jobs"][COLLECTOR]])
                    else:
                        self.assertEqual(handled, [plan["jobs"][WEB_DISPATCH]])
                        self.assertEqual(results[COLLECTOR]["blocked_by"]["job_id"], plan["jobs"][WEB_DISPATCH])

    def test_collector_rejects_missing_dispatch_and_different_event_configuration(self):
        for variation in ("missing", "correlation", "parameter_type"):
            web = config(WEB_DISPATCH)
            collector = config(COLLECTOR)
            scenarios = {COLLECTOR: {"analytics": collector}}
            error = "requires WEB-MEASURE-04"
            if variation != "missing":
                scenarios[WEB_DISPATCH] = {"analytics": web}
                error = "same target and correlation"
                if variation == "correlation":
                    collector["correlation_id"] = "another-event"
                else:
                    collector["parameters"]["items"][0]["quantity"] = True
            with self.subTest(variation=variation), Coordinator() as queue:
                with self.assertRaisesRegex(ValueError, error):
                    enqueue_profile(queue, SCOPE, {"scenarios": scenarios, "notify": True})
                self.assertIsNone(queue.claim("local"))

    def run_scenario(self, identity, record, *, scope=SCOPE):
        with TemporaryDirectory() as root, Coordinator() as queue:
            settings = config(identity)
            if record is not None:
                settings["evidence_sha256"] = put_blob(root, json.dumps(record).encode())
            plan = enqueue_profile(queue, scope, {
                "scenarios": {identity: {"analytics": settings}}, "finalize_report": True,
            })
            self.assertIsNone(plan["capture_id"])

            def unexpected(*_args):
                self.fail("Analytics verification must only read pinned project evidence")

            while job := queue.claim("local"):
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=unexpected, observe=unexpected,
                                           interact=unexpected, review=unexpected))
            outcome = catalogue_results(queue, plan["jobs"])[identity]["result"]
            report = json.loads(queue.get_job(plan["report_job_id"])["artifact"])
            saved = json.loads((Path(root) / report["path"]).read_text())
            self.assertEqual(saved["tests"][identity]["result"], outcome)
            return outcome

    def test_preview_checks_the_full_payload_and_proves_it_was_not_forwarded(self):
        scope = {**SCOPE, "environment": "production"}
        baseline = trace(PREVIEW, scope)
        self.assertEqual(self.run_scenario(PREVIEW, baseline, scope=scope)["verdict"], "SPLNĚNO")
        for changed in (
            {"name": "other_event"}, {"correlation_id": "other-event"},
            {"parameters": {**EVENT["parameters"], "free_text": "unapproved"}},
            {"parameters": {"currency": "CZK", "items": [{"sku": "lamp-1", "quantity": True}]}},
        ):
            with self.subTest(changed=changed):
                record = deepcopy(baseline)
                record["event"].update(changed)
                criteria = self.run_scenario(PREVIEW, record, scope=scope)["criteria"]
                self.assertEqual([row["verdict"] for row in criteria], ["NESPLNĚNO", "SPLNĚNO"])
        baseline["capture"]["forwarded_count"] = 1
        self.assertEqual(self.run_scenario(PREVIEW, baseline, scope=scope)["criteria"][1]["verdict"], "NESPLNĚNO")
        baseline["capture"]["forwarded_count"] = 0
        baseline["receipt"] = trace(DELIVERY)["receipt"]
        self.assertEqual(self.run_scenario(PREVIEW, baseline, scope=scope)["criteria"][1]["verdict"], "NESPLNĚNO")

    def test_delivery_matches_the_receiver_and_actual_event(self):
        record = trace(DELIVERY)
        result = self.run_scenario(DELIVERY, record)
        self.assertEqual(result["verdict"], "SPLNĚNO")
        self.assertTrue(all(row["evidence"][0].startswith("artifact://sha256/") for row in result["criteria"]))
        for key, value in (
            ("receiver_id", "production-receiver"), ("correlation_id", "other-event"), ("count", 2),
            ("isolated_receiver", False), ("external_deliveries", 1),
            ("event", {**EVENT, "parameters": {"currency": "EUR"}}),
        ):
            with self.subTest(key=key):
                record = trace(DELIVERY)
                record["receipt"][key] = value
                criteria = self.run_scenario(DELIVERY, record)["criteria"]
                self.assertEqual([row["verdict"] for row in criteria], ["SPLNĚNO", "NESPLNĚNO"])
        record = trace(DELIVERY)
        record["receipt"]["count"] = 0
        del record["receipt"]["event"]
        self.assertEqual(self.run_scenario(DELIVERY, record)["criteria"][1]["verdict"], "NESPLNĚNO")

    def test_missing_receipt_and_evidence_from_another_run_are_unverified(self):
        record = trace(DELIVERY)
        del record["receipt"]
        result = self.run_scenario(DELIVERY, record)
        self.assertEqual([row["verdict"] for row in result["criteria"]], ["SPLNĚNO", "NEOVĚŘENO"])
        record["context"]["run_id"] = "previous-run"
        self.assertEqual(self.run_scenario(DELIVERY, record)["verdict"], "NEOVĚŘENO")
        self.assertEqual(self.run_scenario(DELIVERY, None)["verdict"], "NEOVĚŘENO")

    def test_delivery_outside_test_is_rejected_before_jobs_are_created(self):
        with Coordinator() as queue:
            with self.assertRaisesRegex(ValueError, "requires environment test"):
                enqueue_profile(queue, {**SCOPE, "environment": "production"}, {
                    "scenarios": {DELIVERY: {"analytics": config(DELIVERY)}}, "notify": True,
                })
            self.assertIsNone(queue.claim("local"))
