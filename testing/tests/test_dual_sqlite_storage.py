from datetime import datetime, timezone
import gc
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import patch

from core.coordinator import Coordinator
from core.storage import ARCHIVE_SCHEMA, StorageConfig, uuid7


def _close_queue(queue: Coordinator) -> None:
    for attr in ("close",):
        fn = getattr(queue, attr, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
    storage = getattr(queue, "storage", None)
    for obj in (
        storage,
        getattr(storage, "_conn", None),
        getattr(storage, "conn", None),
        getattr(queue, "db", None),
        getattr(queue, "conn", None),
    ):
        if obj is None:
            continue
        close_fn = getattr(obj, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass
    gc.collect()


class DualSqliteStorageTests(TestCase):
    def test_uuid7_is_monotonic_and_unique(self):
        ids = [uuid7() for _ in range(200)]
        self.assertEqual(len(set(ids)), 200)
        self.assertTrue(all(len(item) == 36 and item[14] == "7" for item in ids))

    def test_archive_initialization_failure_closes_hot_connection(self):
        with TemporaryDirectory() as tmp:
            with patch("core.coordinator.DualSqliteStorage",
                       side_effect=sqlite3.OperationalError("archive unavailable")) as storage:
                with self.assertRaisesRegex(sqlite3.OperationalError, "archive unavailable"):
                    Coordinator(str(Path(tmp) / "hot.db"))
            hot_connection = storage.call_args.args[0]
            with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed database"):
                hot_connection.execute("SELECT 1")

    def test_scheduled_archive_window_and_emergency_threshold(self):
        cfg = StorageConfig.from_dict(
            {
                "archive_enabled": True,
                "retention_days": 7,
                "batch_size": 2,
                "emergency_hot_rows": 5,
                "schedule": {
                    "enabled": True,
                    "weekday": "saturday",
                    "hour": 2,
                    "minute": 0,
                },
            }
        )
        with TemporaryDirectory() as tmp:
            hot = Path(tmp) / "hot.db"
            arch = Path(tmp) / "archive.db"
            queue = Coordinator(str(hot), archive_path=str(arch), storage_config=cfg)
            try:
                wed = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)
                self.assertFalse(queue.storage.should_run_scheduled_archive(cfg, wed))
                sat = datetime(2026, 11, 28, 2, 15, tzinfo=timezone.utc)
                self.assertTrue(queue.storage.should_run_scheduled_archive(cfg, sat))
            finally:
                _close_queue(queue)

    def test_archive_is_disabled_by_default_even_at_emergency_threshold(self):
        with TemporaryDirectory() as tmp:
            cfg = StorageConfig(emergency_hot_rows=1)
            self.assertFalse(StorageConfig.from_dict({"schedule": {"enabled": True}}).archive_enabled)
            with self.assertRaises(ValueError):
                StorageConfig.from_dict({"archive_enabled": "false"})
            with Coordinator(
                str(Path(tmp) / "hot.db"),
                archive_path=str(Path(tmp) / "archive.db"),
                storage_config=cfg,
            ) as queue:
                job = queue.enqueue(task="old", role="analyst", resource="cpu",
                                    phase="specialist", payload={})
                claimed = queue.claim("worker")
                self.assertTrue(queue.finish(job, claimed["token"], {}, verdict="SPLNĚNO"))
                future = time.time() + 30 * 86400
                saturday = datetime(2026, 11, 28, 2, 15, tzinfo=timezone.utc)
                self.assertFalse(queue.storage.should_run_scheduled_archive(cfg, saturday))
                self.assertEqual(queue.archive_expired(now_ts=future)["jobs_moved"], 0)
                self.assertEqual(queue.get_job(job)["state"], "done")

    def test_transactional_archive_move_and_unified_union_history(self):
        with TemporaryDirectory() as tmp:
            hot = Path(tmp) / "hot.db"
            arch = Path(tmp) / "archive.db"
            cfg = StorageConfig(archive_enabled=True)
            queue = Coordinator(str(hot), archive_path=str(arch), storage_config=cfg)
            try:
                old_id = uuid7()
                new_id = uuid7()
                queue.enqueue(
                    id=old_id,
                    task="order-142-step1",
                    role="mail_sales",
                    resource="llm",
                    phase="specialist",
                    payload={"msg": 1},
                    domain="mail",
                    entity_key="Z-2026-0142",
                )
                c1 = queue.claim("w1", roles_filter=["mail_sales"])
                self.assertIsNotNone(c1)
                queue.finish(old_id, c1["token"], {"ok": True}, verdict="SPLNĚNO")
                ten_days_ago = time.time() - 10 * 86400
                queue.db.execute(
                    "UPDATE job SET created_at=?, updated_at=? WHERE id=?",
                    (ten_days_ago, ten_days_ago, old_id),
                )
                queue.db.commit()

                queue.enqueue(
                    id=new_id,
                    task="order-142-step2",
                    role="erp_reporting",
                    resource="verify_cpu",
                    phase="specialist",
                    payload={"msg": 2},
                    domain="erp",
                    entity_key="Z-2026-0142",
                )

                moved = queue.archive_expired(retention_days=7, batch_size=500)
                self.assertEqual(moved["jobs_moved"], 1)
                self.assertIsNone(queue.get_job(old_id))

                timeline = queue.get_entity_history("Z-2026-0142")
                self.assertEqual(len(timeline), 2)
                self.assertEqual({row["source"] for row in timeline}, {"hot", "archive"})
            finally:
                _close_queue(queue)

    def test_archive_retries_after_commit_before_hot_deletion(self):
        with TemporaryDirectory() as tmp:
            archive = Path(tmp) / "archive.db"
            with Coordinator(str(Path(tmp) / "hot.db"), archive_path=archive,
                             storage_config=StorageConfig(archive_enabled=True)) as queue:
                queue.enqueue(id="old", task="old", role="tester", resource="cpu",
                              phase="specialist", payload={}, entity_key="entity")
                job = queue.claim("worker")
                queue.finish("old", job["token"], {"ok": True}, verdict="SPLNĚNO")
                future = time.time() + 8 * 86400
                with patch.object(queue.storage, "_verify_archive", side_effect=RuntimeError("interrupted")):
                    with self.assertRaisesRegex(RuntimeError, "interrupted"):
                        queue.archive_expired(now_ts=future)
                self.assertIsNotNone(queue.get_job("old"))
                self.assertEqual(len(queue.get_entity_history("entity")), 1)
                self.assertEqual(len(queue.list_queue_window(since_ts=0)), 1)
                with closing(sqlite3.connect(archive)) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM job").fetchone()[0], 1)
                self.assertEqual(queue.archive_expired(now_ts=future)["jobs_moved"], 1)
                self.assertEqual(queue.archive_expired(now_ts=future)["jobs_moved"], 0)

    def test_archive_keeps_live_dependency_and_archives_the_closed_group(self):
        with TemporaryDirectory() as tmp:
            archive = Path(tmp) / "archive.db"
            with Coordinator(str(Path(tmp) / "hot.db"), archive_path=archive,
                             storage_config=StorageConfig(archive_enabled=True)) as queue:
                for identity in ("source", "dependent"):
                    queue.enqueue(id=identity, task=identity, role="tester", resource="cpu",
                                  phase="specialist", payload={})
                queue.db.execute("INSERT INTO dependency VALUES ('dependent', 'source', 1)")
                queue.db.commit()
                job = queue.claim("worker")
                queue.finish("source", job["token"], {}, verdict="SPLNĚNO")
                future = time.time() + 8 * 86400
                self.assertEqual(queue.archive_expired(now_ts=future)["jobs_moved"], 0)
                job = queue.claim("worker")
                self.assertEqual(job["id"], "dependent")
                queue.finish("dependent", job["token"], {}, verdict="SPLNĚNO")
                self.assertEqual(queue.archive_expired(now_ts=future, batch_size=1)["jobs_moved"], 2)
                with closing(sqlite3.connect(archive)) as db:
                    self.assertEqual(db.execute("SELECT * FROM dependency").fetchall(),
                                     [("dependent", "source", 1)])

    def test_archive_conflict_retains_hot_source(self):
        with TemporaryDirectory() as tmp:
            archive = Path(tmp) / "archive.db"
            with Coordinator(str(Path(tmp) / "hot.db"), archive_path=archive,
                             storage_config=StorageConfig(archive_enabled=True)) as queue:
                queue.enqueue(id="old", task="old", role="tester", resource="cpu",
                              phase="specialist", payload={})
                job = queue.claim("worker")
                queue.finish("old", job["token"], {}, verdict="SPLNĚNO")
                future = time.time() + 8 * 86400
                with closing(sqlite3.connect(archive)) as db, db:
                    db.execute("""CREATE TRIGGER reject_archive BEFORE INSERT ON job
                                  BEGIN SELECT RAISE(ABORT, 'copy failed'); END""")
                with self.assertRaisesRegex(sqlite3.IntegrityError, "copy failed"):
                    queue.archive_expired(now_ts=future)
                self.assertIsNotNone(queue.get_job("old"))
                with closing(sqlite3.connect(archive)) as db, db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM job").fetchone()[0], 0)
                    db.execute("DROP TRIGGER reject_archive")
                with patch.object(queue.storage, "_verify_archive", side_effect=RuntimeError):
                    with self.assertRaises(RuntimeError):
                        queue.archive_expired(now_ts=future)
                with closing(sqlite3.connect(archive)) as db, db:
                    db.execute("UPDATE job SET payload='different' WHERE id='old'")
                with self.assertRaisesRegex(RuntimeError, "Archive verification failed"):
                    queue.archive_expired(now_ts=future)
                self.assertIsNotNone(queue.get_job("old"))

    def test_legacy_schemas_preserve_jobs_evidence_and_worker_tokens_on_reopen(self):
        fixtures = Path(__file__).with_name("fixtures")
        for filename, lease_column in (
            ("queue_v2_2_schema.sql", "lease_until"),
            ("web_tester_v22_queue_schema.sql", "deadline"),
        ):
            with self.subTest(filename=filename), TemporaryDirectory() as tmp:
                hot = str(Path(tmp) / "hot.db")
                with closing(sqlite3.connect(hot)) as db:
                    db.executescript((fixtures / filename).read_text(encoding="utf-8"))
                    db.execute(
                        f"""INSERT INTO job(id,task,role,resource,phase,payload,state,attempt,
                                           max_attempts,token,{lease_column},worker)
                             VALUES ('running','task','worker','cpu','specialist','{{}}',
                                     'running',1,3,'legacy-token',1,'old-worker')"""
                    )
                    db.execute(
                        """INSERT INTO job(id,task,role,resource,phase,payload,max_attempts)
                           VALUES ('waiting','other','worker','cpu','specialist','{}',3)"""
                    )
                    db.execute("INSERT INTO dependency VALUES ('waiting','running',1)")
                    db.execute(
                        """INSERT INTO history(job_id,attempt,event,at,details)
                           VALUES ('running',1,'claimed',1,'old-worker')"""
                    )
                    db.execute(
                        """INSERT INTO evidence(task_id,ref,step_id,attempt,evidence_id,type,uri)
                           VALUES ('task','r1','running',1,'e1','log','log.json')"""
                    )
                    db.commit()

                with Coordinator(hot) as queue:
                    job = queue.get_job("running")
                    self.assertEqual((job["domain"], job["state"], job["token"], job["lease_until"]),
                                     ("general", "running", "legacy-token", 1))
                    self.assertEqual(queue.evidence("task")[0]["evidence_id"], "e1")
                    self.assertEqual(queue.history("running")[0]["event"], "claimed")
                    self.assertIsNone(queue.claim("new-worker"))
                    self.assertFalse(queue.finish("running", "legacy-token", {}))
                    self.assertFalse(queue.recover("running", "legacy-token", stopped=False, safe_to_retry=True))
                    self.assertTrue(queue.recover("running", "legacy-token", stopped=True, safe_to_retry=True))
                    self.assertIsNone(queue.db.execute("PRAGMA foreign_key_check").fetchone())

                with Coordinator(hot) as reopened:
                    self.assertEqual(reopened.get_job("running")["state"], "pending")
                    self.assertEqual(reopened.evidence("task")[0]["evidence_id"], "e1")
                    self.assertEqual(
                        sum(row["event"] == "claimed" for row in reopened.history("running")), 1
                    )
                    self.assertEqual(reopened.db.execute("SELECT COUNT(*) FROM dependency").fetchone()[0], 1)

    def test_failed_migration_rolls_back_legacy_schema(self):
        fixture = Path(__file__).with_name("fixtures") / "queue_v2_2_schema.sql"
        with TemporaryDirectory() as tmp:
            hot = str(Path(tmp) / "hot.db")
            with closing(sqlite3.connect(hot)) as db:
                db.executescript(fixture.read_text(encoding="utf-8"))
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute(
                    """INSERT INTO evidence(task_id,ref,step_id,attempt,evidence_id,type)
                       VALUES ('task','r1','missing',1,'e1','log')"""
                )
                db.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                Coordinator(hot)
            with closing(sqlite3.connect(hot)) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(job)")}
                self.assertNotIn("domain", columns)
                self.assertEqual(db.execute("SELECT evidence_id FROM evidence").fetchone(), ("e1",))
                history_columns = {row[1] for row in db.execute("PRAGMA table_info(history)")}
                self.assertIn("seq", history_columns)

    def test_evidence_survives_reference_reuse_on_retry_and_archive(self):
        with TemporaryDirectory() as tmp:
            hot, archive = (str(Path(tmp) / name) for name in ("hot.db", "archive.db"))
            old_archive = ARCHIVE_SCHEMA.replace(
                "PRIMARY KEY (task_id, step_id, attempt, ref)", "PRIMARY KEY (task_id, ref)",
            )
            with closing(sqlite3.connect(archive)) as db:
                db.executescript(old_archive)
                db.execute(
                    """INSERT INTO evidence(task_id,ref,step_id,attempt,evidence_id,type)
                       VALUES ('old','previous#0','previous',1,'already-archived','log')"""
                )
                db.commit()

            with Coordinator(hot, archive_path=archive,
                             storage_config=StorageConfig(archive_enabled=True)) as queue:
                queue.enqueue(id="step", task="task", role="analyst", resource="cpu",
                              phase="specialist", payload={}, max_attempts=3)
                for attempt in (1, 2):
                    claimed = queue.claim("worker")
                    self.assertEqual(claimed["attempt"], attempt)
                    queue.register_evidence(
                        "task", "step", attempt,
                        [{"ref": "step#0", "attempt": attempt, "id": f"e{attempt}", "type": "log"}],
                    )
                    verdict = "NESPLNĚNO" if attempt == 1 else "SPLNĚNO"
                    self.assertTrue(queue.finish("step", claimed["token"], {}, verdict=verdict))
                    queue.db.execute("UPDATE job SET ready_at=0 WHERE id='step'")
                self.assertEqual(
                    [(item["attempt"], item["evidence_id"]) for item in queue.evidence("task")],
                    [(1, "e1"), (2, "e2")],
                )
                moved = queue.archive_expired(now_ts=time.time() + 30 * 86400)
                self.assertEqual(moved["evidence_moved"], 2)
            with closing(sqlite3.connect(archive)) as db:
                rows = db.execute(
                    "SELECT evidence_id FROM evidence ORDER BY task_id, attempt"
                ).fetchall()
                self.assertEqual(rows, [("already-archived",), ("e1",), ("e2",)])

    def test_domain_isolation_and_year_queue_window(self):
        with TemporaryDirectory() as tmp:
            hot = Path(tmp) / "hot.db"
            arch = Path(tmp) / "archive.db"
            queue = Coordinator(str(hot), archive_path=str(arch))
            try:
                web_id = queue.enqueue(
                    task="seo-weekly",
                    role="tester_webu",
                    resource="browser",
                    phase="specialist",
                    payload={"url": "https://example.com"},
                    domain="web_tester",
                    entity_key="https://example.com",
                )
                mail_id = queue.enqueue(
                    task="mail-incoming",
                    role="mail_sales",
                    resource="llm",
                    phase="specialist",
                    payload={"subject": "Popt├ívka"},
                    domain="mail",
                    entity_key="thread-99",
                )
                claimed_mail = queue.claim("mail-worker", roles_filter=["mail_sales"])
                self.assertIsNotNone(claimed_mail)
                self.assertEqual(claimed_mail["id"], mail_id)
                self.assertIsNone(queue.claim("mail-worker-2", roles_filter=["mail_sales"]))

                queue.finish(mail_id, claimed_mail["token"], {"ok": True}, verdict="SPLNĚNO")
                claimed_web = queue.claim("web-worker", roles_filter=["tester_webu"])
                self.assertIsNotNone(claimed_web)
                self.assertEqual(claimed_web["id"], web_id)

                year_ago = time.time() - 365 * 86400
                all_year = queue.list_queue_window(since_ts=year_ago)
                self.assertEqual(len(all_year), 2)
            finally:
                _close_queue(queue)
