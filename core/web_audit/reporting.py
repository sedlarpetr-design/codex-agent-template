"""Publish an optional Web Tester report after the selected jobs settle."""

from hashlib import sha256
import json
import re
import sqlite3
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

from core.communication import CommunicationEvent, configured_sender, deliver, project_name
from core.job_errors import RecoverableJobError


def enqueue_report(queue, run_id, jobs, *, setup_ref=None, capture_id=None, configuration_questions=(),
                   pending_scenarios=(), plan_id=None):
    identity = f"{run_id}-web-report"
    payload = {"kind": "web_report", "run_id": run_id, "jobs": jobs,
               "setup_ref": setup_ref, "capture_id": capture_id}
    if configuration_questions:
        payload["configuration_questions"] = configuration_questions
    if pending_scenarios:
        payload["pending_scenarios"] = pending_scenarios
    dependencies = [(ref, False) for ref in jobs.values()]
    if plan_id:
        dependencies.append((plan_id, True))
    try:
        queue.enqueue(id=identity, task=identity, role="koordinator", resource="verify_cpu", phase="finalize",
                      domain="web_tester", depends_on=dependencies, payload=payload)
    except sqlite3.IntegrityError:
        row = queue.get_job(identity)
        if not setup_ref or not row or json.loads(row["payload"]) != payload:
            raise
    return identity


