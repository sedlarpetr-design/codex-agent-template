"""Deterministic SQLite queue and workflow state machine with Dual-SQLite support."""
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
import json
import re
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterable
from uuid import uuid4

from . import communication
from .envelopes import ResultEnvelope, VERDICTS
from .job_errors import RecoverableJobError, failure_event
from .storage import DualSqliteStorage, StorageConfig, apply_schema, upgrade_evidence_key, uuid7

SCHEMA = """

CREATE TABLE IF NOT EXISTS config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    value TEXT NOT NULL
);

INSERT OR IGNORE INTO config VALUES (1, '{"parallelism":1,"paused":false,"roles":{},"resources":{},"reserve_verify_cpu":false,"retries":{"substantive":2,"technical":2,"needs_evidence":1}}');

CREATE TABLE IF NOT EXISTS job (
    id TEXT PRIMARY KEY,
    domain TEXT NOT NULL DEFAULT 'general',
    entity_key TEXT,
    task TEXT NOT NULL,
    role TEXT NOT NULL,
    resource TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('specialist','verify_cpu','verify_content','finalize')),
    parent_id TEXT REFERENCES job(id),
    children_closed INTEGER NOT NULL DEFAULT 1 CHECK (children_closed IN (0,1)),
    priority INTEGER NOT NULL DEFAULT 50,
    payload TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','running','done','blocked')),
    attempt INTEGER NOT NULL DEFAULT 0,
    same_attempt INTEGER NOT NULL DEFAULT 0 CHECK (same_attempt IN (0,1)),
    max_attempts INTEGER NOT NULL CHECK (max_attempts >= 1),
    token TEXT,
    lease_until REAL,
    worker TEXT,
    ready_at REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    artifact TEXT,
    verdict TEXT,
    feedback TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS active_task_role
    ON job(domain, task, role) WHERE state = 'running';

CREATE INDEX IF NOT EXISTS idx_job_claim
    ON job(state, domain, role, priority, ready_at);

CREATE INDEX IF NOT EXISTS idx_job_entity
    ON job(entity_key, domain, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_job_archive
    ON job(state, updated_at);

CREATE TABLE IF NOT EXISTS dependency (
    job_id TEXT NOT NULL REFERENCES job(id),
    predecessor TEXT NOT NULL REFERENCES job(id),
    needs_pass INTEGER NOT NULL CHECK (needs_pass IN (0,1)),
    PRIMARY KEY (job_id, predecessor),
    CHECK (job_id <> predecessor)
);

CREATE TABLE IF NOT EXISTS history (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES job(id),
    domain TEXT NOT NULL DEFAULT 'general',
    entity_key TEXT,
    attempt INTEGER NOT NULL,
    event TEXT NOT NULL,
    at REAL NOT NULL,
    details TEXT
);

CREATE INDEX IF NOT EXISTS idx_history_job
    ON history(job_id, at ASC);

CREATE TABLE IF NOT EXISTS evidence (
    task_id TEXT NOT NULL,
    ref TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT 'general',
    entity_key TEXT,
    step_id TEXT NOT NULL REFERENCES job(id),
    attempt INTEGER NOT NULL,
    evidence_id TEXT NOT NULL,
    type TEXT NOT NULL,
    uri TEXT,
    excerpt TEXT,
    sha256 TEXT,
    created_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (task_id, step_id, attempt, ref)
);

CREATE TABLE IF NOT EXISTS task_item (
    job_id TEXT NOT NULL REFERENCES job(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    result TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (job_id, item_id)
);

CREATE TABLE IF NOT EXISTS web_form_submission (
    site_id TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    job_id TEXT NOT NULL UNIQUE,
    reserved_at REAL NOT NULL,
    PRIMARY KEY (site_id, correlation_id)
);

CREATE VIEW IF NOT EXISTS v_evidence_overview AS
SELECT
    e.task_id,
    e.domain,
    e.entity_key,
    e.step_id,
    e.attempt,
    e.ref,
    e.type,
    e.evidence_id,
    j.verdict AS step_verdict,
    e.uri,
    substr(e.excerpt, 1, 80) AS excerpt_preview
FROM evidence e
LEFT JOIN job j
  ON j.task = e.task_id
 AND j.id = e.step_id
 AND j.attempt = e.attempt;
"""

PHASES = {"specialist", "verify_cpu", "verify_content", "finalize"}
READINESS = {"not_needed", "skipped_due_to_failure", "waiting_for_evidence", "ready"}
TERMINAL_AUDIT_STATES = {"hotovo", "vraceno", "blokovano", "ceka_na_vstup"}
AUDIT_VERDICTS = {"proslo", "neproslo", "nelze_overit", "neprovedeno"}
DEFAULT_RETRIES = {"substantive": 2, "technical": 2, "needs_evidence": 1}


def audit_neuplny(records: Iterable[dict[str, Any]]) -> bool:
    """Return whether the audit lacks a valid terminal record for its run."""
    rows = list(records)
    if not rows:
        return True
    final = rows[-1]
    return not (
        final.get("udalost") == "uzavreni_ukolu"
        and final.get("stav") in TERMINAL_AUDIT_STATES
        and final.get("overeni") in AUDIT_VERDICTS
        and type(final.get("opravy")) is int
        and 0 <= final["opravy"] <= 2
    )


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


