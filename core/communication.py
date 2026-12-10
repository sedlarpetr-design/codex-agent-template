"""Durable project notifications stored in the coordinator database."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from importlib import import_module
import json
import math
import os
import re
from pathlib import Path, PurePosixPath
import time
from typing import Protocol
from urllib.parse import urlsplit
from uuid import uuid4

SCHEMA = """
CREATE TABLE IF NOT EXISTS communication_event (
    id TEXT PRIMARY KEY,
    event TEXT NOT NULL,
    occurred_at REAL NOT NULL,
    delivery_state TEXT NOT NULL DEFAULT 'pending',
    delivery_reason TEXT,
    attempt_token TEXT,
    attempt_expires REAL
);
CREATE INDEX IF NOT EXISTS communication_pending
    ON communication_event(delivery_state, occurred_at);
CREATE TABLE IF NOT EXISTS communication_attempt (
    token TEXT PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES communication_event(id),
    started_at REAL NOT NULL,
    finished_at REAL,
    state TEXT NOT NULL,
    channels TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS communication_queue (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    queue_id TEXT NOT NULL,
    managed_session TEXT,
    stopped_event TEXT
);
"""

EVENT_TYPES = frozenset({
    "run_started", "run_finished", "run_failed", "job_failed",
    "queue_stopped", "queue_resumed", "intervention_required",
})


def project_name(default: str = "general") -> str:
    return os.environ.get("NOTIFY_PROJECT", "").strip() or default


def _allowed_link(value: str) -> bool:
    if not value or any(char.isspace() or ord(char) < 32 for char in value) or "\\" in value:
        return False
    try:
        parts = urlsplit(value)
        if parts.query or parts.fragment or parts.username is not None or parts.password is not None:
            return False
        if parts.scheme or parts.netloc:
            return parts.scheme == "https" and bool(parts.hostname)
    except ValueError:
        return False
    path = PurePosixPath(parts.path)
    return not path.is_absolute() and ".." not in path.parts and bool(path.parts)


@dataclass(frozen=True)
class CommunicationEvent:
    id: str
    type: str
    occurred_at: float
    project: str
    state: str
    reason: str
    source: str
    run_id: str | None = None
    queue_id: str | None = None
    task_id: str | None = None
    job_id: str | None = None
    links: tuple[str, ...] = ()
    requested_action: str | None = None
    waiting_for: str | None = None
    details: dict[str, str | int | bool] | None = None

    def __post_init__(self) -> None:
        if self.type not in EVENT_TYPES or not math.isfinite(self.occurred_at) or self.occurred_at <= 0:
            raise ValueError("Invalid notification type or time")
        if not all(isinstance(value, str) and value.strip() for value in (
            self.id, self.project, self.state, self.reason, self.source,
        )):
            raise ValueError("Notification identity, project, state, reason and source are required")
        if any(not _allowed_link(link) for link in self.links):
            raise ValueError("Expected an approved HTTPS URL or relative artifact reference")
        if self.type == "intervention_required" and not (self.requested_action and self.waiting_for):
            raise ValueError("Interventions require an action and the work waiting for it")


class Sender(Protocol):
    def __call__(self, event: CommunicationEvent) -> dict: ...


def enqueue(db, event: CommunicationEvent) -> bool:
    """Use the caller's connection so a notification can commit with its cause."""
    payload = asdict(event)
    payload.pop("occurred_at")
    if event.details is not None and any(
        not isinstance(key, str) or type(value) not in (str, int, bool)
        for key, value in event.details.items()
    ):
        raise ValueError("Communication details must be public scalar values")
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    for variable in ("NOTIFY_TELEGRAM_BOT_TOKEN", "NOTIFY_WEBHOOK_URL"):
        credential = os.environ.get(variable, "").strip()
        if len(credential) >= 8 and credential in encoded:
            raise ValueError("Communication events cannot contain provider credentials")
    changed = db.execute(
        "INSERT INTO communication_event(id,event,occurred_at) VALUES (?,?,?) ON CONFLICT(id) DO NOTHING",
        (event.id, encoded, event.occurred_at),
    ).rowcount
    if not changed and db.execute("SELECT event FROM communication_event WHERE id=?", (event.id,)).fetchone()[0] != encoded:
        raise ValueError("Communication event ID already belongs to a different event")
    return bool(changed)


def legacy_fields(event: CommunicationEvent) -> tuple:
    if event.type == "job_failed" and event.details:
        return event.task_id, event.state, event.details
    return (
        event.run_id or event.task_id or event.queue_id or event.id,
        event.state,
        {key: value for key, value in {
            **(event.details or {}), "projekt": event.project, "událost": event.type, "ID": event.id,
            "důvod": event.reason, "úloha": event.job_id,
            "akce": event.requested_action, "čeká": event.waiting_for,
            "odpověď": "V projektové relaci uveďte ID události a rozhodnutí."
            if event.type == "intervention_required" else None,
            "další výstupy": ", ".join(event.links[1:]) or None,
        }.items() if value is not None},
        event.links[0] if event.links else None,
    )


def configured_sender(event: CommunicationEvent) -> dict:
    from notifier import send_run_notification

    adapter = os.environ.get("NOTIFY_SENDER", "").strip()
    if adapter:
        from notifier import _is_enabled

        if not _is_enabled():
            return {"sent": False, "reason": "disabled"}
        module, separator, name = adapter.partition(":")
        if not separator or not module or not name:
            return {"sent": False, "reason": "adapter_configuration"}
        try:
            sender = getattr(import_module(module), name)
        except (ImportError, AttributeError):
            return {"sent": False, "reason": "adapter_configuration"}
        if not callable(sender):
            return {"sent": False, "reason": "adapter_configuration"}
        return sender(event)
    return send_run_notification(*legacy_fields(event))


def _delivery(result: dict) -> tuple[str, str, dict]:
    reason = result.get("reason")
    channels = {}
    for name, channel in (result.get("channels") or {}).items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
            continue
        if channel.get("ok") is True:
            channels[name] = "sent"
        elif channel.get("detail") == "delivery_unknown":
            channels[name] = "unknown"
        else:
            channels[name] = "failed"
    if result.get("sent") is True:
        return "sent", "ok", channels
    if reason in ("disabled", "no_channel_configured"):
        return "disabled", reason, channels
    if reason == "delivery_unknown" or "unknown" in channels.values():
        return "unknown", "provider_outcome_unknown", channels
    return "failed", "adapter_configuration" if reason == "adapter_configuration" else "all_channels_failed", channels


def expire_attempts(queue) -> None:
    now = time.time()
    with queue._transaction():
        queue.db.execute(
            """UPDATE communication_attempt SET state='unknown',finished_at=? WHERE token IN (
                   SELECT attempt_token FROM communication_event WHERE delivery_state='sending' AND attempt_expires<=?)""",
            (now, now),
        )
        queue.db.execute(
            """UPDATE communication_event SET delivery_state='unknown',delivery_reason='interrupted_delivery'
               WHERE delivery_state='sending' AND attempt_expires<=?""", (now,),
        )


def deliver(queue, event_id: str, send: Sender = configured_sender) -> dict:
    """Claim one attempt before I/O, then record the outcome without holding the write lock."""
    from notifier import _get_timeout_sec

    expire_attempts(queue)
    db = queue.db
    token = uuid4().hex
    now = time.time()
    with queue._transaction():
        row = db.execute("SELECT * FROM communication_event WHERE id=?", (event_id,)).fetchone()
        if row is None:
            raise KeyError(event_id)
        if row["delivery_state"] != "pending":
            return {"sent": row["delivery_state"] == "sent", "reason": row["delivery_reason"],
                    "delivery_status": row["delivery_state"]}
        db.execute(
            """UPDATE communication_event SET delivery_state='sending',attempt_token=?,attempt_expires=?
               WHERE id=?""", (token, now + 60 + 2 * _get_timeout_sec(), event_id),
        )
        db.execute(
            "INSERT INTO communication_attempt(token,event_id,started_at,state) VALUES (?,?,?,'sending')",
            (token, event_id, now),
        )
    event = CommunicationEvent(occurred_at=row["occurred_at"], **json.loads(row["event"]))
    try:
        state, reason, channels = _delivery(send(event))
    except Exception:
        # The provider may already have accepted the send. Never store its exception or retry blindly.
        state, reason, channels = "unknown", "provider_outcome_unknown", {}
    with queue._transaction():
        db.execute(
            """UPDATE communication_event SET delivery_state=?,delivery_reason=?
               WHERE id=? AND attempt_token=?""", (state, reason, event_id, token),
        )
        db.execute(
            "UPDATE communication_attempt SET state=?,finished_at=?,channels=? WHERE token=?",
            (state, time.time(), json.dumps(channels), token),
        )
    return {"sent": state == "sent", "reason": reason, "delivery_status": state}


def drain_pending(queue) -> None:
    expire_attempts(queue)
    events = queue.db.execute(
        "SELECT id FROM communication_event WHERE delivery_state='pending' ORDER BY occurred_at,rowid"
    ).fetchall()
    for row in events:
        deliver(queue, row["id"])


def main(argv: list[str] | None = None) -> int:
    from .coordinator import Coordinator

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("action", choices=("deliver", "status"))
    args = parser.parse_args(argv)
    if not args.database.is_file():
        parser.error("Expected an existing project database")
    with Coordinator(str(args.database)) as queue:
        if args.action == "deliver":
            from .queue_lifecycle import coordinator_lock

            try:
                with coordinator_lock(args.database.resolve(), blocking=False):
                    queue.recover_communication_queue()
                    queue.settle_communication_queue()
            except BlockingIOError:
                pass
            drain_pending(queue)
        else:
            expire_attempts(queue)
            rows = queue.db.execute(
                "SELECT id,occurred_at,delivery_state,delivery_reason FROM communication_event ORDER BY occurred_at,id"
            )
            print(json.dumps([dict(row) for row in rows], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
