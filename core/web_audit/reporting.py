"""Publish an optional Web Tester report after the selected jobs settle."""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


def enqueue_report(queue, run_id, jobs):
    identity = f"{run_id}-web-report"
    queue.enqueue(
        id=identity, task=identity, role="koordinator", resource="verify_cpu", phase="finalize",
        domain="web_tester", depends_on=[(ref, False) for ref in jobs.values()],
        payload={"kind": "web_report", "run_id": run_id, "jobs": jobs},
    )
    return identity


def write_report(queue, job, payload, artifact_root, catalogue_results):
    outcomes = catalogue_results(queue, payload["jobs"])
    tests = {
        scenario: {"job_id": identity, **outcomes[scenario]}
        for scenario, identity in payload["jobs"].items()
    }
    report = {"run_id": payload["run_id"], "tests": tests}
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
        return queue.finish(job["id"], job["token"], {
            "status": "report_write_failed", "reason": type(error).__name__,
        }, verdict="NEOVĚŘENO")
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
            gaps.append(f"{scenario_id}: {outcome['verdict'] or outcome['state']}")
    return deliverable_or_fallback(generate, approved, gaps)
