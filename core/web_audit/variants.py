"""Versioned web variant settings and evidence from the shared queue."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from stat import S_IMODE
from tempfile import NamedTemporaryFile

import yaml

from .capture import read_blob
from .preflight import _variant_questions, validate_confirmed_variants


DIMENSIONS = ("languages", "currencies")


class ConfirmationChanged(ValueError):
    """Another operator saved after this form was opened."""


def read_confirmation_file(path, site_id, environment):
    scope = {"site_id": site_id, "environment": environment}
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return {"scope": scope, "preflight": {"confirmed_variants": {}}, "history": []}, "0"
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as error:
        raise ValueError("Invalid variant configuration YAML") from error
    if (not isinstance(data, dict) or data.get("scope") != scope
            or not isinstance(data.get("preflight"), dict) or not isinstance(data.get("history"), list)):
        raise ValueError("Variant configuration must match the project and environment")
    validate_confirmed_variants(data["preflight"].get("confirmed_variants"))
    return data, sha256(raw).hexdigest()


def profile_with_confirmations(scope, profile, path):
    config = profile.get("preflight")
    if path is None or not isinstance(config, dict):
        return profile
    data, _ = read_confirmation_file(path, scope.get("site_id"), scope.get("environment"))
    saved = data["preflight"]["confirmed_variants"]
    if not saved:
        return profile
    confirmed = config.get("confirmed_variants", {})
    validate_confirmed_variants(confirmed)
    return {**profile, "preflight": {**config, "confirmed_variants": {**confirmed, **saved}}}


def confirmation_conflicts(source, values):
    variants = deepcopy(source["site_variants"])
    for variant in variants.values():
        # Older artifacts preserve only the effective state after a manual confirmation.
        fallback = "unknown" if variant.get("source") == "manual" else variant["state"]
        variant["state"] = variant.get("detected_state", fallback)
    return {question["field"].rsplit(".", 1)[-1] for question in _variant_questions(variants, values)
            if question["reason"] == "confirmation_conflict"}


def save_confirmation(queue, path, source, kind, codes, operator, revision):
    validate_confirmed_variants({kind: codes})
    values = sorted({code.lower() if kind == "languages" else code for code in codes})
    if confirmation_conflicts(source, {kind: values}):
        raise ValueError("Seznam je v rozporu s nálezem nebo očekáváním zdrojového běhu.")
    if kind == "currencies" and source["configured_features"].get("commerce") is False:
        raise ValueError("Tento běh má měnové scénáře vypnuté.")
    path = Path(path)
    # Instances sharing the Web Tester queue serialize file updates. Replace the
    # file atomically so the confirmation and its audit entry always travel together.
    with queue._transaction():
        data, current_revision = read_confirmation_file(path, *source["scope"])
        if current_revision != revision:
            raise ConfirmationChanged("Profil se mezitím změnil. Zkontrolujte aktuální hodnoty a potvrďte znovu.")
        saved = data["preflight"]["confirmed_variants"]
        if saved.get(kind) == values:
            return
        previous = saved.get(kind, source["profile_confirmed"].get(kind, []))
        saved[kind] = values
        data["history"].append({"dimension": kind, "codes": values, "previous_codes": previous,
                                "operator": operator, "run_id": source["run_id"], "evidence_ref": source["evidence_ref"],
                                "confirmed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        path.parent.mkdir(parents=True, exist_ok=True)
        mode = S_IMODE(path.stat().st_mode) if current_revision != "0" else None
        with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as handle:
            temporary = Path(handle.name)
            try:
                yaml.safe_dump(data, handle, allow_unicode=True, sort_keys=False)
                handle.flush()
                os.fsync(handle.fileno())
                handle.close()
                if mode is not None:
                    temporary.chmod(mode)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)


def _read_archive(path):
    connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    return closing(connection)


def recent_runs(queue, archive, site_id, environment):
    query = """
        SELECT json_extract(s.payload, '$.scope.run_id') AS run_id, s.updated_at
        FROM job s LEFT JOIN job m ON m.id = json_extract(s.payload, '$.scope.run_id') || '-web-map'
        WHERE s.domain='web_tester' AND s.state='done'
          AND json_extract(s.payload, '$.kind')='web_setup'
          AND json_extract(s.payload, '$.scope.site_id')=?
          AND json_extract(s.payload, '$.scope.environment')=?
          AND (m.state='done' OR json_extract(s.artifact, '$.setup_ref') IS NOT NULL)
        ORDER BY s.updated_at DESC LIMIT 20
    """
    rows = list(queue.db.execute(query, (site_id, environment)))
    if archive:
        with _read_archive(archive) as connection:
            rows.extend(connection.execute(query, (site_id, environment)))
    ordered = sorted(rows, key=lambda row: row["updated_at"], reverse=True)
    return list(dict.fromkeys(row["run_id"] for row in ordered))[:20]


def _run_record(connection, root, site_id, environment, run_id):
    setup = connection.execute(
        "SELECT artifact, payload FROM job WHERE id=? AND domain='web_tester' AND state='done'",
        (f"{run_id}-web-setup",),
    ).fetchone()
    if not setup:
        return None
    payload = json.loads(setup["payload"])
    scope = payload.get("scope", {})
    if (payload.get("kind") != "web_setup"
            or (scope.get("site_id"), scope.get("environment"), scope.get("run_id")) != (site_id, environment, run_id)):
        return None
    mapped = connection.execute(
        "SELECT artifact FROM job WHERE id=? AND domain='web_tester' AND state='done'",
        (f"{run_id}-web-map",),
    ).fetchone()
    original = json.loads(setup["artifact"])
    if mapped:
        artifact = json.loads(mapped["artifact"])
        if not original.get("configuration_ref") or artifact.get("configuration_ref") != original["configuration_ref"]:
            return None
        evidence_ref = artifact["observed_map_ref"]
    elif original.get("setup_ref"):
        evidence_ref = original["setup_ref"]
    else:
        return None
    evidence = json.loads(read_blob(root, evidence_ref))
    if evidence.get("run_id") != run_id or not all(kind in evidence.get("site_variants", {}) for kind in DIMENSIONS):
        return None
    return {"scope": (site_id, environment), "run_id": run_id, "evidence_ref": evidence_ref,
            "site_variants": evidence["site_variants"], "configured_features": evidence.get("configured_features", {}),
            "configuration_questions": evidence.get("configuration_questions", []),
            "profile_confirmed": payload["profile"]["preflight"].get("confirmed_variants", {})}


def read_variant_run(queue, root, archive, site_id, environment, run_id):
    source = _run_record(queue.db, root, site_id, environment, run_id)
    if source or not archive:
        return source
    with _read_archive(archive) as connection:
        return _run_record(connection, root, site_id, environment, run_id)
