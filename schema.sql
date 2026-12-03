-- Signal Stack SQLite schema (generated from signalstack/db.py)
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
