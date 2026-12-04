from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import patch

from core.coordinator import Coordinator
from core.queue_lifecycle import coordinator_lock


HANDLER_SOURCE = """
import json
import os
from pathlib import Path
import sqlite3
import time

def handle(queue, job):
    payload = json.loads(job["payload"])
    marker = Path(payload["marker"])
    marker.with_name(job["id"] + ".pid").write_text(str(os.getpid()), encoding="utf-8")
    with marker.open("a", encoding="utf-8") as output:
        output.write(job["id"] + "\\n")
    if payload.get("recoverable_error"):
        from core.job_errors import RecoverableJobError

        raise RecoverableJobError("fixture_unavailable", retryable=True)
    if payload.get("hold") and job["attempt"] == 1:
        while not Path(payload["hold"]).exists():
            time.sleep(0.02)
    if not queue.finish(job["id"], job["token"], {"handled": True}, verdict="SPLNĚNO"):
        raise RuntimeError("job lease was lost")
"""


class QueueLifecycleTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.database = self.directory / "hot.db"
        self.marker = self.directory / "handled.txt"
        self.release = self.directory / "release"
        (self.directory / "queue_test_handler.py").write_text(HANDLER_SOURCE, encoding="utf-8")
        self.env = dict(os.environ, PYTHONPATH=str(self.directory), PYTHONDONTWRITEBYTECODE="1")
        self.command = [
            sys.executable, "-X", "utf8", "-m", "core.queue_lifecycle",
            "--database", str(self.database), "--handler", "queue_test_handler:handle",
        ]

    def job(self, identity, *, hold=False, ready_at=0):
        payload = {"marker": str(self.marker)}
        if hold:
            payload["hold"] = str(self.release)
        return dict(id=identity, task=identity, role="test", resource="cpu",
                    phase="specialist", payload=payload, ready_at=ready_at)

    def wait_until(self, predicate):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.03)
        log = self.database.with_name("hot.db.coordinator.log")
        self.fail(log.read_text(encoding="utf-8", errors="replace") if log.exists() else "timeout")

    def recorded(self):
        return self.marker.read_text(encoding="utf-8").splitlines() if self.marker.exists() else []

    def start_drain(self, *options):
        process = subprocess.Popen(
            [*self.command, *options, "drain"], env=self.env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )

        def cleanup():
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)

        self.addCleanup(cleanup)
        return process

    def enqueue_and_wake(self, job):
        result = subprocess.run(
            [*self.command, "enqueue", json.dumps(job)], env=self.env, capture_output=True,
            text=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), job["id"])

    def test_claim_retries_transient_database_lock_without_repeating_completed_job(self):
        with Coordinator(str(self.database)) as queue, closing(sqlite3.connect(self.database)) as blocker:
            queue.configure(2)
            queue.enqueue(**self.job("done"))
            finished = queue.claim("fixture")
            self.assertTrue(queue.finish(finished["id"], finished["token"], {}, "SPLNĚNO"))
            queue.enqueue(**self.job("remaining"))
            queue.db.execute("PRAGMA busy_timeout=1")
            blocker.execute("BEGIN IMMEDIATE")
            with patch("core.coordinator.time.sleep", side_effect=lambda _: blocker.rollback()) as wait:
                claimed = queue.claim("fixture")
            wait.assert_called_once_with(0.05)
            self.assertEqual(claimed["id"], "remaining")
            self.assertEqual(claimed["attempt"], 1)
            self.assertEqual(queue.get_job("done")["attempt"], 1)

    def test_claim_surfaces_persistent_lock_after_bounded_retries(self):
        with Coordinator(str(self.database)) as queue, closing(sqlite3.connect(self.database)) as blocker:
            queue.enqueue(**self.job("remaining"))
            queue.db.execute("PRAGMA busy_timeout=1")
            blocker.execute("BEGIN IMMEDIATE")
            with patch("core.coordinator.time.sleep") as wait:
                with self.assertRaises(sqlite3.OperationalError) as error:
                    queue.claim("fixture")
            self.assertEqual(error.exception.sqlite_errorcode & 0xFF, sqlite3.SQLITE_BUSY)
            self.assertEqual([call.args[0] for call in wait.call_args_list], [0.05, 0.15, 0.4])
            blocker.rollback()
            self.assertEqual(queue.claim("fixture")["attempt"], 1)

    def test_recoverable_handler_error_leaves_independent_jobs_running(self):
        broken = self.job("broken")
        broken["payload"]["recoverable_error"] = True
        healthy = {**self.job("healthy"), "role": "verifier"}
        with Coordinator(self.database) as queue:
            queue.enqueue(**broken)
            queue.enqueue(**healthy)
        self.assertEqual(self.start_drain().wait(timeout=10), 0)
        with Coordinator(self.database) as queue:
            failed = queue.get_job("broken")
            self.assertEqual(failed["state"], "blocked")
            self.assertIsNone(failed["verdict"])
            artifact = json.loads(failed["artifact"])
            self.assertEqual(artifact["execution_status"], "CHYBA ÚLOHY")
            self.assertEqual(artifact["job_error"]["code"], "fixture_unavailable")
            self.assertEqual(artifact["job_error"]["role"], broken["role"])
            self.assertEqual(queue.get_job("healthy")["verdict"], "SPLNĚNO")

    def test_enqueue_wakes_and_competing_drain_waits_for_single_instance(self):
        self.addCleanup(self.release.touch)
        with Coordinator(str(self.database)) as queue:
            queue.configure(2)
            self.enqueue_and_wake(self.job("first", hold=True))
            self.wait_until(lambda: self.recorded() == ["first"])
            queue.enqueue(**self.job("second"))
            competing = self.start_drain()
            self.wait_until(lambda: queue.get_job("second")["state"] == "done")
            self.assertIsNone(competing.poll())
            self.assertEqual(
                (self.directory / "first.pid").read_text(encoding="utf-8"),
                (self.directory / "second.pid").read_text(encoding="utf-8"),
            )
            self.assertEqual(queue.get_job("first")["state"], "running")
            self.release.touch()
            output = competing.communicate(timeout=10)[0]
            self.assertEqual(competing.returncode, 0, output)
            self.assertEqual(self.recorded(), ["first", "second"])

    def test_cpu_runs_alongside_llm_and_reduced_capacity_waits(self):
        with Coordinator(str(self.database)) as queue:
            queue.configure(2, resources={"llm": 1, "verify_cpu": 1}, reserve_verify_cpu=True)
            queue.enqueue(**(self.job("model", hold=True) | {"resource": "llm"}))
            queue.enqueue(**(self.job("cpu", hold=True) | {"resource": "verify_cpu"}))
            process = self.start_drain()
            self.wait_until(lambda: set(self.recorded()) == {"model", "cpu"})
            queue.configure(1)
            queue.enqueue(**self.job("later"))
            self.assertEqual(queue.get_job("model")["state"], "running")
            self.assertEqual(queue.get_job("cpu")["state"], "running")
            self.assertEqual(queue.get_job("later")["state"], "pending")
            self.release.touch()
            output = process.communicate(timeout=10)[0]
            self.assertEqual(process.returncode, 0, output)
            self.assertEqual(queue.get_job("later")["state"], "done")

    def test_enqueue_during_shutdown_is_processed_after_lock_release(self):
        with Coordinator(str(self.database)) as queue:
            # Simulate an instance that has already done its final empty scan.
            with coordinator_lock(self.database):
                self.assertIsNone(queue.claim("closing"))
                self.enqueue_and_wake(self.job("during-shutdown"))
                self.assertEqual(queue.get_job("during-shutdown")["state"], "pending")
            self.wait_until(lambda: queue.get_job("during-shutdown")["state"] == "done")
            self.assertEqual(self.recorded(), ["during-shutdown"])
            if os.name == "nt":
                log = self.database.with_name("hot.db.coordinator.log")

                def log_released():
                    try:
                        log.rename(log.with_suffix(".closed"))
                    except PermissionError:
                        return False
                    return True

                self.wait_until(log_released)

    def test_scheduled_foreground_run_claims_only_due_jobs(self):
        with Coordinator(str(self.database)) as queue:
            queue.enqueue(**self.job("scheduled", ready_at=time.time() + 3600))
            self.assertEqual(self.start_drain().wait(timeout=10), 0)
            self.assertEqual(queue.get_job("scheduled")["state"], "pending")
            self.assertEqual(self.recorded(), [])
            queue.db.execute("UPDATE job SET ready_at=0 WHERE id='scheduled'")
            self.assertEqual(self.start_drain().wait(timeout=10), 0)
            self.assertEqual(self.recorded(), ["scheduled"])

    def test_restart_blocks_ambiguous_managed_effect_and_leaves_unknown_worker(self):
        with Coordinator(str(self.database)) as queue:
            queue.configure(3)
            queue.enqueue(**self.job("unknown"))
            unknown = queue.claim("other-worker")
            queue.enqueue(**self.job("ambiguous", hold=True))
            process = self.start_drain()
            self.wait_until(lambda: self.recorded() == ["ambiguous"])
            old = queue.get_job("ambiguous")
            process.kill()
            process.communicate(timeout=10)
            queue.db.execute("UPDATE job SET lease_until=0 WHERE state='running'")
            self.assertEqual(self.start_drain().wait(timeout=10), 0)
            self.assertEqual(queue.get_job("ambiguous")["state"], "blocked")
            self.assertFalse(queue.finish("ambiguous", old["token"], {"late": True}))
            self.assertEqual(queue.get_job("unknown")["token"], unknown["token"])
            self.assertEqual(queue.get_job("unknown")["state"], "running")
            self.assertEqual(self.recorded(), ["ambiguous"])

    def test_restart_retries_same_certified_handler_with_new_attempt(self):
        with Coordinator(str(self.database)) as queue:
            queue.enqueue(**self.job("repeatable", hold=True))
            original = self.start_drain("--retry-safe")
            self.wait_until(lambda: self.recorded() == ["repeatable"])
            before = queue.get_job("repeatable")
            original.kill()
            original.communicate(timeout=10)
            queue.db.execute("UPDATE job SET lease_until=0 WHERE state='running'")
            self.assertEqual(self.start_drain("--retry-safe").wait(timeout=10), 0)
            self.assertEqual(queue.get_job("repeatable")["state"], "pending")
            queue.db.execute("UPDATE job SET ready_at=0 WHERE id='repeatable'")
            self.assertEqual(self.start_drain("--retry-safe").wait(timeout=10), 0)
            after = queue.get_job("repeatable")
            self.assertEqual((after["state"], after["attempt"]), ("done", 2))
            self.assertFalse(queue.finish("repeatable", before["token"], {"late": True}))
