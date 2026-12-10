from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from core.coordinator import Coordinator
from core.web_audit.capture import put_blob
from core.web_audit.profile import enqueue_profile
from core.web_audit.stock_reservation import SCENARIO, WEB_SCENARIO
from core.web_audit.workflow import catalogue_results, handle_job


SCOPE = {"run_id": "stock-fixture", "site_id": "fixture-shop", "environment": "test"}
ITEM = {"sku": "lamp-1", "variant": "black", "warehouse_id": "warehouse-test"}
CONFIG = {**ITEM, "quantity": 2, "correlation_id": "stock-correlation"}


def trace():
    record = {
        "context": {**SCOPE, "scenario_id": SCENARIO, "correlation_id": CONFIG["correlation_id"]},
        "isolation": {"sandbox_inventory": True, "warehouse_id": ITEM["warehouse_id"],
                      "external_reservations": 0, "orders_created": 0},
    }
    for case, reason, released_at in (
        ("removed", "cart_removed", "2026-12-10T12:06:00Z"),
        ("expired", "expired", "2026-12-10T12:20:00Z"),
    ):
        identity = {"cart_id": f"cart-{case}", "reservation_id": f"reservation-{case}"}
        record[case] = {
            "cart_id": identity["cart_id"],
            "available_before": 8,
            "reserved": {**ITEM, **identity, "quantity": 2, "available": 6, "state": "active",
                         "created_at": "2026-12-10T12:00:00Z", "expires_at": "2026-12-10T12:20:00Z"},
            "after": {**ITEM, **identity, "state": "released", "reason": reason, "released_at": released_at,
                      "checked_at": "2026-12-10T12:22:00Z", "available": 8, "reserved_quantity": 0},
        }
    record["removed"]["removed_at"] = "2026-12-10T12:05:00Z"
    return record


def web_settings(root, verdict):
    keys = ("C1", "C2", "C3")
    result = {"C2": True, "C3": True}
    if verdict is not None:
        result["C1"] = verdict
    raw = json.dumps(result).encode()
    file = Path(root) / "cart-evidence.json"
    file.write_bytes(raw)
    digest = sha256(raw).hexdigest()
    return {
        "applicable": {key: {"operator": "eq", "expected": True} for key in keys},
        "evidence_bindings": {
            key: {"scalar": True, "cases": {"primary": {"file": file.name, "sha256": digest, "path": [key]}}}
            for key in keys
        },
    }


