import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from core.coordinator import Coordinator
from core.job_errors import RecoverableJobError, notify_job_error


class JobErrorTests(TestCase):
    def enqueue(self, queue, key, *, role="tester_webu", attempts=2, depends_on=()):
        queue.enqueue(id=key, task=key, role=role, resource="cpu", phase="specialist",
                      max_attempts=attempts, depends_on=depends_on, payload={})

    def test_retry_exhaustion_is_per_job_and_durable_notification_is_unique(self):
        with TemporaryDirectory() as root:
            database = str(Path(root) / "hot.db")
            with Coordinator(database) as queue:
                self.enqueue(queue, "source")
                self.enqueue(queue, "dependent", depends_on=[("source", True)])
                self.enqueue(queue, "independent", role="overovatel")
                self.enqueue(queue, "terminal-reader", depends_on=[("source", False)])
                source = queue.claim("fixture")
                error = RecoverableJobError("fixture_timeout", retryable=True)
                self.assertTrue(queue.record_job_error("source", source["token"], error, retry_safe=True))
                self.assertEqual(queue.get_job("source")["state"], "pending")
                independent = queue.claim("fixture")
                self.assertEqual(independent["id"], "independent")
                self.assertTrue(queue.finish("independent", independent["token"], {}, verdict="SPLNĚNO"))
                self.assertIsNone(queue.claim("fixture"))
                queue.db.execute("UPDATE job SET ready_at=0 WHERE id='source'")
                retry = queue.claim("fixture")
                self.assertEqual(retry["attempt"], 2)
                self.assertTrue(queue.record_job_error("source", retry["token"], error, retry_safe=True))
                self.assertFalse(queue.record_job_error("source", retry["token"], error, retry_safe=True))
            with Coordinator(database) as queue:
                self.assertIsNone(queue.get_job("source")["verdict"])
                self.assertEqual(queue.get_job("dependent")["state"], "blocked")
                reader = queue.claim("fixture")
                self.assertEqual(reader["id"], "terminal-reader")
                self.assertTrue(queue.finish("terminal-reader", reader["token"], {}, verdict="SPLNĚNO"))
                notification = queue.claim("fixture")
                request = json.loads(notification["payload"])
                failure = request["failure"]
                self.assertEqual(failure["attempt"], 2)
                self.assertTrue(failure["retry_exhausted"])
                self.assertEqual(failure["role"], "tester_webu")
                with patch("notifier.send_run_notification", return_value={"sent": True, "reason": "ok"}) as sender:
                    self.assertTrue(notify_job_error(queue, notification, failure))
                sender.assert_called_once_with("source", "ERROR", failure)
                self.assertEqual(queue.get_job(notification["id"])["verdict"], "SPLNĚNO")
                self.assertIsNone(queue.claim("fixture"))

    def test_critical_error_and_delivery_states(self):
        for reason in ("disabled", "all_channels_failed", "interrupted"):
            with self.subTest(reason=reason), Coordinator() as queue:
                self.enqueue(queue, "source", role="overovatel", attempts=3)
                source = queue.claim("fixture")
                error = RecoverableJobError("fixture_critical", retryable=True, severity="critical")
                self.assertTrue(queue.record_job_error("source", source["token"], error, retry_safe=True))
                self.assertEqual(queue.get_job("source")["state"], "blocked")
                notification = queue.claim("fixture")
                failure = json.loads(notification["payload"])["failure"]
                self.assertEqual(failure["attempt"], 1)
                self.assertEqual(failure["role"], "overovatel")
                self.assertFalse(failure["retry_exhausted"])
                if reason == "interrupted":
                    queue.db.execute("UPDATE job SET lease_until=0 WHERE id=?", (notification["id"],))
                    self.assertTrue(queue.recover(notification["id"], notification["token"],
                                                  stopped=True, safe_to_retry=True))
                    expected = "unknown"
                else:
                    with patch("notifier.send_run_notification", return_value={"sent": False, "reason": reason}):
                        self.assertTrue(notify_job_error(queue, notification, failure))
                    expected = "disabled" if reason == "disabled" else "failed"
                stored = queue.get_job(notification["id"])
                self.assertEqual(json.loads(stored["artifact"])["delivery_status"], expected)
                self.assertIsNone(queue.claim("fixture"))
