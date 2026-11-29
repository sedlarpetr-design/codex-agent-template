"""Default read-only handler for the shared queue lifecycle."""

import os
from pathlib import Path

from .transport import browser_collect, http_collect
from .workflow import handle_job


def collect(scope, url, profile, kinds):
    browser_needed = profile != "default" or bool({"rendered_dom", "screenshot"} & set(kinds))
    if not browser_needed:
        return http_collect(scope, url, kinds)
    profiles = scope.get("browser_profiles", {})
    if profile != "default" and profile not in profiles:
        raise ValueError("Capture requested an unknown browser profile")
    options = profiles.get(profile, {})
    captured = {}
    browser_kinds = set(kinds) - {"file"}
    if browser_kinds:
        captured.update(browser_collect(
            scope, url, browser_kinds, engine=options.get("engine", "chromium"),
            viewport=options.get("viewport"),
        ))
    if "file" in kinds:
        captured.update(http_collect(scope, url, {"file"}))
    return captured


def handle(queue, job):
    artifact_root = os.environ.get("CODEX_WEB_AUDIT_ARTIFACTS")
    if not artifact_root:
        raise ValueError("Set CODEX_WEB_AUDIT_ARTIFACTS to the audit artifact directory")
    return handle_job(queue, job, artifact_root=Path(artifact_root), collect=collect)
