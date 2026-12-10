"""Central time-ordered storage abstraction and serverless Dual-SQLite engine (Hot + Archive)."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Protocol


def uuid7() -> str:
    """Generate a time-ordered UUIDv7 string (RFC 9562) using Python stdlib only."""
    unix_ms = int(time.time() * 1000) & ((1 << 48) - 1)
    rand_bytes = os.urandom(10)
    rand_a = int.from_bytes(rand_bytes[:2], "big") & 0x0FFF
    rand_b = int.from_bytes(rand_bytes[2:], "big") & ((1 << 62) - 1)

    value = (unix_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0x2 << 62) | rand_b
    hex_str = f"{value:032x}"
    return f"{hex_str[:8]}-{hex_str[8:12]}-{hex_str[12:16]}-{hex_str[16:20]}-{hex_str[20:]}"


@dataclass(frozen=True)
class ArchiveSchedule:
    enabled: bool = True
    weekday: str = "saturday"
    hour: int = 2
    minute: int = 0


@dataclass(frozen=True)
class StorageConfig:
    hot_db: str = "data/hot.db"
    archive_db: str | None = "data/archive.db"
    retention_days: int = 7
    batch_size: int = 500
    emergency_hot_rows: int = 20000
    schedule: ArchiveSchedule = field(default_factory=ArchiveSchedule)
    archive_enabled: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "StorageConfig":
        if not data:
            return cls()
        sched_raw = data.get("schedule") or {}
        archive_enabled = data.get("archive_enabled", False)
        if type(archive_enabled) is not bool:
            raise ValueError("archive_enabled must be a boolean")
        schedule = ArchiveSchedule(
            enabled=bool(sched_raw.get("enabled", True)),
            weekday=str(sched_raw.get("weekday", "saturday")).lower(),
            hour=int(sched_raw.get("hour", 2)),
            minute=int(sched_raw.get("minute", 0)),
        )
        return cls(
            hot_db=str(data.get("hot_db", "data/hot.db")),
            archive_db=data.get("archive_db", "data/archive.db"),
            retention_days=int(data.get("retention_days", 7)),
            batch_size=int(data.get("batch_size", 500)),
            emergency_hot_rows=int(data.get("emergency_hot_rows", 20000)),
            schedule=schedule,
            archive_enabled=archive_enabled,
        )


class TaskRepository(Protocol):
    """Repository boundary allowing future swap from Dual-SQLite to PostgreSQL."""

    def archive_expired(
        self, *, retention_days: int | None = None, batch_size: int | None = None
    ) -> dict[str, int]:
        ...

    def get_entity_history(
        self, entity_key: str, *, domain: str | None = None
    ) -> list[dict[str, Any]]:
        ...

    def list_queue_window(
        self, *, since_ts: float, domain: str | None = None
    ) -> list[dict[str, Any]]:
        ...


ARCHIVE_SCHEMA = """
PRAGMA foreign_keys=OFF;