def write_report(queue, job, payload, artifact_root, catalogue_results):
    outcomes = catalogue_results(queue, payload["jobs"])
    tests = {
        scenario: {"job_id": identity, **outcomes[scenario]}
        for scenario, identity in payload["jobs"].items()
    }
    report = {"run_id": payload["run_id"], "tests": tests}
    if payload.get("configuration_questions"):
        report["configuration_questions"] = payload["configuration_questions"]
    if payload.get("pending_scenarios"):
        report.update(status="configuration_required", pending_scenarios=payload["pending_scenarios"])
    if payload.get("setup_ref"):
        report["setup_ref"] = payload["setup_ref"]
    if payload.get("capture_id"):
        row = queue.get_job(payload["capture_id"])
        if row and row.get("artifact"):
            snapshot = json.loads(row["artifact"])
            capture = {"job_id": payload["capture_id"]}
            capture.update({key: snapshot[key] for key in ("snapshot_ref", "requested", "gaps") if key in snapshot})
            reused = [item for item in snapshot.get("artifacts", ()) if item["run_id"] != payload["run_id"]]
            if reused:
                capture["reused_artifacts"] = [
                    {key: item[key] for key in ("url", "profile", "kind", "run_id", "captured_at", "sha256")}
                    for item in reused
                ]
            report["capture"] = capture
    data = (json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    report_hash = sha256(data).hexdigest()
    directory = Path(artifact_root) / "reports" / sha256(job["id"].encode()).hexdigest() / report_hash
    path = directory / "report.json"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=directory, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(data)
                handle.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
    except OSError as error:
        return queue.record_job_error(
            job["id"], job["token"], RecoverableJobError("report_write_failed", severity="critical"),
            notify=False, artifact_status="report_write_failed", details={"reason": type(error).__name__},
        )
    return queue.finish(job["id"], job["token"], {
        "status": "report_saved", "path": str(path.relative_to(artifact_root)), "sha256": report_hash,
    }, verdict="SPLNĚNO")


def synthesize_saved_report(queue, report_job_id, artifact_root, generate):
    """Use the project's generator only after the Coordinator commits the report."""
    from core.synthesizer import deliverable_or_fallback

    job = queue.get_job(report_job_id)
    if not job or job["state"] != "done" or job["verdict"] != "SPLNĚNO":
        raise ValueError("Synthesis requires a saved Web Tester report")
    artifact = json.loads(job["artifact"])
    if artifact.get("status") != "report_saved":
        raise ValueError("Expected Web Tester report metadata")
    root = Path(artifact_root).resolve()
    path = (root / artifact["path"]).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Report path leaves the artifact root")
    data = path.read_bytes()
    if sha256(data).hexdigest() != artifact["sha256"]:
        raise ValueError("Report checksum mismatch")
    approved, gaps = [], []
    for scenario_id, outcome in json.loads(data)["tests"].items():
        if outcome["verdict"] == "SPLNĚNO":
            approved.append({"scenario_id": scenario_id, "verdict": outcome["verdict"],
                             "result": outcome["result"],
                             "evidence": [{"ref": f"report://sha256/{artifact['sha256']}#{scenario_id}"}]})
        else:
            gaps.append(f"{scenario_id}: {outcome.get('execution_status') or outcome['verdict'] or outcome['state']}")
    return deliverable_or_fallback(generate, approved, gaps)


def enqueue_notification(queue, run_id, stage, *, jobs=None, report_id=None, setup_id=None, failure_stage=None, capture_id=None):
    identity = f"{run_id}-web-notify-{stage}"
    refs = [report_id] if report_id else [*list((jobs or {}).values()), *([setup_id] if setup_id else [])]
    payload = {"kind": "web_notification", "run_id": run_id, "stage": stage,
               "jobs": jobs or {}, "report_id": report_id, "setup_id": setup_id, "communication_version": 1}
    if failure_stage is not None:
        payload["failure_stage"] = failure_stage
    if capture_id is not None:
        payload["capture_id"] = capture_id
        refs = list(dict.fromkeys([*refs, capture_id]))
    try:
        queue.enqueue(id=identity, task=identity, role="koordinator", resource="verify_cpu", phase="finalize",
                      domain="web_tester", depends_on=[(ref, False) for ref in refs], max_attempts=1,
                      payload=payload)
    except sqlite3.IntegrityError:
        row = queue.get_job(identity)
        stored = json.loads(row["payload"]) if row else {}
        if stored != payload and stored != {key: value for key, value in payload.items() if key != "communication_version"}:
            raise
    return identity


def notify_run(queue, job, payload, send=None):
    status, summary, path = "START", {}, None
    reason = "run_started"
    if payload["stage"] == "end":
        outcomes = [queue.get_job(ref) for ref in payload["jobs"].values()]
        incomplete = [
            row for row in outcomes
            if (row["state"] == "blocked" or row["verdict"] == "NEOVĚŘENO")
            and json.loads(row.get("artifact") or "{}").get("status") != "not_applicable"
        ]
        status = "INCOMPLETE" if incomplete else "DONE"
        reason = "incomplete_scenarios" if incomplete else "run_completed"
        summary["scenarios"] = len(outcomes)
        if payload.get("setup_id"):
            setup = queue.get_job(payload["setup_id"])
            details = json.loads(setup.get("artifact") or "{}")
            if setup["verdict"] != "SPLNĚNO":
                status = "ERROR"
                stage = payload.get("failure_stage", "setup")
                reason = "setup_or_mapping_failed"
                summary[stage] = f"{stage}_failed"
                summary.update({key: details[key] for key in ("reason", "error_count", "error_limit", "last_reason")
                                if key in details})
                summary.update(details.get("job_error", {}))
            elif details.get("status") == "configuration_required":
                status = "INCOMPLETE"
                reason = "configuration_required"
                summary.update(setup=reason, reason=reason)
        if payload.get("capture_id"):
            capture = queue.get_job(payload["capture_id"])
            if capture["verdict"] != "SPLNĚNO":
                status = "ERROR"
                reason = "capture_failed"
                summary["capture"] = reason
                details = json.loads(capture.get("artifact") or "{}")
                summary.update(details.get("job_error", {}))
        if payload["report_id"]:
            row = queue.get_job(payload["report_id"])
            report = json.loads(row["artifact"]) if row.get("artifact") else {}
            if row["state"] == "done" and row["verdict"] == "SPLNĚNO" and report.get("status") == "report_saved":
                path = report["path"]
            else:
                status = "ERROR"
                reason = "report_not_saved"
                summary["report"] = report.get("status", reason)
                summary.update(report.get("job_error", {}))
    public_details = {
        key: value for key, value in summary.items()
        if key in {"scenarios", "setup", "map", "capture", "report", "reason", "error_count", "error_limit",
                   "last_reason", "code", "severity", "job_id", "task_id", "role", "attempt", "max_attempts",
                   "terminal", "retry_exhausted"}
        and (type(value) in (bool, int) or isinstance(value, str) and re.fullmatch(r"[\w.-]{1,200}", value))
    }
    identity = job["id"]
    if not queue.db.execute("SELECT 1 FROM communication_event WHERE id=?", (identity,)).fetchone():
        kind = {"START": "run_started", "ERROR": "run_failed"}.get(status, "run_finished")
        queue.publish_communication(CommunicationEvent(
            identity, kind, time.time(), project_name("web_tester"), status, reason,
            "web_tester", run_id=payload["run_id"], links=(path,) if path else (),
            details=public_details or None,
        ), report_job_id=payload["report_id"] if kind == "run_finished" else None)
    sender = configured_sender if send is None else lambda event: send(event.run_id, status, summary, path)
    result = deliver(queue, identity, sender)
    sent = result["sent"]
    # Provider error messages can include a URL containing credentials.
    return queue.finish(job["id"], job["token"], {
        "status": status, "sent": sent, "reason": result.get("reason"), "summary": summary,
        "delivery_status": result["delivery_status"],
    }, verdict="SPLNĚNO" if sent else "NEOVĚŘENO")
