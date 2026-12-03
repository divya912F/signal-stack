"""SQLite storage. One file, WAL mode, a connection per thread.

The schema is also exported to ``schema.sql`` at the repository root for review.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Iterable

from .config import settings

SCHEMA = r"""
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    domain TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'created',          -- created|researched|interviewed|stack_built|monitoring
    settings_json TEXT NOT NULL DEFAULT '{}',
    profile_snapshot_json TEXT,                      -- profile at the time the stack was last built (for context-change diff)
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS research_docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                              -- site|search|news
    url TEXT NOT NULL,
    title TEXT,
    text TEXT,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS profile_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    field TEXT NOT NULL,
    value TEXT NOT NULL,
    status TEXT NOT NULL,                            -- verified|assumed|founder
    source_url TEXT,
    evidence TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_facts_company ON profile_facts(company_id, field);

CREATE TABLE IF NOT EXISTS interview_qa (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    topic TEXT NOT NULL,
    question TEXT NOT NULL,
    rationale TEXT,
    answer TEXT,
    skipped INTEGER NOT NULL DEFAULT 0,
    is_followup INTEGER NOT NULL DEFAULT 0,
    parent_id INTEGER,
    created_at TEXT NOT NULL,
    answered_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS competitors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    url TEXT,
    domain TEXT,
    kind TEXT,                                       -- direct|substitute|adjacent
    description TEXT,
    positioning TEXT,                                -- homepage title + meta description at verification time
    reason TEXT,
    overlap INTEGER,
    origin TEXT,                                     -- search|founder|llm_suggested_verified|manual
    evidence_url TEXT,
    status TEXT NOT NULL DEFAULT 'approved',         -- approved|removed
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    category TEXT NOT NULL,                          -- customers|competitors|market|internal
    competitor_id INTEGER REFERENCES competitors(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    kind TEXT NOT NULL,                              -- rss|google_news|web|hn|reddit|appstore|upload
    query TEXT,
    reason TEXT,
    specific_score REAL,
    recent_score REAL,
    credible_score REAL,
    score REAL,
    recommended INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'proposed',         -- proposed|approved|removed|rejected
    origin TEXT NOT NULL DEFAULT 'discovered',       -- discovered|manual|audit|reassess|upload
    probe_json TEXT,
    health TEXT NOT NULL DEFAULT 'unknown',          -- ok|failing|dead|stale|blocked|unknown
    last_checked TEXT,
    last_http_status INTEGER,
    last_error TEXT,
    last_new_item_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    items_total INTEGER NOT NULL DEFAULT 0,
    items_relevant INTEGER NOT NULL DEFAULT 0,
    status_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_sources_company ON sources(company_id, status);

CREATE TABLE IF NOT EXISTS source_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    run_id INTEGER,
    checked_at TEXT NOT NULL,
    http_status INTEGER,
    ok INTEGER NOT NULL,
    items_seen INTEGER NOT NULL DEFAULT 0,
    items_new INTEGER NOT NULL DEFAULT 0,
    note TEXT
);

CREATE TABLE IF NOT EXISTS page_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    text TEXT,
    links_json TEXT,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER REFERENCES companies(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                              -- research|discovery|crawl|weekly|monthly_audit|reassess|ingest
    trigger TEXT NOT NULL DEFAULT 'manual',          -- manual|scheduled|cron
    status TEXT NOT NULL DEFAULT 'queued',           -- queued|running|success|partial|failed
    started_at TEXT,
    finished_at TEXT,
    progress TEXT,
    log TEXT NOT NULL DEFAULT '',
    error TEXT,
    stats_json TEXT,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    pid INTEGER,                                     -- process executing the run (for crash recovery)
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    source_id INTEGER REFERENCES sources(id) ON DELETE SET NULL,
    run_id INTEGER,
    category TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'new',                -- new|changed|internal
    url TEXT NOT NULL,
    title TEXT,
    publisher TEXT,
    publisher_domain TEXT,                           -- original publisher's domain (news aggregators)
    published_at TEXT,
    discovered_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    canonical_id INTEGER,                            -- set when this record duplicates another
    snippet TEXT,
    text TEXT,
    triage_json TEXT,
    analysed INTEGER NOT NULL DEFAULT 0,
    UNIQUE(company_id, content_hash)
);
CREATE INDEX IF NOT EXISTS ix_records_company ON records(company_id, discovered_at);

CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    record_id INTEGER REFERENCES records(id) ON DELETE SET NULL,
    related_record_ids TEXT,                         -- JSON list (themes span many records)
    run_id INTEGER,
    category TEXT NOT NULL,
    competitor_id INTEGER,
    competitor_name TEXT,
    headline TEXT NOT NULL,
    what_happened TEXT NOT NULL,                     -- FACTS ONLY (from the source)
    event_date TEXT,
    evidence_json TEXT,                              -- [{quote, record_id, verified}]
    interpretation TEXT,                             -- OUR ANALYSIS (why it matters)
    business_area TEXT,
    signal_type TEXT,                                -- opportunity|threat|neutral
    suggested_action TEXT,
    relevance REAL, impact REAL, urgency REAL,
    source_credibility REAL, evidence_strength REAL, recency REAL, novelty REAL,
    score REAL,
    score_explanation TEXT,
    verification TEXT,
    is_theme INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_signals_company ON signals(company_id, created_at);

CREATE TABLE IF NOT EXISTS briefs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    run_id INTEGER,
    period_start TEXT, period_end TEXT,
    title TEXT,
    markdown TEXT,
    html TEXT,
    data_json TEXT,
    validation_json TEXT,
    status TEXT NOT NULL DEFAULT 'ready',            -- ready|delivered
    delivered_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    brief_id INTEGER NOT NULL REFERENCES briefs(id) ON DELETE CASCADE,
    company_id INTEGER NOT NULL,
    priority INTEGER,
    action TEXT NOT NULL,
    reason TEXT,
    owner TEXT,
    signal_ids TEXT,
    status TEXT NOT NULL DEFAULT 'open',             -- open|in_progress|done|dismissed
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    filetype TEXT,
    label TEXT,
    is_sample INTEGER NOT NULL DEFAULT 0,
    text_chars INTEGER,
    status TEXT NOT NULL DEFAULT 'uploaded',
    note TEXT,
    uploaded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    run_id INTEGER,
    kind TEXT NOT NULL DEFAULT 'monthly',            -- monthly|reassess
    summary TEXT,
    report_json TEXT,
    markdown TEXT,
    applied INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                              -- weekly_brief|monitor|monthly_audit
    enabled INTEGER NOT NULL DEFAULT 1,
    next_run_at TEXT,
    last_run_at TEXT,
    last_status TEXT,
    UNIQUE(company_id, kind)
);

