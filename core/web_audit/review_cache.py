"""Versioned translation cache and bounded idle import of JSON records."""

from contextlib import closing
from itertools import islice
import json
from os import scandir
from pathlib import Path
import re
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS review_version (
    cache_key TEXT PRIMARY KEY,
    comparison_key TEXT,
    source_sha256 TEXT,
    target_sha256 TEXT,
    snapshot_ref TEXT NOT NULL,
    job_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    record_json TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS review_version_comparison ON review_version(comparison_key, imported_at);
"""


def _database(spool):
    return spool.parent / "language-review-cache.sqlite"


def read_cached_record(path):
    database = _database(path.parent).resolve()
    if database.is_file():
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.02)) as db:
                row = db.execute("SELECT record_json FROM review_version WHERE cache_key=?", (path.stem,)).fetchone()
                if row:
                    return json.loads(row[0])
        except (sqlite3.Error, ValueError):
            pass
    return json.loads(path.read_text(encoding="utf-8"))


def _records(spool, limit):
    if not spool.is_dir():
        return
    with scandir(spool) as entries:
        paths = [Path(entry.path) for entry in islice(
            (entry for entry in entries if entry.name.endswith(".json") and entry.is_file()), limit,
        )]
    for path in paths:
        if not re.fullmatch(r"[a-f0-9]{64}", path.stem):
            continue
        try:
            raw = path.read_text(encoding="utf-8")
            value = json.loads(raw)
            if value["key"] != path.stem or value["result"]["verdict"] not in {"SPLNĚNO", "NESPLNĚNO"}:
                continue
            if not all(isinstance(value[k], str) and value[k] for k in ("snapshot_ref", "job_id", "item_id")):
                continue
            if not isinstance(value["result"]["reason"], str):
                continue
            detail = value.get("detail", {})
            yield path, raw, (path.stem, detail.get("comparison_key"), detail.get("source_sha256"),
                              detail.get("target_sha256"), value["snapshot_ref"], value["job_id"],
                              value["item_id"], raw)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue


def import_idle_batch(queue, artifact_root, *, limit=128):
    """Call under the coordinator lock, after workers have stopped."""
    if type(limit) is not int or limit < 1:
        raise ValueError("Cache import batch limit must be positive")
    if queue.db.execute("SELECT 1 FROM job WHERE state IN ('running','pending') LIMIT 1").fetchone():
        return 0
    spool = Path(artifact_root).resolve() / "language-review-cache"
    batch = list(_records(spool, limit))
    if not batch:
        return 0
    with closing(sqlite3.connect(_database(spool), timeout=0.1)) as db:
        db.executescript(SCHEMA)
        with db:
            db.executemany(
                """INSERT INTO review_version(cache_key,comparison_key,source_sha256,target_sha256,
                   snapshot_ref,job_id,item_id,record_json) VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(cache_key) DO NOTHING""",
                (row for _, _, row in batch),
            )
    for path, raw, _ in batch:
        try:
            if path.read_text(encoding="utf-8") == raw:
                path.unlink()
        except OSError:
            pass
    return len(batch)


def main():
    from argparse import ArgumentParser

    from core.coordinator import Coordinator
    from core.queue_lifecycle import coordinator_lock

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--queue-db", type=Path, required=True)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=128)
    args = parser.parse_args()
    database = args.queue_db.resolve()
    if not database.is_file():
        parser.error("Use an existing queue database")
    with coordinator_lock(database), Coordinator(str(database)) as queue:
        print(import_idle_batch(queue, args.artifacts, limit=args.limit))


if __name__ == "__main__":
    main()