CREATE TABLE IF NOT EXISTS job (
    id TEXT PRIMARY KEY,
    domain TEXT NOT NULL DEFAULT 'general',
    entity_key TEXT,
    task TEXT NOT NULL,
    role TEXT NOT NULL,
    resource TEXT NOT NULL,
    phase TEXT NOT NULL,
    parent_id TEXT,
    children_closed INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 50,
    payload TEXT NOT NULL,
    state TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    same_attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 1,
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

CREATE INDEX IF NOT EXISTS idx_arch_job_entity ON job(entity_key, domain, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_arch_job_domain_time ON job(domain, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_arch_job_task ON job(task);

CREATE TABLE IF NOT EXISTS dependency (
    job_id TEXT NOT NULL,
    predecessor TEXT NOT NULL,
    needs_pass INTEGER NOT NULL,
    PRIMARY KEY (job_id, predecessor)
);

CREATE TABLE IF NOT EXISTS history (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT 'general',
    entity_key TEXT,
    attempt INTEGER NOT NULL,
    event TEXT NOT NULL,
    at REAL NOT NULL,
    details TEXT
);

CREATE INDEX IF NOT EXISTS idx_arch_history_job ON history(job_id, at ASC);
CREATE INDEX IF NOT EXISTS idx_arch_history_entity ON history(entity_key, at ASC);

CREATE TABLE IF NOT EXISTS evidence (
    task_id TEXT NOT NULL,
    ref TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT 'general',
    entity_key TEXT,
    step_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    evidence_id TEXT NOT NULL,
    type TEXT NOT NULL,
    uri TEXT,
    excerpt TEXT,
    sha256 TEXT,
    created_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (task_id, step_id, attempt, ref)
);

CREATE INDEX IF NOT EXISTS idx_arch_evidence_entity ON evidence(entity_key, created_at DESC);
"""


def apply_schema(connection: sqlite3.Connection, schema: str) -> None:
    # sqlite3.executescript would commit the caller's transaction.
    statement = ""
    for line in schema.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""


@contextmanager
def upgrade_evidence_key(connection: sqlite3.Connection):
    key = {row[1] for row in connection.execute("PRAGMA table_info(evidence)") if row[5]}
    migrate = key == {"task_id", "ref"}
    if migrate:
        connection.execute("DROP VIEW IF EXISTS v_evidence_overview")
        connection.execute("DROP INDEX IF EXISTS idx_arch_evidence_entity")
        connection.execute("ALTER TABLE evidence RENAME TO evidence_before_attempt_key")
    yield
    if migrate:
        fields = "task_id,ref,domain,entity_key,step_id,attempt,evidence_id,type,uri,excerpt,sha256,created_at"
        connection.execute(
            f"INSERT INTO evidence ({fields}) SELECT {fields} FROM evidence_before_attempt_key"
        )
        connection.execute("DROP TABLE evidence_before_attempt_key")


class DualSqliteStorage:
    """Manages fast operational hot.db + long-term archive.db via ATTACH DATABASE."""

    def __init__(
        self, hot_db: sqlite3.Connection, archive_path: str | Path | None = None,
        *, archive_enabled: bool = False,
    ) -> None:
        self.hot = hot_db
        self.archive_enabled = archive_enabled is True
        self.archive_path = str(archive_path) if archive_path else None
        if self.archive_path and self.archive_path != ":memory:":
            Path(self.archive_path).parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.archive_path)) as arch_conn:
                arch_conn.execute("PRAGMA journal_mode=WAL")
                with arch_conn:
                    arch_conn.execute("BEGIN IMMEDIATE")
                    with upgrade_evidence_key(arch_conn):
                        apply_schema(arch_conn, ARCHIVE_SCHEMA)

    def should_run_scheduled_archive(
        self, config: StorageConfig, now_utc: datetime | None = None
    ) -> bool:
        if not self.archive_enabled or not config.archive_enabled:
            return False
        now = now_utc or datetime.now(timezone.utc)
        hot_count = self.hot.execute("SELECT COUNT(*) FROM job").fetchone()[0]
        if hot_count >= config.emergency_hot_rows:
            return True
        if not config.schedule.enabled:
            return False
        weekday_name = now.strftime("%A").lower()
        return (
            weekday_name == config.schedule.weekday.lower()
            and now.hour == config.schedule.hour
            and now.minute >= config.schedule.minute
        )

    def archive_expired(
        self,
        *,
        retention_days: int = 7,
        batch_size: int = 500,
        now_ts: float | None = None,
    ) -> dict[str, int]:
        """Copy closed work, verify the committed copy, then prune the hot database."""
        empty = {"jobs_moved": 0, "history_moved": 0, "evidence_moved": 0}
        if not self.archive_enabled or not self.archive_path or self.archive_path == ":memory:":
            return empty
        if retention_days < 0 or batch_size < 1:
            raise ValueError("retention_days must be >= 0 and batch_size >= 1")

        cutoff = (now_ts if now_ts is not None else time.time()) - (retention_days * 86400)
        # Hold the hot write lock across both phases so no dependency or evidence
        # can appear between selection and deletion. The archive commits separately.
        with self.hot:
            self.hot.execute("BEGIN IMMEDIATE")
            job_ids = self._closed_archive_batch(cutoff, batch_size)
            if not job_ids:
                return empty
            self.hot.execute("CREATE TEMP TABLE IF NOT EXISTS archive_batch(id TEXT PRIMARY KEY)")
            self.hot.execute("DELETE FROM temp.archive_batch")
            self.hot.executemany("INSERT INTO temp.archive_batch VALUES (?)", ((i,) for i in job_ids))
            keys = {"job": "id", "history": "job_id", "evidence": "step_id", "dependency": "job_id"}
            records = {}
            for table, field in keys.items():
                cursor = self.hot.execute(
                    f"SELECT * FROM main.{table} WHERE {field} IN (SELECT id FROM temp.archive_batch)"
                )
                records[table] = ([column[0] for column in cursor.description],
                                  [tuple(row) for row in cursor])

            self._commit_archive(records)
            self._verify_archive(records)
            for table in ("history", "evidence", "dependency", "job"):
                self.hot.execute(
                    f"DELETE FROM main.{table} WHERE {keys[table]} IN (SELECT id FROM temp.archive_batch)"
                )
            return {"jobs_moved": len(job_ids), "history_moved": len(records["history"][1]),
                    "evidence_moved": len(records["evidence"][1])}

    def _closed_archive_batch(self, cutoff: float, batch_size: int) -> list[str]:
        rows = self.hot.execute(
            "SELECT id, domain, task, parent_id, state, children_closed, updated_at FROM job "
            "ORDER BY updated_at, id"
        ).fetchall()
        links = {row["id"]: set() for row in rows}
        first_by_task = {}

        def link(left, right):
            if right in links and left != right:
                links[left].add(right)
                links[right].add(left)

        for row in rows:
            identity = row["id"]
            link(identity, row["parent_id"])
            first = first_by_task.setdefault((row["domain"], row["task"]), identity)
            link(identity, first)
        for edge in self.hot.execute("SELECT job_id, predecessor FROM dependency"):
            link(edge["job_id"], edge["predecessor"])

        eligible = {row["id"] for row in rows if row["state"] in {"done", "blocked"}
                    and row["children_closed"] and 0 < row["updated_at"] < cutoff}
        seen, selected = set(), []
        for row in rows:
            identity = row["id"]
            if identity not in eligible or identity in seen:
                continue
            component, remaining = {identity}, [identity]
            while remaining:
                neighbors = links[remaining.pop()] - component
                component.update(neighbors)
                remaining.extend(neighbors)
            seen.update(component)
            if component <= eligible:
                if selected and len(selected) + len(component) > batch_size:
                    break
                selected.extend(sorted(component))
                if len(selected) >= batch_size:
                    break
        return selected

    def _commit_archive(self, records) -> None:
        with closing(sqlite3.connect(self.archive_path)) as archive, archive:
            archive.execute("PRAGMA synchronous=FULL")
            archive.execute("BEGIN IMMEDIATE")
            for table, (columns, rows) in records.items():
                fields = ",".join(columns)
                placeholders = ",".join("?" for _ in columns)
                archive.executemany(
                    f"INSERT INTO {table} ({fields}) VALUES ({placeholders}) ON CONFLICT DO NOTHING",
                    rows,
                )

    def _verify_archive(self, records) -> None:
        with closing(sqlite3.connect(self.archive_path)) as archive:
            for table, (columns, rows) in records.items():
                fields = ",".join(columns)
                keys = [row[1] for row in archive.execute(f"PRAGMA table_info({table})") if row[5]]
                predicate = " AND ".join(f"{key}=?" for key in keys)
                positions = [columns.index(key) for key in keys]
                for row in rows:
                    stored = archive.execute(
                        f"SELECT {fields} FROM {table} WHERE {predicate}",
                        tuple(row[position] for position in positions),
                    ).fetchone()
                    if stored != row:
                        raise RuntimeError(f"Archive verification failed for {table}")

    def get_entity_history(
        self, entity_key: str, *, domain: str | None = None
    ) -> list[dict[str, Any]]:
        """Query complete timeline of a business entity (order, URL, mail thread) across hot + archive."""
        params: list[Any] = [entity_key]
        domain_filter = ""
        if domain:
            domain_filter = " AND domain = ?"
            params.append(domain)

        if not self.archive_path or self.archive_path == ":memory:":
            rows = self.hot.execute(
                f"""SELECT 'hot' AS source, id, domain, entity_key, task, role, phase,
                           state, attempt, verdict, created_at, updated_at, artifact
                    FROM job WHERE entity_key = ?{domain_filter}
                    ORDER BY created_at DESC""",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

        escaped_path = self.archive_path.replace("'", "''")
        self.hot.execute(f"ATTACH DATABASE '{escaped_path}' AS arch")
        try:
            rows = self.hot.execute(
                f"""SELECT 'hot' AS source, id, domain, entity_key, task, role, phase,
                           state, attempt, verdict, created_at, updated_at, artifact
                    FROM main.job WHERE entity_key = ?{domain_filter}
                    UNION ALL
                    SELECT 'archive' AS source, id, domain, entity_key, task, role, phase,
                           state, attempt, verdict, created_at, updated_at, artifact
                    FROM arch.job AS archived WHERE entity_key = ?{domain_filter}
                      AND NOT EXISTS (SELECT 1 FROM main.job WHERE id = archived.id)
                    ORDER BY created_at DESC""",
                [*params, *params],
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            self.hot.execute("DETACH DATABASE arch")

    def list_queue_window(
        self, *, since_ts: float, domain: str | None = None
    ) -> list[dict[str, Any]]:
        """Unified query across hot.db and archive.db for a given time window (e.g. last 1 year)."""
        params: list[Any] = [since_ts]
        domain_filter = ""
        if domain:
            domain_filter = " AND domain = ?"
            params.append(domain)

        if not self.archive_path or self.archive_path == ":memory:":
            rows = self.hot.execute(
                f"""SELECT 'hot' AS source, id, domain, entity_key, task, role, state,
                           attempt, verdict, ready_at, created_at, updated_at
                    FROM job WHERE created_at >= ?{domain_filter}
                    ORDER BY created_at DESC""",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

        escaped_path = self.archive_path.replace("'", "''")
        self.hot.execute(f"ATTACH DATABASE '{escaped_path}' AS arch")
        try:
            rows = self.hot.execute(
                f"""SELECT 'hot' AS source, id, domain, entity_key, task, role, state,
                           attempt, verdict, ready_at, created_at, updated_at
                    FROM main.job WHERE created_at >= ?{domain_filter}
                    UNION ALL
                    SELECT 'archive' AS source, id, domain, entity_key, task, role, state,
                           attempt, verdict, ready_at, created_at, updated_at
                    FROM arch.job AS archived WHERE created_at >= ?{domain_filter}
                      AND NOT EXISTS (SELECT 1 FROM main.job WHERE id = archived.id)
                    ORDER BY created_at DESC""",
                [*params, *params],
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            self.hot.execute("DETACH DATABASE arch")