CREATE TABLE IF NOT EXISTS llm_cache (
    key TEXT PRIMARY KEY,
    response TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_usage (
    day TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    prompt_chars INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(day, provider, model)
);
"""

_local = threading.local()


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    path = str(settings.db_path)
    if conn is not None and getattr(_local, "path", None) == path:
        return conn
    settings.ensure_dirs()
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    _local.conn = conn
    _local.path = path
    return conn


def close() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


# Columns added after the first release: (table, column, type). Applied to existing databases on start-up.
MIGRATIONS = [("runs", "pid", "INTEGER"), ("records", "publisher_domain", "TEXT"), ("competitors", "positioning", "TEXT")]


def init_db() -> None:
    conn = connect()
    conn.executescript(SCHEMA)
    for table, col, typ in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    conn.commit()


def _pid_alive(pid: int) -> bool:
    import os
    if os.name == "nt":  # os.kill(pid, 0) would terminate the process on Windows
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def recover_interrupted_runs() -> int:
    """Runs left 'queued'/'running' by a process that no longer exists (crash, restart, host sleep) are marked
    failed; otherwise they would block new runs for that company forever. A run carrying our own pid at start-up
    belongs to a previous incarnation (e.g. PID 1 in a restarted container)."""
    import os
    n = 0
    for r in q("SELECT id, pid FROM runs WHERE status IN ('queued','running')"):
        alive = bool(r["pid"]) and r["pid"] != os.getpid() and _pid_alive(r["pid"])
        if not alive:
            ex("UPDATE runs SET status='failed', finished_at=?, error=?, progress=?, log = log || ? WHERE id=?",
               [now_iso(), "Interrupted: the process running it stopped (restart, crash or host sleep).",
                "Interrupted by restart", "ERROR: interrupted — the app stopped while this run was in progress\n", r["id"]])
            n += 1
    return n


def q(sql: str, params: Iterable[Any] = ()) -> list[dict]:
    cur = connect().execute(sql, tuple(params))
    return [dict(r) for r in cur.fetchall()]


def q1(sql: str, params: Iterable[Any] = ()) -> dict | None:
    cur = connect().execute(sql, tuple(params))
    r = cur.fetchone()
    return dict(r) if r else None


_write_lock = threading.RLock()


def ex(sql: str, params: Iterable[Any] = ()) -> int:
    """Execute a write; returns lastrowid."""
    with _write_lock:
        conn = connect()
        cur = conn.execute(sql, tuple(params))
        conn.commit()
        return cur.lastrowid


def insert(table: str, row: dict) -> int:
    cols = ", ".join(row.keys())
    ph = ", ".join("?" for _ in row)
    return ex(f"INSERT INTO {table} ({cols}) VALUES ({ph})", list(row.values()))


def insert_ignore(table: str, row: dict) -> int | None:
    cols = ", ".join(row.keys())
    ph = ", ".join("?" for _ in row)
    with _write_lock:
        conn = connect()
        cur = conn.execute(f"INSERT OR IGNORE INTO {table} ({cols}) VALUES ({ph})", list(row.values()))
        conn.commit()
        return cur.lastrowid if cur.rowcount else None


def update(table: str, row_id: int, values: dict) -> None:
    if not values:
        return
    sets = ", ".join(f"{k}=?" for k in values)
    ex(f"UPDATE {table} SET {sets} WHERE id=?", [*values.values(), row_id])


def jload(s: str | None, default: Any = None) -> Any:
    if not s:
        return default
    try:
        return json.loads(s)
    except Exception:
        return default


def jdump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)
