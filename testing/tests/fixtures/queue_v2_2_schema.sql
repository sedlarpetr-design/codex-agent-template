PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO config VALUES
    (1, '{"parallelism":1,"paused":false,"roles":{},"resources":{},"reserve_verify_cpu":false,"retries":{"substantive":2,"technical":2,"needs_evidence":1}}');
CREATE TABLE IF NOT EXISTS job (
    id TEXT PRIMARY KEY,
    task TEXT NOT NULL,
    role TEXT NOT NULL,
    resource TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('specialist','verify_cpu','verify_content','finalize')),
    parent_id TEXT REFERENCES job(id),
    children_closed INTEGER NOT NULL DEFAULT 1 CHECK (children_closed IN (0,1)),
    priority INTEGER NOT NULL DEFAULT 50,
    payload TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','running','done','blocked')),
    attempt INTEGER NOT NULL DEFAULT 0,
    same_attempt INTEGER NOT NULL DEFAULT 0 CHECK (same_attempt IN (0,1)),
    max_attempts INTEGER NOT NULL CHECK (max_attempts >= 1),
    token TEXT,
    lease_until REAL,
    worker TEXT,
    ready_at REAL NOT NULL DEFAULT 0,
    artifact TEXT,
    verdict TEXT,
    feedback TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS active_task_role
    ON job(task, role) WHERE state = 'running';
CREATE TABLE IF NOT EXISTS dependency (
    job_id TEXT NOT NULL REFERENCES job(id),
    predecessor TEXT NOT NULL REFERENCES job(id),
    needs_pass INTEGER NOT NULL CHECK (needs_pass IN (0,1)),
    PRIMARY KEY (job_id, predecessor),
    CHECK (job_id <> predecessor)
);
CREATE TABLE IF NOT EXISTS history (
    seq INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES job(id),
    attempt INTEGER NOT NULL,
    event TEXT NOT NULL,
    at REAL NOT NULL,
    details TEXT
);
CREATE TABLE IF NOT EXISTS evidence (
    task_id TEXT NOT NULL,
    ref TEXT NOT NULL,
    step_id TEXT NOT NULL REFERENCES job(id),
    attempt INTEGER NOT NULL,
    evidence_id TEXT NOT NULL,
    type TEXT NOT NULL,
    uri TEXT,
    excerpt TEXT,
    sha256 TEXT,
    PRIMARY KEY (task_id, ref)
);
CREATE VIEW IF NOT EXISTS v_evidence_overview AS
SELECT e.task_id, e.step_id, e.attempt, e.ref, e.type, e.evidence_id,
       j.verdict AS step_verdict, e.uri, substr(e.excerpt, 1, 80) AS excerpt_preview
FROM evidence e
LEFT JOIN job j ON j.task = e.task_id AND j.id = e.step_id AND j.attempt = e.attempt;
