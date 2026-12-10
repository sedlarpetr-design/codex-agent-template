"""Single-process lifecycle for a local, SQLite-backed coordinator."""

import argparse
from contextlib import contextmanager
from hashlib import sha256
import importlib
import json
import logging
import os
from pathlib import Path
from queue import SimpleQueue
import re
import sqlite3
import subprocess
import sys
from threading import Event, Thread
import time
from uuid import uuid4

from .communication import drain_pending
from .coordinator import Coordinator
from .job_errors import RecoverableJobError


LEASE_SECONDS = 300
WORKER_MARKER = re.compile(r"queue-lifecycle:v1:(unsafe|[0-9a-f]{64}):[0-9a-f]{32}")
LOG = logging.getLogger(__name__)


@contextmanager
def coordinator_lock(database: Path, *, blocking: bool = True):
    """Wait for the OS to release the lock, including after process termination."""
    lock_path = database.with_name(database.name + ".coordinator.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        if os.name == "nt":
            import errno
            import msvcrt

            if lock.tell() == 0:
                lock.write(b"\0")
                lock.flush()
            while True:
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if not blocking:
                        raise BlockingIOError from exc
                    time.sleep(0.1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            mode = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(lock.fileno(), mode)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _load_handler(spec: str):
    module, separator, name = spec.partition(":")
    if not separator or not module or not name:
        raise ValueError("handler must be module:function")
    handler = getattr(importlib.import_module(module), name)
    if not callable(handler):
        raise ValueError("handler must be callable")
    return handler


def _recover_managed_jobs(queue: Coordinator, retry_key: str) -> None:
    expired = queue.db.execute(
        """SELECT id,token,worker FROM job WHERE state='running' AND lease_until<=?""",
        (time.time(),),
    ).fetchall()
    for row in expired:
        previous = WORKER_MARKER.fullmatch(row["worker"] or "")
        if previous:
            # A managed synchronous handler cannot outlive the coordinator lock.
            queue.recover(
                row["id"], row["token"], stopped=True,
                safe_to_retry=retry_key != "unsafe" and previous[1] == retry_key,
            )


@contextmanager
def _keep_lease(database: Path, job: dict):
    stopped = Event()

    def renew() -> None:
        try:
            if stopped.wait(LEASE_SECONDS / 3):
                return
            with Coordinator(str(database)) as connection:
                while connection.renew(job["id"], job["token"], LEASE_SECONDS):
                    if stopped.wait(LEASE_SECONDS / 3):
                        return
        except Exception:
            LOG.exception("Could not renew lease for %s", job["id"])

    heartbeat = Thread(target=renew, name="queue-lease", daemon=True)
    heartbeat.start()
    try:
        yield
    finally:
        stopped.set()
        heartbeat.join()


def drain(database: Path, handler_spec: str, *, retry_safe: bool = False) -> int:
    database = database.resolve()
    retry_key = sha256(handler_spec.encode("utf-8")).hexdigest() if retry_safe else "unsafe"
    worker = f"queue-lifecycle:v1:{retry_key}:{uuid4().hex}"
    with coordinator_lock(database), Coordinator(str(database)) as queue:
        handler = _load_handler(handler_spec)
        queue.recover_communication_queue()
        _recover_managed_jobs(queue, retry_key)
        active: set[Thread] = set()
        failures: SimpleQueue[BaseException] = SimpleQueue()
        changed = Event()

        def run_job(job: dict) -> None:
            try:
                with Coordinator(str(database)) as connection, _keep_lease(database, job):
                    try:
                        payload = json.loads(job["payload"])
                        if payload.get("kind") == "job_error_notification":
                            from .job_errors import notify_job_error

                            notify_job_error(connection, job, payload["failure"])
                        else:
                            handler(connection, job)
                    except RecoverableJobError as error:
                        if not connection.record_job_error(job["id"], job["token"], error, retry_safe=retry_safe):
                            raise RuntimeError(f"Could not record error for job {job['id']}") from error
                        LOG.warning("Job %s reported %s", job["id"], error.code)
                    stored = connection.get_job(job["id"])
                    if stored and stored["state"] == "running" and stored["token"] == job["token"]:
                        # Let the lease expire when the outcome is unknown.
                        raise RuntimeError(f"Handler did not settle job {job['id']}")
            except BaseException as exc:
                failures.put(exc)
            finally:
                changed.set()

        try:
            while failures.empty():
                changed.clear()
                active = {thread for thread in active if thread.is_alive()}
                job = queue.claim(worker, LEASE_SECONDS)
                if job is not None:
                    thread = Thread(target=run_job, args=(job,), name=f"queue-job-{job['id']}")
                    active.add(thread)
                    thread.start()
                elif active:
                    changed.wait(0.1)
                else:
                    break
        finally:
            for thread in active:
                thread.join()
        if not failures.empty():
            raise failures.get()
        queue.settle_communication_queue(managed=True)
        if artifact_root := os.environ.get("CODEX_WEB_AUDIT_ARTIFACTS"):
            from .web_audit.review_cache import import_idle_batch

            try:
                import_idle_batch(queue, artifact_root)
            except (OSError, sqlite3.Error):
                LOG.warning("Translation cache import deferred", exc_info=True)
    # Release the coordinator lock before waiting on an external channel.
    try:
        with Coordinator(str(database)) as queue:
            drain_pending(queue)
    except sqlite3.Error:
        LOG.warning("Notification delivery deferred")
    return 0


def wake(database: Path, handler_spec: str, *, retry_safe: bool = False) -> None:
    command = [
        sys.executable, "-m", "core.queue_lifecycle", "--database", str(database.resolve()),
        "--handler", handler_spec,
    ]
    if retry_safe:
        command.append("--retry-safe")
    command.append("drain")
    if os.name == "nt":
        options = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        options = {"start_new_session": True}
    log_path = database.resolve().with_name(database.name + ".coordinator.log")
    with log_path.open("ab") as log:
        subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **options
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--handler", required=True, help="Trusted synchronous module:function")
    parser.add_argument("--retry-safe", action="store_true", help="Handler is certified idempotent")
    actions = parser.add_subparsers(dest="command", required=True)
    actions.add_parser("drain", help="Process ready work and recover expired managed jobs")
    enqueue = actions.add_parser("enqueue", help="Commit a job, then start a detached coordinator")
    enqueue.add_argument("job", help="JSON object of Coordinator.enqueue arguments")
    args = parser.parse_args(argv)
    if args.command == "drain":
        return drain(args.database, args.handler, retry_safe=args.retry_safe)

    job = json.loads(args.job)
    if not isinstance(job, dict):
        parser.error("job must be a JSON object")
    with Coordinator(str(args.database.resolve())) as queue:
        identity = queue.enqueue(**job)
    print(identity, flush=True)
    try:
        wake(args.database, args.handler, retry_safe=args.retry_safe)
    except OSError as exc:
        print(f"Job {identity} was committed; starting coordinator failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