class Coordinator:
    """SQLite-backed dispatcher with Dual-SQLite (Hot + Archive) support."""

    def __init__(
        self,
        path: str = ":memory:",
        *,
        archive_path: str | None = None,
        storage_config: StorageConfig | None = None,
    ) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5)
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self._initialize_schema()
            self.storage_config = storage_config or StorageConfig(
                hot_db=path,
                archive_db=archive_path,
            )
            effective_archive = (
                archive_path if archive_path is not None else self.storage_config.archive_db
            )
            if path == ":memory:" and archive_path is None:
                effective_archive = None
            self.storage = DualSqliteStorage(
                self.db, archive_path=effective_archive,
                archive_enabled=self.storage_config.archive_enabled,
            )
        except BaseException:
            self.db.close()
            raise

    def _initialize_schema(self) -> None:
        with self._transaction():
            job_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(job)")}
            legacy = bool(job_columns) and "domain" not in job_columns
            if legacy:
                self.db.execute("DROP VIEW IF EXISTS v_evidence_overview")
                self.db.execute("DROP INDEX IF EXISTS active_task_role")
                if "deadline" in job_columns and "lease_until" not in job_columns:
                    self.db.execute("ALTER TABLE job RENAME COLUMN deadline TO lease_until")
                if "same_attempt" not in job_columns:
                    self.db.execute(
                        "ALTER TABLE job ADD COLUMN same_attempt INTEGER NOT NULL DEFAULT 0 "
                        "CHECK (same_attempt IN (0,1))"
                    )
                self.db.execute("ALTER TABLE job ADD COLUMN domain TEXT NOT NULL DEFAULT 'general'")
                self.db.execute("ALTER TABLE job ADD COLUMN entity_key TEXT")
                self.db.execute("ALTER TABLE job ADD COLUMN created_at REAL NOT NULL DEFAULT 0")
                self.db.execute("ALTER TABLE job ADD COLUMN updated_at REAL NOT NULL DEFAULT 0")
                self.db.execute("ALTER TABLE evidence ADD COLUMN domain TEXT NOT NULL DEFAULT 'general'")
                self.db.execute("ALTER TABLE evidence ADD COLUMN entity_key TEXT")
                self.db.execute("ALTER TABLE evidence ADD COLUMN created_at REAL NOT NULL DEFAULT 0")
                self.db.execute("ALTER TABLE history RENAME TO history_v22")

            with upgrade_evidence_key(self.db):
                apply_schema(self.db, SCHEMA)
                apply_schema(self.db, communication.SCHEMA)

            if legacy:
                self.db.execute(
                    """INSERT INTO history(id, job_id, attempt, event, at, details)
                       SELECT printf('legacy-%020d', seq), job_id, attempt, event, at, details
                       FROM history_v22"""
                )
                self.db.execute("DROP TABLE history_v22")
                if self.db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise sqlite3.IntegrityError("Legacy queue contains invalid foreign keys")

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> "Coordinator":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    @contextmanager
    def _transaction(self):
        # Retry only acquisition: the transaction body may have effects that must not replay.
        for delay in (0.05, 0.15, 0.4, None):
            try:
                self.db.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as error:
                code = getattr(error, "sqlite_errorcode", 0) & 0xFF
                if delay is None or code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                time.sleep(delay)
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def configure(
        self,
        parallelism: int = 1,
        *,
        paused: bool = False,
        roles: dict[str, int] | None = None,
        resources: dict[str, int] | None = None,
        reserve_verify_cpu: bool = False,
        retries: dict[str, int] | None = None,
    ) -> None:
        roles = roles or {}
        resources = resources or {}
        retry_limits = dict(DEFAULT_RETRIES)
        retry_limits.update(retries or {})
        limits = [parallelism, *roles.values(), *resources.values()]
        if any(type(value) is not int or value < 1 for value in limits):
            raise ValueError("queue limits must be positive integers")
        if type(paused) is not bool or type(reserve_verify_cpu) is not bool:
            raise ValueError("paused and reserve_verify_cpu must be booleans")
        if reserve_verify_cpu and parallelism < 2:
            raise ValueError("verify_cpu reservation requires at least two queue slots")
        if (
            set(retry_limits) - set(DEFAULT_RETRIES)
            or any(type(value) is not int or value < 0 for value in retry_limits.values())
            or retry_limits["substantive"] > 2
        ):
            raise ValueError("retry budgets must be non-negative; substantive is capped at two")
        value = {
            "parallelism": parallelism,
            "paused": paused,
            "roles": roles,
            "resources": resources,
            "reserve_verify_cpu": reserve_verify_cpu,
            "retries": retry_limits,
        }
        with self._transaction():
            previous = json.loads(self.db.execute("SELECT value FROM config WHERE id=1").fetchone()[0])
            self.db.execute("UPDATE config SET value=? WHERE id=1", (_json(value),))
            if paused and not previous.get("paused"):
                self._confirm_paused_queue()

    def publish_communication(self, event: communication.CommunicationEvent, *, report_job_id: str | None = None):
        """Record an event using this project's permanent queue database."""
        with self._transaction():
            if event.type == "run_finished" and report_job_id is not None:
                report = self.get_job(report_job_id)
                if (not report or report["state"] != "done" or report["verdict"] != "SPLNĚNO"
                        or json.loads(report["artifact"] or "{}").get("status") != "report_saved"):
                    raise ValueError("Run completion requires a saved report")
            return communication.enqueue(self.db, event)

    def _communication_queue(self):
        row = self.db.execute("SELECT * FROM communication_queue WHERE singleton=1").fetchone()
        if row is None:
            self.db.execute("INSERT INTO communication_queue(singleton,queue_id) VALUES (1,?)", (uuid4().hex,))
            row = self.db.execute("SELECT * FROM communication_queue WHERE singleton=1").fetchone()
        return row

    def _queue_stopped(self, reason: str) -> None:
        row = self._communication_queue()
        if row["stopped_event"]:
            return
        event_id = f"queue-stopped-{uuid4().hex}"
        communication.enqueue(self.db, communication.CommunicationEvent(
            event_id, "queue_stopped", time.time(), communication.project_name(), "STOPPED", reason,
            "coordinator", queue_id=row["queue_id"],
        ))
        self.db.execute("UPDATE communication_queue SET stopped_event=? WHERE singleton=1", (event_id,))

    def _confirm_paused_queue(self) -> None:
        session = self._communication_queue()["managed_session"]
        running = self.db.execute("SELECT 1 FROM job WHERE state='running' LIMIT 1").fetchone()
        if not session and not running:
            self._queue_stopped("user_requested_pause")

    def recover_communication_queue(self) -> None:
        """Call after taking the exclusive managed coordinator lock."""
        with self._transaction():
            row = self._communication_queue()
            if row["managed_session"]:
                self._queue_stopped("managed_coordinator_interrupted")
                self.db.execute("UPDATE communication_queue SET managed_session=NULL WHERE singleton=1")

    def settle_communication_queue(self, *, managed: bool = False) -> None:
        with self._transaction():
            if managed:
                self.db.execute("UPDATE communication_queue SET managed_session=NULL WHERE singleton=1")
            config = json.loads(self.db.execute("SELECT value FROM config WHERE id=1").fetchone()[0])
            if config.get("paused"):
                self._confirm_paused_queue()

    def _record_communication_claim(self, worker, row):
        payload = json.loads(row["payload"])
        if isinstance(payload, dict) and payload.get("kind") in {"job_error_notification", "web_notification"}:
            return
        state = self._communication_queue()
        if worker.startswith("queue-lifecycle:v1:"):
            self.db.execute("UPDATE communication_queue SET managed_session=? WHERE singleton=1", (worker,))
        if state["stopped_event"]:
            communication.enqueue(self.db, communication.CommunicationEvent(
                f"{state['stopped_event']}-resumed", "queue_resumed", time.time(), communication.project_name(),
                "RESUMED", "coordinator_claimed_work", "coordinator", queue_id=state["queue_id"],
                task_id=row["task"], job_id=row["id"],
            ))
            self.db.execute("UPDATE communication_queue SET stopped_event=NULL WHERE singleton=1")

    def _notify_waiting_input(self, row, artifact, retry_class):
        if retry_class != "waiting_input":
            return
        payload = json.loads(row["payload"])
        criteria = artifact.get("criteria") if isinstance(artifact, dict) else None
        missing = [
            item["criterion"] for item in criteria or []
            if isinstance(item, dict) and item.get("status") == "unverified"
            and isinstance(item.get("criterion"), str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", item["criterion"])
        ] if isinstance(criteria, (list, tuple)) else []
        action = "Doplňte požadovaný vstup v projektové relaci."
        if missing:
            action = "Doplňte vstup pro ověření kritérií " + ", ".join(missing) + "."
        identity = sha256(row["id"].encode()).hexdigest()
        communication.enqueue(self.db, communication.CommunicationEvent(
            f"job-input-{identity}-{row['attempt']}", "intervention_required", time.time(),
            communication.project_name(row["domain"]), "WAITING_INPUT", "missing_user_input", row["role"],
            run_id=payload.get("run_id") if isinstance(payload, dict) else None, task_id=row["task"], job_id=row["id"],
            requested_action=action, waiting_for=f"Ověření úlohy {row['id']}",
        ))

    def _event(
        self, row: sqlite3.Row | dict[str, Any], event: str, details: Any = None
    ) -> None:
        self.db.execute(
            """INSERT INTO history(id,job_id,domain,entity_key,attempt,event,at,details)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                uuid7(),
                row["id"],
                row.get("domain", "general") if isinstance(row, dict) else row["domain"],
                row.get("entity_key") if isinstance(row, dict) else row["entity_key"],
                row["attempt"],
                event,
                time.time(),
                None if details is None else _json(details),
            ),
        )

    def _retry_class(self, verdict: str, feedback: Any = None, artifact: Any = None) -> str:
        for value in (feedback, artifact):
            if isinstance(value, dict) and value.get("retry_class") in {
                "substantive",
                "technical",
                "needs_evidence",
                "waiting_input",
                "none",
            }:
                return value["retry_class"]
        return "substantive" if verdict == "NESPLNĚNO" else "technical"

    def _retry_allowed(self, row: sqlite3.Row, retry_class: str) -> bool:
        if retry_class not in DEFAULT_RETRIES or row["attempt"] >= row["max_attempts"]:
            return False
        cfg = json.loads(self.db.execute("SELECT value FROM config WHERE id=1").fetchone()[0])
        limit = cfg.get("retries", DEFAULT_RETRIES).get(retry_class, 0)
        used = 0
        for item in self.db.execute(
            "SELECT details FROM history WHERE job_id=? AND event='retry_scheduled'",
            (row["id"],),
        ):
            try:
                details = json.loads(item["details"] or "{}")
            except ValueError:
                continue
            used += details.get("retry_class") == retry_class
        return used < limit

    def _insert_job(
        self,
        *,
        id: str | None = None,
        task: str,
        role: str,
        resource: str,
        phase: str,
        payload: dict[str, Any],
        depends_on: Iterable[tuple[str, bool]] = (),
        parent_id: str | None = None,
        children_closed: bool = True,
        priority: int = 50,
        max_attempts: int = 3,
        domain: str = "general",
        entity_key: str | None = None,
        ready_at: float = 0.0,
    ) -> str:
        job_id = id or uuid7()
        if phase not in PHASES:
            raise ValueError(f"unsupported phase: {phase!r}")
        if not all(isinstance(value, str) and value for value in (job_id, task, role, resource, domain)):
            raise ValueError("id, domain, task, role, and resource must be non-empty strings")
        if entity_key is not None and (not isinstance(entity_key, str) or not entity_key.strip()):
            raise ValueError("entity_key must be None or non-empty string")
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        if type(max_attempts) is not int or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer")
        if type(priority) is not int or type(children_closed) is not bool:
            raise ValueError("priority must be an integer and children_closed a boolean")
        if parent_id is not None:
            parent = self.db.execute("SELECT * FROM job WHERE id=?", (parent_id,)).fetchone()
            if parent is None or parent["children_closed"] or parent["state"] != "pending":
                raise ValueError("parent is not accepting child jobs")
        now = time.time()
        self.db.execute(
            """INSERT INTO job(id,domain,entity_key,task,role,resource,phase,parent_id,
                               children_closed,priority,payload,max_attempts,ready_at,
                               created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                job_id,
                domain,
                entity_key,
                task,
                role,
                resource,
                phase,
                parent_id,
                int(children_closed),
                priority,
                _json(payload),
                max_attempts,
                float(ready_at),
                now,
                now,
            ),
        )
        for predecessor, needs_pass in depends_on:
            if type(needs_pass) is not bool:
                raise ValueError("dependency needs_pass must be boolean")
            self.db.execute(
                "INSERT INTO dependency(job_id,predecessor,needs_pass) VALUES (?,?,?)",
                (job_id, predecessor, int(needs_pass)),
            )
        row = self.db.execute("SELECT * FROM job WHERE id=?", (job_id,)).fetchone()
        self._event(row, "queued")
        return job_id

    def enqueue(
        self,
        *,
        id: str | None = None,
        task: str,
        role: str,
        resource: str,
        phase: str,
        payload: dict[str, Any],
        depends_on: Iterable[tuple[str, bool]] = (),
        parent_id: str | None = None,
        children_closed: bool = True,
        priority: int = 50,
        max_attempts: int = 3,
        domain: str = "general",
        entity_key: str | None = None,
        ready_at: float = 0.0,
    ) -> str:
        with self._transaction():
            return self._insert_job(
                id=id,
                task=task,
                role=role,
                resource=resource,
                phase=phase,
                payload=payload,
                depends_on=depends_on,
                parent_id=parent_id,
                children_closed=children_closed,
                priority=priority,
                max_attempts=max_attempts,
                domain=domain,
                entity_key=entity_key,
                ready_at=ready_at,
            )

    def enqueue_url_check_batch(
        self, parent_task_id: str, urls: list[str], batch_size: int = 5
    ) -> list[str]:
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        if not isinstance(urls, list) or any(not isinstance(url, str) or not url for url in urls):
            raise ValueError("urls must be a list of non-empty strings")
        parent = self.db.execute("SELECT * FROM job WHERE id=?", (parent_task_id,)).fetchone()
        if parent is None:
            raise ValueError("parent task does not exist")
        if parent["state"] != "pending" or parent["children_closed"]:
            raise ValueError("parent task must be pending and open to children")
        ids = []
        with self._transaction():
            for offset in range(0, len(urls), batch_size):
                index = offset // batch_size
                child_id = f"{parent_task_id}-batch-{index}"
                self._insert_job(
                    id=child_id,
                    task=parent["task"],
                    role="tester_webu",
                    resource="browser",
                    phase="specialist",
                    payload={"urls": urls[offset : offset + batch_size]},
                    parent_id=parent_task_id,
                    domain=parent["domain"],
                    entity_key=parent["entity_key"],
                )
                ids.append(child_id)
        return ids

    def close_children(self, job_id: str) -> bool:
        with self._transaction():
            row = self.db.execute("SELECT * FROM job WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if row["state"] != "pending":
                return False
            changed = self.db.execute(
                "UPDATE job SET children_closed=1, updated_at=? WHERE id=? AND children_closed=0",
                (time.time(), job_id),
            ).rowcount
            if changed:
                self._event(row, "children_closed")
            return changed == 1

    def claim(
        self,
        worker: str,
        lease: float = 300,
        *,
        domains: Iterable[str] | None = None,
        roles_filter: Iterable[str] | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(worker, str) or not worker:
            raise ValueError("worker must be a non-empty string")
        if isinstance(lease, bool) or not isinstance(lease, (int, float)) or lease <= 0:
            raise ValueError("lease must be positive")
        domain_set = set(domains) if domains is not None else None
        role_set = set(roles_filter) if roles_filter is not None else None

        with self._transaction():
            cfg = json.loads(self.db.execute("SELECT value FROM config WHERE id=1").fetchone()[0])
            active = self.db.execute("SELECT * FROM job WHERE state='running'").fetchall()
            if cfg.get("paused") or len(active) >= cfg["parallelism"]:
                return None
            roles = Counter(row["role"] for row in active)
            used = Counter(row["resource"] for row in active)
            owners = {(row["domain"], row["task"], row["role"]) for row in active}
            active_entities = {row["entity_key"] for row in active if row["entity_key"] is not None}
            now = time.time()
            candidates = self.db.execute(
                """SELECT j.* FROM job j
                   WHERE j.state='pending' AND j.children_closed=1 AND j.ready_at<=?
                     AND NOT EXISTS (
                         SELECT 1 FROM job c WHERE c.parent_id=j.id AND c.state NOT IN ('done','blocked'))
                     AND NOT EXISTS (
                         SELECT 1 FROM dependency d JOIN job p ON p.id=d.predecessor
                         WHERE d.job_id=j.id
                           AND (p.state NOT IN ('done','blocked')
                                OR (d.needs_pass=1 AND p.verdict IS NOT 'SPLNĚNO')))
                   ORDER BY j.priority,
                            CASE WHEN j.ready_at = 0 THEN j.created_at ELSE j.ready_at END,
                            j.created_at, j.rowid""",
                (now,),
            ).fetchall()
            for row in candidates:
                role, resource, domain = row["role"], row["resource"], row["domain"]
                if domain_set is not None and domain not in domain_set:
                    continue
                if role_set is not None and role not in role_set:
                    continue
                if (domain, row["task"], role) in owners or row["entity_key"] in active_entities:
                    continue
                if roles[role] >= cfg.get("roles", {}).get(role, float("inf")):
                    continue
                if used[resource] >= cfg.get("resources", {}).get(resource, float("inf")):
                    continue
                if (
                    cfg.get("reserve_verify_cpu")
                    and resource != "verify_cpu"
                    and not used["verify_cpu"]
                    and len(active) == cfg["parallelism"] - 1
                ):
                    continue
                token = uuid4().hex
                lease_until = now + lease
                attempt = row["attempt"] if row["same_attempt"] else row["attempt"] + 1
                self.db.execute(
                    """UPDATE job SET state='running',worker=?,token=?,lease_until=?,attempt=?,
                                      same_attempt=0,updated_at=? WHERE id=?""",
                    (worker, token, lease_until, attempt, now, row["id"]),
                )
                claimed = dict(row)
                claimed.update(
                    state="running",
                    worker=worker,
                    token=token,
                    lease_until=lease_until,
                    attempt=attempt,
                    same_attempt=0,
                    updated_at=now,
                )
                self._event(claimed, "claimed", worker)
                self._record_communication_claim(worker, row)
                return claimed
            return None

    def _active_item_owner(self, job_id, token, now):
        return self.db.execute(
            "SELECT 1 FROM job WHERE id=? AND token=? AND state='running' AND lease_until>?",
            (job_id, token, now),
        ).fetchone() is not None

    def reserve_web_form_submission(self, job_id, token, site_id, correlation_id):
        """Reserve a contact form attempt under the current lease, across runs."""
        with self._transaction():
            now = time.time()
            if not self._active_item_owner(job_id, token, now):
                return None
            inserted = self.db.execute(
                """INSERT INTO web_form_submission(site_id, correlation_id, job_id, reserved_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(site_id, correlation_id) DO NOTHING""",
                (site_id, correlation_id, job_id, now),
            ).rowcount
            return "reserved" if inserted else "existing"

    def web_form_submission_correlation(self, job_id):
        row = self.db.execute(
            "SELECT correlation_id FROM web_form_submission WHERE job_id=?", (job_id,),
        ).fetchone()
        return row["correlation_id"] if row else None

    def web_form_submission_job(self, site_id, correlation_id):
        row = self.db.execute(
            "SELECT job_id FROM web_form_submission WHERE site_id=? AND correlation_id=?",
            (site_id, correlation_id),
        ).fetchone()
        return row["job_id"] if row else None

    def seed_task_items(self, job_id, token, items):
        """Persist the item plan before advancing the parent phase."""
        with self._transaction():
            now = time.time()
            if not self._active_item_owner(job_id, token, now):
                return False
            self.db.executemany(
                """INSERT INTO task_item (job_id, item_id, payload, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(job_id, item_id) DO NOTHING""",
                ((job_id, item_id, _json(payload), now) for item_id, payload in items),
            )
        return True

    def finish_task_item(self, job_id, token, item_id, result):
        """Only the current parent lease may commit a result, once per item."""
        with self._transaction():
            now = time.time()
            if not self._active_item_owner(job_id, token, now):
                return False
            return self.db.execute(
                """UPDATE task_item SET result=?, updated_at=?
                   WHERE job_id=? AND item_id=? AND result IS NULL""",
                (_json(result), now, job_id, item_id),
            ).rowcount == 1

    def yield_task_items(self, job_id, token):
        """Release a content slot between batches without consuming a retry."""
        with self._transaction():
            now = time.time()
            row = self.db.execute(
                """SELECT * FROM job WHERE id=? AND token=? AND state='running'
                   AND phase='verify_content' AND lease_until>?""",
                (job_id, token, now),
            ).fetchone()
            if row is None:
                return False
            self.db.execute(
                """UPDATE job SET state='pending', same_attempt=1, ready_at=?, updated_at=?,
                          worker=NULL, token=NULL, lease_until=NULL WHERE id=?""",
                (now, now, job_id),
            )
            self._event(row, "task_items_yielded")
            return True

    def task_item_result(self, job_id, item_id):
        """Read the settled result for one item of the same job."""
        row = self.db.execute(
            "SELECT result FROM task_item WHERE job_id=? AND item_id=?", (job_id, item_id),
        ).fetchone()
        return json.loads(row["result"]) if row and row["result"] is not None else None

    def task_items(self, job_id, *, pending_only=False):
        """Yield items in bounded pages without keeping a SQLite cursor across work."""
        after = ""
        pending = " AND result IS NULL" if pending_only else ""
        while True:
            rows = self.db.execute(
                "SELECT item_id, payload, result FROM task_item WHERE job_id=? AND item_id>?"
                + pending + " ORDER BY item_id LIMIT 32",
                (job_id, after),
            ).fetchall()
            if not rows:
                return
            for row in rows:
                yield (row["item_id"], json.loads(row["payload"]),
                       json.loads(row["result"]) if row["result"] is not None else None)
            after = rows[-1]["item_id"]

    def task_item_progress(self, job_id):
        """Return persisted work counts for status displays."""
        row = self.db.execute(
            "SELECT count(*), count(result) FROM task_item WHERE job_id=?", (job_id,),
        ).fetchone()
        return {"total": row[0], "completed": row[1], "pending": row[0] - row[1]}

    def renew(self, job_id: str, token: str, lease: float = 300) -> bool:
        if isinstance(lease, bool) or not isinstance(lease, (int, float)) or lease <= 0:
            raise ValueError("lease must be positive")
        now = time.time()
        with self._transaction():
            changed = self.db.execute(
                """UPDATE job SET lease_until=?, updated_at=?
                   WHERE id=? AND state='running' AND token=? AND lease_until>?""",
                (now + lease, now, job_id, token, now),
            ).rowcount
            if changed:
                row = self.db.execute("SELECT * FROM job WHERE id=?", (job_id,)).fetchone()
                self._event(row, "renewed")
            return changed == 1

    def register_evidence(
        self,
        task_id: str,
        step_id: str,
        attempt: int,
        evidence: Iterable[dict[str, Any]],
        *,
        domain: str = "general",
        entity_key: str | None = None,
    ) -> None:
        now = time.time()
        for item in evidence:
            ref = item.get("ref")
            if not isinstance(ref, str) or not ref.startswith(step_id + "#"):
                raise ValueError("evidence ref must be canonical and belong to step_id")
            suffix = ref.rsplit("#", 1)[-1]
            if not suffix.isdecimal():
                raise ValueError("evidence ref must use <step_id>#<index>")
            if item.get("attempt") != attempt:
                raise ValueError("evidence attempt does not match job attempt")
            self.db.execute(
                """INSERT INTO evidence(task_id,ref,domain,entity_key,step_id,attempt,
                                        evidence_id,type,uri,excerpt,sha256,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(task_id,step_id,attempt,ref) DO UPDATE SET
                       domain=excluded.domain,entity_key=excluded.entity_key,
                       evidence_id=excluded.evidence_id,type=excluded.type,uri=excluded.uri,
                       excerpt=excluded.excerpt,sha256=excluded.sha256""",
                (
                    task_id,
                    ref,
                    domain,
                    entity_key,
                    step_id,
                    attempt,
                    item["id"],
                    item["type"],
                    item.get("uri"),
                    item.get("excerpt", ""),
                    item.get("sha256"),
                    now,
                ),
            )

    def submit_specialist_result(self, job_id: str, token: str, result: ResultEnvelope) -> bool:
        now = time.time()
        with self._transaction():
            row = self.db.execute(
                "SELECT * FROM job WHERE id=? AND state='running' AND token=? AND lease_until>?",
                (job_id, token, now),
            ).fetchone()
            if row is None:
                return False
            if row["phase"] != "specialist":
                raise ValueError("job is not in specialist phase")
            if result.task_id != row["task"] or result.step_id != job_id or result.attempt != row["attempt"]:
                raise ValueError("result envelope identity does not match claimed job")
            self.register_evidence(
                result.task_id,
                result.step_id,
                result.attempt,
                [item.__dict__ for item in result.evidence],
                domain=row["domain"],
                entity_key=row["entity_key"],
            )
            payload = json.loads(row["payload"])
            payload["specialist_result"] = result.to_dict()
            self.db.execute(
                """UPDATE job SET role='overovatel',resource='verify_cpu',phase='verify_cpu',
                                  state='pending',same_attempt=1,token=NULL,lease_until=NULL,
                                  worker=NULL,payload=?,artifact=NULL,updated_at=? WHERE id=?""",
                (_json(payload), now, job_id),
            )
            self._event(row, "specialist_result_submitted")
            return True

    def advance_after_verify_cpu(
        self, job_id: str, token: str, readiness: str, artifact: Any
    ) -> bool:
        if readiness not in READINESS:
            raise ValueError(f"unsupported readiness state: {readiness!r}")
        now = time.time()
        with self._transaction():
            row = self.db.execute(
                "SELECT * FROM job WHERE id=? AND state='running' AND token=? AND lease_until>?",
                (job_id, token, now),
            ).fetchone()
            if row is None:
                return False
            if row["phase"] != "verify_cpu":
                raise ValueError("job is not in verify_cpu phase")
            payload = json.loads(row["payload"])
            payload["verify_cpu"] = artifact
            if readiness == "ready":
                self.db.execute(
                    """UPDATE job SET phase='verify_content',resource='llm',state='pending',
                                      same_attempt=1,token=NULL,lease_until=NULL,worker=NULL,
                                      payload=?,updated_at=? WHERE id=?""",
                    (_json(payload), now, job_id),
                )
                self._event(row, "verify_content_ready")
                return True
            if readiness == "skipped_due_to_failure":
                verdict = "NESPLNĚNO"
                retry_class = "substantive"
            elif readiness == "waiting_for_evidence":
                verdict = "NEOVĚŘENO"
                retry_class = "needs_evidence"
            else:
                verdict = artifact.get("verdict") if isinstance(artifact, dict) else None
                if verdict not in VERDICTS:
                    verdict = "NEOVĚŘENO"
                retry_class = None
            self._complete_verification(row, token, payload, artifact, verdict, retry_class)
            return True

    def _complete_verification(
        self,
        row: sqlite3.Row,
        token: str,
        payload: Any,
        artifact: Any,
        verdict: str,
        retry_class: str | None = None,
    ) -> None:
        now = time.time()
        retry_class = retry_class or self._retry_class(verdict, artifact=artifact)
        if verdict == "SPLNĚNO":
            state = "done"
            ready_at = 0
        elif self._retry_allowed(row, retry_class):
            state = "pending"
            ready_at = now + min(60, 2 ** min(row["attempt"], 6))
            payload = dict(payload) if isinstance(payload, dict) else {"previous": payload}
            payload["last_verification"] = artifact
            payload["retry_phase"] = row["phase"]
        else:
            state = "blocked"
            ready_at = 0
        self.db.execute(
            """UPDATE job SET state=?,artifact=?,verdict=?,feedback=?,payload=?,ready_at=?,
                              same_attempt=0,token=NULL,lease_until=NULL,worker=NULL,updated_at=?
               WHERE id=? AND token=?""",
            (
                state,
                _json(artifact),
                verdict if state != "pending" else None,
                _json({"retry_class": retry_class}) if state == "pending" else None,
                _json(payload),
                ready_at,
                now,
                row["id"],
                token,
            ),
        )
        self._event(row, "verification_finished", {"verdict": verdict, "state": state})
        if state == "pending":
            self._event(row, "retry_scheduled", {"retry_class": retry_class})
        if state == "blocked":
            self._notify_waiting_input(row, artifact, retry_class)
            self._propagate_blocked(row["id"])

    def finish_verification(
        self, job_id: str, token: str, artifact: Any, verdict: str, feedback: Any = None
    ) -> bool:
        if artifact is None or verdict not in VERDICTS:
            raise ValueError("artifact and a supported verdict are required")
        now = time.time()
        with self._transaction():
            row = self.db.execute(
                "SELECT * FROM job WHERE id=? AND state='running' AND token=? AND lease_until>?",
                (job_id, token, now),
            ).fetchone()
            if row is None:
                return False
            if row["phase"] not in {"verify_cpu", "verify_content"}:
                raise ValueError("job is not in a verification phase")
            retry_class = self._retry_class(verdict, feedback=feedback, artifact=artifact)
            if verdict == "SPLNĚNO":
                state, ready_at = "done", 0
            elif self._retry_allowed(row, retry_class):
                state = "pending"
                ready_at = now + min(60, 2 ** min(row["attempt"], 6))
            else:
                state, ready_at = "blocked", 0
            self.db.execute(
                """UPDATE job SET state=?,artifact=?,verdict=?,feedback=?,ready_at=?,same_attempt=0,
                                  token=NULL,lease_until=NULL,worker=NULL,updated_at=? WHERE id=?""",
                (
                    state,
                    _json(artifact),
                    verdict if state != "pending" else None,
                    _json(feedback) if feedback is not None else None,
                    ready_at,
                    now,
                    job_id,
                ),
            )
            self._event(row, "verification_finished", {"verdict": verdict, "state": state})
            if state == "pending":
                self._event(row, "retry_scheduled", {"retry_class": retry_class})
            if state == "blocked":
                self._notify_waiting_input(row, artifact, retry_class)
                self._propagate_blocked(job_id)
            return True

    def finish(
        self,
        job_id: str,
        token: str,
        artifact: Any,
        verdict: str | None = None,
        feedback: Any = None,
    ) -> bool:
        if artifact is None or verdict not in (None, *VERDICTS):
            raise ValueError("artifact is required and verdict must be valid")
        now = time.time()
        with self._transaction():
            row = self.db.execute(
                "SELECT * FROM job WHERE id=? AND state='running' AND token=? AND lease_until>?",
                (job_id, token, now),
            ).fetchone()
            if row is None:
                return False
            if verdict == "SPLNĚNO" or row["phase"] == "finalize":
                state, ready_at, stored_verdict = "done", 0, verdict
            else:
                retry_class = self._retry_class(
                    verdict or "NEOVĚŘENO", feedback=feedback, artifact=artifact
                )
                if (
                    verdict not in (None, "SPLNĚNO")
                    and row["phase"] != "finalize"
                    and self._retry_allowed(row, retry_class)
                ):
                    state = "pending"
                    ready_at = now + min(60, 2 ** min(row["attempt"], 6))
                    stored_verdict = None
                else:
                    state, ready_at, stored_verdict = "blocked", 0, verdict or "NEOVĚŘENO"
            self.db.execute(
                """UPDATE job SET state=?,artifact=?,verdict=?,feedback=?,ready_at=?,same_attempt=0,
                                  token=NULL,lease_until=NULL,worker=NULL,updated_at=? WHERE id=?""",
                (
                    state,
                    _json(artifact),
                    stored_verdict,
                    _json(feedback) if feedback is not None else None,
                    ready_at,
                    now,
                    job_id,
                ),
            )
            self._event(row, "finished", {"verdict": stored_verdict, "state": state})
            if state == "pending":
                self._event(row, "retry_scheduled", {"retry_class": retry_class})
            if state == "blocked":
                self._notify_waiting_input(row, artifact, retry_class)
                self._propagate_blocked(job_id)
            return True

    def record_job_error(
        self, job_id, token, error: RecoverableJobError, *, retry_safe=False,
        notify=True, artifact_status="job_error", details=None,
    ):
        """Settle a classified failure and enqueue its notification atomically."""
        with self._transaction():
            now = time.time()
            row = self.db.execute(
                "SELECT * FROM job WHERE id=? AND token=? AND state='running' AND lease_until>?",
                (job_id, token, now),
            ).fetchone()
            if row is None:
                return False
            kind = json.loads(row["payload"]).get("kind")
            delivery = kind in {"job_error_notification", "web_notification"}
            retry = not delivery and retry_safe and error.retryable and self._retry_allowed(row, "technical")
            terminal = not retry
            error_record = {
                "code": error.code, "severity": error.severity, "reason": error.code,
                "job_id": job_id, "task_id": row["task"], "role": row["role"],
                "attempt": row["attempt"], "max_attempts": row["max_attempts"],
                "terminal": terminal,
                "retry_exhausted": terminal and error.retryable and retry_safe and not delivery,
            }
            artifact = {**(details or {}), "status": artifact_status, "job_error": error_record,
                        "execution_status": "CHYBA ÚLOHY" if terminal else "OPAKOVÁNÍ",
                        "retry_class": "technical" if retry else "none"}
            if delivery:
                artifact["delivery_status"] = "unknown"
            self.db.execute(
                """UPDATE job SET state=?, verdict=NULL, artifact=?, feedback=?, ready_at=?,
                                  same_attempt=0, token=NULL, lease_until=NULL, worker=NULL, updated_at=?
                   WHERE id=?""",
                ("pending" if retry else "blocked", _json(artifact), _json({"reason": error.code}),
                 now + min(60, 2 ** min(row["attempt"], 6)) if retry else 0, now, job_id),
            )
            self._event(row, "job_error", error_record)
            if retry:
                self._event(row, "retry_scheduled", {"retry_class": "technical"})
                return True
            self._propagate_blocked(job_id)
            if notify and not delivery:
                notification_id = "job-error-notify-" + sha256(job_id.encode()).hexdigest()
                run_id = json.loads(row["payload"]).get("run_id")
                communication.enqueue(self.db, failure_event(notification_id, error_record, row["domain"], run_id))
                self._insert_job(
                    id=notification_id, task=notification_id, role="koordinator",
                    phase="finalize", resource="verify_cpu", domain=row["domain"],
                    depends_on=[(job_id, False)], max_attempts=1,
                    payload={"kind": "job_error_notification", "failure": error_record},
                )
            return True

    def _propagate_blocked(self, predecessor: str) -> None:
        now = time.time()
        dependents = self.db.execute(
            "SELECT job_id FROM dependency WHERE predecessor=? AND needs_pass=1",
            (predecessor,),
        ).fetchall()
        for item in dependents:
            row = self.db.execute("SELECT * FROM job WHERE id=?", (item["job_id"],)).fetchone()
            if row and row["state"] == "pending":
                self.db.execute(
                    """UPDATE job SET state='blocked',verdict='NEOVĚŘENO',
                                      feedback=?,updated_at=? WHERE id=?""",
                    (
                        _json({"reason": "blocked_by_predecessor", "predecessor": predecessor}),
                        now,
                        item["job_id"],
                    ),
                )
                self._event(row, "blocked_by_predecessor", predecessor)
                self._propagate_blocked(item["job_id"])

    def recover(
        self, job_id: str, token: str, *, stopped: bool, safe_to_retry: bool
    ) -> bool:
        if type(stopped) is not bool or type(safe_to_retry) is not bool:
            raise ValueError("stopped and safe_to_retry must be booleans")
        if not stopped:
            return False
        with self._transaction():
            now = time.time()
            row = self.db.execute(
                """SELECT * FROM job WHERE id=? AND state='running' AND token=? AND lease_until<=?""",
                (job_id, token, now),
            ).fetchone()
            if row is None:
                return False
            payload = json.loads(row["payload"])
            kind = payload.get("kind")
            if kind == "web_notification" and payload.get("communication_version") == 1:
                # Shared delivery has its own persistent attempt record and permits repeating this projection.
                self.db.execute(
                    """UPDATE job SET state='pending',ready_at=0,same_attempt=1,
                                      token=NULL,lease_until=NULL,worker=NULL,updated_at=? WHERE id=?""",
                    (now, job_id),
                )
                self._event(row, "requeued")
                return True
            delivery = kind in {"job_error_notification", "web_notification"}
            form_attempt = None
            if kind == "web_interaction" and payload.get("descriptor", {}).get("action") == "isolated_form_submission":
                form_attempt = self.web_form_submission_correlation(job_id)
            retry = not (delivery or form_attempt) and safe_to_retry and self._retry_allowed(row, "technical")
            state = "pending" if retry else "blocked"
            if delivery:
                self.db.execute("UPDATE job SET artifact=? WHERE id=?", (
                    _json({"status": "notification_outcome_unknown", "delivery_status": "unknown",
                           "reason": "interrupted_delivery"}), job_id,
                ))
            if form_attempt:
                self.db.execute("UPDATE job SET artifact=? WHERE id=?", (
                    _json({"form_submission": {"status": "outcome_unknown", "mode": "reserved",
                                               "correlation_id": form_attempt}}), job_id,
                ))
            self.db.execute(
                """UPDATE job SET state=?,verdict=?,ready_at=?,same_attempt=0,
                                  token=NULL,lease_until=NULL,worker=NULL,feedback=?,updated_at=?
                   WHERE id=?""",
                (
                    state,
                    None if retry else "NEOVĚŘENO",
                    now + min(60, 2 ** min(row["attempt"], 6)) if retry else 0,
                    None if retry else _json({"reason": "recovery_blocked"}),
                    now,
                    job_id,
                ),
            )
            self._event(row, "requeued" if retry else "recovery_blocked")
            if retry:
                self._event(row, "retry_scheduled", {"retry_class": "technical"})
            if not retry:
                self._propagate_blocked(job_id)
            return True

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM job WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def history(self, job_id: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT * FROM history WHERE job_id=? ORDER BY at ASC, id ASC", (job_id,)
            )
        ]

    def evidence(self, task_id: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT * FROM v_evidence_overview WHERE task_id=? ORDER BY step_id,attempt,ref",
                (task_id,),
            )
        ]

    def archive_expired(
        self,
        *,
        retention_days: int | None = None,
        batch_size: int | None = None,
        now_ts: float | None = None,
    ) -> dict[str, int]:
        return self.storage.archive_expired(
            retention_days=(
                retention_days
                if retention_days is not None
                else self.storage_config.retention_days
            ),
            batch_size=(
                batch_size if batch_size is not None else self.storage_config.batch_size
            ),
            now_ts=now_ts,
        )

    def get_entity_history(
        self, entity_key: str, *, domain: str | None = None
    ) -> list[dict[str, Any]]:
        return self.storage.get_entity_history(entity_key, domain=domain)

    def list_queue_window(
        self, *, since_ts: float, domain: str | None = None
    ) -> list[dict[str, Any]]:
        return self.storage.list_queue_window(since_ts=since_ts, domain=domain)

    def collect_children_results(self, parent_id: str) -> list[dict[str, Any]] | None:
        parent = self.db.execute("SELECT * FROM job WHERE id=?", (parent_id,)).fetchone()
        if parent is None:
            raise KeyError(parent_id)
        if not parent["children_closed"]:
            return None
        children = self.db.execute(
            "SELECT * FROM job WHERE parent_id=? ORDER BY rowid", (parent_id,)
        ).fetchall()
        if any(child["state"] not in {"done", "blocked"} for child in children):
            return None
        return [
            {
                "id": child["id"],
                "state": child["state"],
                "verdict": child["verdict"],
                "attempt": child["attempt"],
                "artifact": json.loads(child["artifact"]) if child["artifact"] else None,
            }
            for child in children
        ]
