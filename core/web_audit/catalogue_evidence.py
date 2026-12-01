"""Read pinned project evidence and compute catalogue observations locally."""

import csv
from decimal import Decimal, InvalidOperation
import hashlib
import io
import json
from pathlib import Path


def validate_bindings(bindings, applicable):
    if not isinstance(bindings, dict) or not bindings.keys() <= applicable.keys():
        raise ValueError("Unknown evidence criterion")
    for binding in bindings.values():
        if not isinstance(binding, dict) or not isinstance(binding.get("cases"), dict) or not binding["cases"]:
            raise ValueError("Evidence bindings require named cases")
        for spec in binding["cases"].values():
            if not isinstance(spec, dict) or spec.get("operation", "value") not in {"value", "decimal_total", "decimal", "csv_row"}:
                raise ValueError("Unknown evidence operation")
            if not isinstance(spec.get("file"), str) or not isinstance(spec.get("sha256"), str):
                raise ValueError("Evidence cases require a file and SHA-256")
            path = Path(spec["file"])
            if not path.parts or path.is_absolute() or path.drive or ".." in path.parts:
                raise ValueError("Evidence must be within the artifact root")


def _decimal(value):
    if isinstance(value, bool):
        raise ValueError("Boolean is not a decimal")
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("Non-finite decimal")
    return number


def _read(root, spec):
    path = (root / spec["file"]).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Evidence leaves the artifact root")
    with path.open("rb") as stream:
        raw = stream.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != spec["sha256"]:
        raise ValueError("Evidence is too large or does not match the pinned hash")
    body = raw.decode("utf-8-sig")
    operation = spec.get("operation", "value")
    if operation == "csv_row":
        reader = csv.DictReader(io.StringIO(body), delimiter=spec.get("delimiter", ","))
        fields, match = spec["fields"], spec["match"]
        if not fields or not match or not set(fields).union(match) <= set(reader.fieldnames or ()):
            raise ValueError("Missing CSV columns")
        rows = [row for row in reader if all(row.get(key) == value for key, value in match.items())]
        if len(rows) != 1 or any(rows[0].get(field) in ("", None) for field in fields):
            raise ValueError("CSV evidence must identify one complete row")
        return {field: rows[0][field] for field in fields}
    value = json.loads(body)
    for part in spec.get("path", ()):
        value = value[part]
    if operation == "decimal_total":
        if not isinstance(value, list) or not value:
            raise ValueError("Total needs itemized amounts")
        return format(sum(_decimal(row["amount"]) * _decimal(row["quantity"]) for row in value).normalize(), "f")
    if operation == "decimal":
        return format(_decimal(value).normalize(), "f")
    if value is None:
        raise ValueError("Missing observed value")
    return value


def read_observations(artifact_root, bindings):
    root = Path(artifact_root).resolve()
    observations = {}
    for criterion, binding in bindings.items():
        values, evidence, missing = {}, [], []
        for name, spec in binding["cases"].items():
            try:
                values[name] = _read(root, spec)
            except (OSError, ValueError, KeyError, TypeError, IndexError, InvalidOperation, csv.Error, RuntimeError):
                missing.append(name)
            else:
                evidence.append(f'{spec["file"]}#sha256={spec["sha256"]}')
        actual = next(iter(values.values())) if binding.get("scalar") is True and len(values) == 1 else values
        observations[criterion] = {"complete": not missing, "actual": actual, "evidence": evidence,
                                   "coverage": {"checked": list(values), "missing": missing}}
    return observations
