import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from core.communication import CommunicationEvent, deliver, drain_pending, main
from core.coordinator import Coordinator
from core.job_errors import RecoverableJobError
from core.web_audit.reporting import enqueue_notification, enqueue_report, notify_run, write_report


class CommunicationTests(TestCase):
    def events(self, queue):
        rows = queue.db.execute("SELECT * FROM communication_event ORDER BY rowid")
        return [(json.loads(row["event"]), row["delivery_state"]) for row in rows]

    def enqueue(self, queue, identity, *, role="tester_webu"):
        queue.enqueue(id=identity, task="suite", role=role, resource="cpu", phase="specialist", payload={})

    def test_multi_role_error_and_input_notifications(self):
        config = {"NOTIFY_ENABLED": "1", "NOTIFY_PROJECT": "pilot", "NOTIFY_TELEGRAM_BOT_TOKEN": "fixture:token",
                  "NOTIFY_TELEGRAM_CHAT_ID": "-100"}
        with Coordinator() as queue, patch.dict("os.environ", config, clear=True):
            self.enqueue(queue, "scan")
            self.enqueue(queue, "review", role="overovatel")
            scan = queue.claim("test")
            self.assertTrue(queue.record_job_error(scan["id"], scan["token"], RecoverableJobError("fixture_failed")))
            review = queue.claim("test")
            self.assertTrue(queue.finish(review["id"], review["token"], {
                "retry_class": "waiting_input", "criteria": [{"criterion": "scope", "status": "unverified"}],
            }, verdict="NEOVĚŘENO"))
            with patch("notifier._post_json", return_value=(True, "http_200")) as post:
                drain_pending(queue)
                self.assertEqual(post.call_count, 2)
                message = post.call_args.args[1]["text"]
                self.assertIn("Ověření úlohy review", message)
                self.assertIn("Doplňte vstup pro ověření kritérií scope", message)
                self.assertIn("projektové relaci", message)
            events = self.events(queue)
            self.assertEqual([(event["type"], event["source"], state) for event, state in events], [
                ("job_failed", "tester_webu", "sent"), ("intervention_required", "overovatel", "sent"),
            ])
            self.assertTrue(all(event["project"] == "pilot" for event, _ in events))
            self.assertNotIn("fixture:token", "\n".join(queue.db.iterdump()))
            self.assertEqual(queue.get_job("scan")["state"], "blocked")

    def test_pause_is_reported_by_independent_command_resume_requires_claim(self):
        with TemporaryDirectory() as root, patch.dict("os.environ", {}, clear=True):
            database = str(Path(root) / "queue.db")
            with Coordinator(database) as queue:
                self.enqueue(queue, "first")
                job = queue.claim("test")
                queue.configure(paused=True)
                self.assertEqual(self.events(queue), [])
                queue.finish(job["id"], job["token"], {}, "SPLNĚNO")
            self.assertEqual(main(["--database", database, "deliver"]), 0)
            with Coordinator(database) as queue:
                self.assertEqual([(event["type"], state) for event, state in self.events(queue)], [
                    ("queue_stopped", "disabled"),
                ])
                queue.configure()
                self.assertIsNone(queue.claim("test"))
                self.assertEqual(len(self.events(queue)), 1)
                self.enqueue(queue, "second")
                self.assertEqual(queue.claim("test")["id"], "second")
                stop, resume = [event for event, _ in self.events(queue)]
                self.assertEqual(stop["reason"], "user_requested_pause")
                self.assertEqual(resume["type"], "queue_resumed")
                self.assertEqual(stop["queue_id"], resume["queue_id"])

    def test_interrupted_managed_coordinator_is_reported_once(self):
        with TemporaryDirectory() as root:
            database = str(Path(root) / "queue.db")
            with Coordinator(database) as queue:
                self.enqueue(queue, "first")
                queue.claim("queue-lifecycle:v1:unsafe:fixture")
            with Coordinator(database) as queue:
                queue.recover_communication_queue()
                queue.recover_communication_queue()
                [(event, state)] = self.events(queue)
                self.assertEqual((event["reason"], state), ("managed_coordinator_interrupted", "pending"))
                self.assertIsNone(queue.claim("test"))

    def test_interrupted_delivery_is_never_replayed_after_restart(self):
        with TemporaryDirectory() as root:
            database = str(Path(root) / "queue.db")
            event = CommunicationEvent("run", "run_started", time.time(), "project", "START", "started", "test")

            def interrupted(_event):
                raise KeyboardInterrupt

            with Coordinator(database) as queue:
                self.assertTrue(queue.publish_communication(event))
                with self.assertRaises(KeyboardInterrupt):
                    deliver(queue, event.id, interrupted)
                queue.db.execute("UPDATE communication_event SET attempt_expires=0")
            with Coordinator(database) as queue:
                self.assertFalse(queue.publish_communication(event))
                with patch("notifier.send_run_notification") as send:
                    drain_pending(queue)
                    send.assert_not_called()
                attempt = queue.db.execute("SELECT state FROM communication_attempt").fetchall()
                self.assertEqual([row["state"] for row in attempt], ["unknown"])

    def test_project_can_replace_telegram_with_another_adapter(self):
        def sender(event):
            self.assertEqual(event.project, "project")
            return {"sent": True, "channels": {"fixture_adapter": {"ok": True}}}

        config = {"NOTIFY_ENABLED": "1", "NOTIFY_SENDER": "example_channel:send"}
        with Coordinator() as queue, patch.dict("os.environ", config, clear=True):
            event = CommunicationEvent("run", "run_started", time.time(), "project", "START", "started", "test")
            queue.publish_communication(event)
            with patch("core.communication.import_module", return_value=SimpleNamespace(send=sender)) as load, patch(
                "notifier._post_json"
            ) as post:
                drain_pending(queue)
                load.assert_called_once_with("example_channel")
                post.assert_not_called()
            attempt = queue.db.execute("SELECT channels FROM communication_attempt").fetchone()
            self.assertEqual(json.loads(attempt["channels"]), {"fixture_adapter": "sent"})

    def test_delivery_failure_keeps_work_status_and_drops_provider_diagnostics(self):
        config = {"NOTIFY_ENABLED": "1", "NOTIFY_TELEGRAM_BOT_TOKEN": "fixture:token", "NOTIFY_TELEGRAM_CHAT_ID": "9"}
        with Coordinator() as queue, patch.dict("os.environ", config, clear=True):
            event = CommunicationEvent("done", "run_finished", time.time(), "project", "DONE", "complete", "test")
            queue.publish_communication(event)
            with patch("notifier._post_json", return_value=(False, "error:fixture:token")):
                drain_pending(queue)
            self.assertEqual([(item["state"], delivery) for item, delivery in self.events(queue)], [("DONE", "failed")])
            self.assertNotIn("fixture:token", "\n".join(queue.db.iterdump()))

    def test_legacy_web_notification_records_end_only_after_report_job(self):
        for report_ok in (True, False):
            with self.subTest(report_ok=report_ok), TemporaryDirectory() as root, Coordinator() as queue:
                report_id = enqueue_report(queue, "fixture", {})
                end_id = enqueue_notification(queue, "fixture", "end", report_id=report_id)
                report = queue.claim("test")
                self.assertEqual(report["id"], report_id)
                self.assertEqual(self.events(queue), [])
                if not report_ok:
                    (Path(root) / "reports").touch()
                write_report(queue, report, json.loads(report["payload"]), root, lambda *_: {})
                end = queue.claim("test")
                self.assertEqual(end["id"], end_id)
                with patch.dict("os.environ", {}, clear=True):
                    notify_run(queue, end, json.loads(end["payload"]))
                [(event, _)] = self.events(queue)
                self.assertEqual(event["type"], "run_finished" if report_ok else "run_failed")
                self.assertEqual(len(event["links"]), int(report_ok))
                if report_ok:
                    self.assertTrue((Path(root) / event["links"][0]).is_file())

    def test_success_for_a_required_report_is_rejected_if_missing(self):
        with Coordinator() as queue:
            event = CommunicationEvent("done", "run_finished", time.time(), "project", "DONE", "complete", "test")
            with self.assertRaisesRegex(ValueError, "saved report"):
                queue.publish_communication(event, report_job_id="missing")
            self.assertEqual(self.events(queue), [])
