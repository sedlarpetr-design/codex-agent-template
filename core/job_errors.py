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


def notify_job_error(queue, job, failure):
    """Deliver one queued terminal failure through the configured channels."""
    from notifier import send_run_notification

    result = send_run_notification(failure["task_id"], "ERROR", failure)
    sent = result.get("sent") is True
    reason = result.get("reason")
    status = "sent" if sent else "disabled" if reason == "disabled" else "failed"
    return queue.finish(job["id"], job["token"], {
        "status": "job_error_notification", "delivery_status": status,
        "sent": sent, "reason": reason, "job_id": failure["job_id"],
    }, verdict="SPLNĚNO" if sent else "NEOVĚŘENO")