class StockReservationTests(TestCase):
    def enqueue(self, queue, root, record, *, web_result=True):
        settings = dict(CONFIG)
        if record is not None:
            settings["evidence_sha256"] = put_blob(root, json.dumps(record).encode())
        return enqueue_profile(queue, SCOPE, {
            "scenarios": {SCENARIO: {"stock_reservation": settings},
                          WEB_SCENARIO: web_settings(root, web_result)},
            "finalize_report": True,
        })

    def run_scenario(self, record):
        with TemporaryDirectory() as root, Coordinator() as queue:
            plan = self.enqueue(queue, root, record)
            self.assertIsNone(plan["capture_id"])

            def unexpected(*_args):
                self.fail("Stock reservation verification must only read pinned project evidence")

            while job := queue.claim("local"):
                override = unexpected if job["id"] == plan["jobs"][SCENARIO] else None
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=unexpected, observe=override,
                                           interact=unexpected, review=unexpected))
            outcome = catalogue_results(queue, plan["jobs"])[SCENARIO]["result"]
            report = json.loads(queue.get_job(plan["report_job_id"])["artifact"])
            saved = json.loads((Path(root) / report["path"]).read_text())
            self.assertEqual(saved["tests"][SCENARIO]["result"], outcome)
            return outcome

    def test_correct_quantity_and_both_release_paths(self):
        result = self.run_scenario(trace())
        self.assertEqual(result["verdict"], "SPLNĚNO")
        self.assertEqual([row["verdict"] for row in result["criteria"]], ["SPLNĚNO"] * 4)
        self.assertTrue(all(row["evidence"][0].startswith("artifact://sha256/") for row in result["criteria"]))

    def test_wrong_quantity_availability_or_inventory_rejects_reservation(self):
        for key, value in (("quantity", 3), ("available", 8), ("warehouse_id", "other-warehouse"), ("variant", "white")):
            with self.subTest(key=key):
                record = trace()
                record["removed"]["reserved"][key] = value
                self.assertEqual(self.run_scenario(record)["criteria"][0]["verdict"], "NESPLNĚNO")

    def test_removal_must_restore_the_original_stock_and_reservation(self):
        for key, value in (("available", 7), ("reservation_id", "other-reservation"), ("reason", "expired"),
                           ("reserved_quantity", 1), ("released_at", "2026-12-10T12:04:59Z")):
            with self.subTest(key=key):
                record = trace()
                record["removed"]["after"][key] = value
                self.assertEqual(self.run_scenario(record)["criteria"][1]["verdict"], "NESPLNĚNO")

    def test_expiry_timing_distinguishes_early_checks_from_bad_releases(self):
        record = trace()
        after = record["expired"]["after"]
        after.update(state="active", checked_at="2026-12-10T12:19:00Z")
        self.assertEqual(self.run_scenario(record)["criteria"][2]["verdict"], "NEOVĚŘENO")
        after["checked_at"] = "2026-12-10T12:21:00Z"
        self.assertEqual(self.run_scenario(record)["criteria"][2]["verdict"], "NESPLNĚNO")
        after.update(state="released", released_at="2026-12-10T12:19:00Z")
        self.assertEqual(self.run_scenario(record)["criteria"][2]["verdict"], "NESPLNĚNO")

    def test_independent_carts_and_sandbox_inventory_are_required(self):
        record = trace()
        record["expired"]["cart_id"] = record["removed"]["cart_id"]
        self.assertEqual(self.run_scenario(record)["criteria"][3]["verdict"], "NESPLNĚNO")
        record = trace()
        record["isolation"]["orders_created"] = 1
        self.assertEqual(self.run_scenario(record)["criteria"][3]["verdict"], "NESPLNĚNO")

    def test_missing_and_foreign_evidence_are_unverified(self):
        record = trace()
        record["context"]["run_id"] = "another-run"
        self.assertEqual(self.run_scenario(record)["verdict"], "NEOVĚŘENO")
        self.assertEqual(self.run_scenario(None)["verdict"], "NEOVĚŘENO")

    def test_server_waits_for_a_passing_web_cart_result(self):
        for observed, verdict in ((True, "SPLNĚNO"), (False, "NESPLNĚNO"), (None, "NEOVĚŘENO")):
            with self.subTest(verdict=verdict), TemporaryDirectory() as root, Coordinator() as queue:
                run = self.enqueue(queue, root, trace(), web_result=observed)
                with patch("core.web_audit.stock_reservation.observations", return_value={}) as server:
                    first = queue.claim("local")
                    self.assertEqual(first["id"], run["jobs"][WEB_SCENARIO])
                    self.assertTrue(handle_job(queue, first, artifact_root=root, collect=None))
                    self.assertEqual(queue.get_job(first["id"])["verdict"], verdict)
                    server.assert_not_called()
                    while job := queue.claim("local"):
                        self.assertTrue(handle_job(queue, job, artifact_root=root, collect=None))
                    outcome = catalogue_results(queue, run["jobs"])[SCENARIO]
                    if observed is True:
                        server.assert_called_once()
                    else:
                        server.assert_not_called()
                        self.assertEqual(outcome["blocked_by"], {"job_id": first["id"], "verdict": verdict})

    def test_production_and_missing_web_prerequisite_are_rejected(self):
        for environment, reason in (
            ("production", "requires environment test"), ("test", "requires UX-WIKI-03 in the same run"),
        ):
            with self.subTest(environment=environment), Coordinator() as queue:
                with self.assertRaisesRegex(ValueError, reason):
                    enqueue_profile(queue, {**SCOPE, "environment": environment}, {
                        "scenarios": {SCENARIO: {"stock_reservation": CONFIG}}, "notify": True,
                    })
                self.assertIsNone(queue.claim("local"))
