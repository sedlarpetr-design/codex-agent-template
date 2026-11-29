PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS config (
    id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL
);
INSERT OR IGNORE INTO config VALUES (1, '{"parallelism":1}');
CREATE TABLE IF NOT EXISTS job (
    id TEXT PRIMARY KEY, task TEXT NOT NULL, role TEXT NOT NULL,
    resource TEXT NOT NULL, phase TEXT NOT NULL,
    parent_id TEXT REFERENCES job(id), children_closed INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 50, payload TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3 CHECK(max_attempts >= 1),
    token TEXT, deadline REAL, worker TEXT, ready_at REAL NOT NULL DEFAULT 0,
    artifact TEXT, verdict TEXT, feedback TEXT,
    CHECK(state IN ('pending','running','done','blocked')),
    CHECK(phase IN ('specialist','verify_cpu','verify_content','finalize'))
);
CREATE TABLE IF NOT EXISTS evidence (
    task_id TEXT NOT NULL, ref TEXT NOT NULL, step_id TEXT NOT NULL REFERENCES job(id),
    attempt INTEGER NOT NULL, evidence_id TEXT NOT NULL, type TEXT NOT NULL,
    uri TEXT, excerpt TEXT, sha256 TEXT, PRIMARY KEY (task_id, ref)
);
CREATE UNIQUE INDEX IF NOT EXISTS active_task_role ON job(task, role) WHERE state='running';
CREATE TABLE IF NOT EXISTS dependency (
    job_id TEXT NOT NULL REFERENCES job(id), predecessor TEXT NOT NULL REFERENCES job(id),
    needs_pass INTEGER NOT NULL CHECK(needs_pass IN (0,1)), PRIMARY KEY(job_id,predecessor)
);
CREATE TABLE IF NOT EXISTS history (
    seq INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES job(id),
    attempt INTEGER NOT NULL, event TEXT NOT NULL, at REAL NOT NULL, details TEXT
);
