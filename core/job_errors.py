"""Errors that agent handlers can report to the shared queue."""

import re


class RecoverableJobError(Exception):
    """Stop one job with a stable diagnostic code and an optional safe retry."""

    def __init__(self, code: str, *, retryable: bool = False, severity: str = "warning"):
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            raise ValueError("Expected a stable, lowercase job error code")
        if type(retryable) is not bool or severity not in {"warning", "critical"}:
            raise ValueError("Invalid job error classification")
        super().__init__(code)
        self.code = code
        self.severity = severity
        self.retryable = retryable and severity != "critical"


def failure_event(identity, failure, domain, run_id=None):
    import time

    from .communication import CommunicationEvent, project_name

    return CommunicationEvent(
        identity, "job_failed", time.time(), project_name(domain), "ERROR", failure["code"],
        failure["role"], run_id=run_id, task_id=failure["task_id"], job_id=failure["job_id"], details=failure,
    )


def notify_job_error(queue, job, failure):
    """Process a pending failure notification, including jobs from older databases."""
    from .communication import deliver

    if not queue.db.execute("SELECT 1 FROM communication_event WHERE id=?", (job["id"],)).fetchone():
        queue.publish_communication(failure_event(job["id"], failure, job["domain"]))
    result = deliver(queue, job["id"])
    return queue.finish(job["id"], job["token"], {
        "status": "job_error_notification", "delivery_status": result["delivery_status"],
        "sent": result["sent"], "reason": result["reason"], "job_id": failure["job_id"],
    }, verdict="SPLNĚNO" if result["sent"] else "NEOVĚŘENO")
