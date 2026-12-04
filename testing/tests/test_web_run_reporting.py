from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from core.coordinator import Coordinator
from core.job_errors import RecoverableJobError
from core.web_audit.profile import enqueue_profile
from core.web_audit.reporting import enqueue_notification, notify_run, synthesize_saved_report
from core.web_audit.workflow import catalogue_results, handle_job


class WebRunReportingTests(TestCase):
    def _plan(self, queue):
        settings = {"applicable": {"C1": {"operator": "eq", "expected": True}}}
        return enqueue_profile(queue, {"run_id": "test-run"}, {"finalize_report": True, "scenarios": {
            "SEO-TECH-06": {**settings, "observations": {
                "C1": {"complete": True, "actual": False, "evidence": ["fixture"]},
            }},
            "WEB-MEASURE-01": {"applicable": {key: settings["applicable"]["C1"] for key in ("C1", "C2")}},
        }})

    def test_scenario_is_available_before_report_and_failed_scenarios_are_included(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            plan = self._plan(queue)
            for identity in plan["jobs"].values():
                job = queue.claim("fixture")
                self.assertEqual(job["id"], identity)
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=None))
                self.assertEqual(queue.get_job(plan["report_job_id"])["state"], "pending")
                self.assertEqual(catalogue_results(queue, plan["jobs"])["SEO-TECH-06"]["verdict"], "NESPLNĚNO")
            report_job = queue.claim("fixture")
            self.assertEqual(report_job["id"], plan["report_job_id"])
            self.assertTrue(handle_job(queue, report_job, artifact_root=root, collect=None))
            result = json.loads(queue.get_job(report_job["id"])["artifact"])
            data = (Path(root) / result["path"]).read_bytes()
            self.assertEqual(sha256(data).hexdigest(), result["sha256"])
            self.assertEqual({key: test["verdict"] for key, test in json.loads(data)["tests"].items()},
                             {"SEO-TECH-06": "NESPLNĚNO", "WEB-MEASURE-01": "NEOVĚŘENO"})

            def generate(approved, gaps, _feedback):
                self.assertEqual(approved, [])
                self.assertEqual(gaps, ["SEO-TECH-06: NESPLNĚNO", "WEB-MEASURE-01: NEOVĚŘENO"])
                return {"deliverable": {"content": "Report obsahuje dvě ověřovací mezery."},
                        "claims": [], "conflicts": [], "gaps": gaps}

            synthesize_saved_report(queue, report_job["id"], root, generate)
            (Path(root) / result["path"]).write_text("{}")
            with self.assertRaisesRegex(ValueError, "checksum"):
                synthesize_saved_report(queue, report_job["id"], root, generate)

    def test_report_write_error_blocks_success_dependent_notification(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            plan = self._plan(queue)
            queue.enqueue(id="notification", task="notification", phase="finalize", role="koordinator",
                          resource="verify_cpu", payload={}, depends_on=[(plan["report_job_id"], True)])
            (Path(root) / "reports").touch()
            for _ in range(3):
                job = queue.claim("fixture")
                self.assertTrue(handle_job(queue, job, artifact_root=root, collect=None))
            result = queue.get_job(plan["report_job_id"])
            self.assertIsNone(result["verdict"])
            self.assertEqual(json.loads(result["artifact"])["status"], "report_write_failed")
            self.assertIsNone(queue.claim("fixture"))

    def test_delivery_attempt_without_success_is_unverified(self):
        for sent in (False, True):
            with self.subTest(sent=sent), Coordinator() as queue:
                identity = enqueue_notification(queue, "fixture", "start")
                job = queue.claim("fixture")
                payload = json.loads(job["payload"])
                reason = "ok" if sent else "all_channels_failed"

                def send(_run_id, status, _summary, _path):
                    self.assertEqual(status, "START")
                    return {"sent": sent, "reason": reason}

                self.assertTrue(notify_run(queue, job, payload, send))
                result = queue.get_job(identity)
                self.assertEqual(result["verdict"], "SPLNĚNO" if sent else "NEOVĚŘENO")
                self.assertEqual(json.loads(result["artifact"])["sent"], sent)
                self.assertIsNone(queue.claim("fixture"))

    def test_report_distinguishes_technical_errors_and_reads_legacy_artifacts(self):
        with TemporaryDirectory() as root, Coordinator() as queue:
            plan = self._plan(queue)
            current = queue.claim("fixture")
            self.assertTrue(queue.record_job_error(current["id"], current["token"],
                                                   RecoverableJobError("fixture_io"), notify=False))
            legacy = queue.claim("fixture")
            self.assertTrue(queue.finish(legacy["id"], legacy["token"],
                                         {"status": "job_error", "retry_class": "none"},
                                         verdict="NEOVĚŘENO"))
            finalizer = queue.claim("fixture")
            self.assertTrue(handle_job(queue, finalizer, artifact_root=root, collect=None))
            result = json.loads(queue.get_job(plan["report_job_id"])["artifact"])
            outcomes = json.loads((Path(root) / result["path"]).read_text(encoding="utf-8"))["tests"]
            self.assertIsNone(outcomes["SEO-TECH-06"]["verdict"])
            self.assertEqual(outcomes["SEO-TECH-06"]["job_error"]["code"], "fixture_io")
            self.assertEqual(outcomes["SEO-TECH-06"]["execution_status"], "CHYBA ÚLOHY")
            self.assertEqual(outcomes["WEB-MEASURE-01"]["execution_status"], "CHYBA ÚLOHY")
            self.assertEqual(outcomes["WEB-MEASURE-01"]["verdict"], "NEOVĚŘENO")
