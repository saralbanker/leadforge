-- LeadForge V2 Lean Operational Schema (CMP-36 / P2-3)
-- Enforces single-owner boundaries: truth_ledger owns kill-switch, launches,
-- attempts, sends, events, and permanent DNC; SQLite tables for those categories
-- are strictly read-only mirrors populated by reconstruct_db_from_truth.py.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS businesses (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    website_domain TEXT NOT NULL DEFAULT '',
    display_phone TEXT NOT NULL DEFAULT '',
    contact_email TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    area TEXT NOT NULL DEFAULT '',
    categories TEXT NOT NULL DEFAULT '',
    rating REAL,
    review_count INTEGER,
    source_url TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT 'legacy_extract',
    discovered_at_utc TEXT NOT NULL DEFAULT '',
    extractor_version TEXT NOT NULL DEFAULT 'leadforge-v2.0',
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_v2_businesses_norm_name ON businesses(normalized_name);
CREATE INDEX IF NOT EXISTS idx_v2_businesses_domain ON businesses(website_domain);
CREATE INDEX IF NOT EXISTS idx_v2_businesses_email ON businesses(contact_email);

CREATE TABLE IF NOT EXISTS contacts (
    id TEXT PRIMARY KEY,
    business_id TEXT NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    email TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    contact_type TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT '',
    discovered_at_utc TEXT NOT NULL DEFAULT '',
    extractor_version TEXT NOT NULL DEFAULT 'leadforge-v2.0',
    created_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_v2_contacts_biz ON contacts(business_id);
CREATE INDEX IF NOT EXISTS idx_v2_contacts_email ON contacts(email);

CREATE TABLE IF NOT EXISTS discovery_runs (
    id TEXT PRIMARY KEY,
    query TEXT NOT NULL,
    city TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    extractor_version TEXT NOT NULL DEFAULT 'leadforge-v2.0',
    started_at_utc TEXT NOT NULL,
    finished_at_utc TEXT NOT NULL DEFAULT '',
    rows_discovered INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS validation_checks (
    id TEXT PRIMARY KEY,
    business_id TEXT REFERENCES businesses(id) ON DELETE CASCADE,
    contact_email TEXT NOT NULL,
    domain TEXT NOT NULL,
    domain_mx_status TEXT NOT NULL,
    mx_records_json TEXT NOT NULL DEFAULT '[]',
    mailbox_status TEXT NOT NULL,
    role_category TEXT NOT NULL DEFAULT '',
    is_freemail INTEGER NOT NULL DEFAULT 0,
    checked_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_v2_validation_email ON validation_checks(contact_email);

CREATE TABLE IF NOT EXISTS cohorts (
    cohort_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'FROZEN',
    sender TEXT NOT NULL DEFAULT '',
    tz TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    window_start TEXT NOT NULL DEFAULT '',
    window_end TEXT NOT NULL DEFAULT '',
    t1_per_day INTEGER NOT NULL DEFAULT 5,
    total_per_day INTEGER NOT NULL DEFAULT 10,
    list_sha256 TEXT NOT NULL DEFAULT '',
    imported_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cohort_members (
    id TEXT PRIMARY KEY,
    cohort_id TEXT NOT NULL REFERENCES cohorts(cohort_id) ON DELETE CASCADE,
    business_id TEXT NOT NULL,
    company TEXT NOT NULL,
    product TEXT NOT NULL DEFAULT '',
    area TEXT NOT NULL DEFAULT '',
    greeting TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL,
    contact_type TEXT NOT NULL DEFAULT '',
    email_provenance_url TEXT NOT NULL DEFAULT '',
    observation TEXT NOT NULL DEFAULT '',
    observation_url TEXT NOT NULL DEFAULT '',
    export_flag INTEGER NOT NULL DEFAULT 0,
    prior_contacted INTEGER NOT NULL DEFAULT 0,
    UNIQUE(cohort_id, business_id)
);

-- Read-only mirror of truth attempts.csv
CREATE TABLE IF NOT EXISTS dispatch_attempts (
    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id TEXT NOT NULL,
    ts_utc TEXT NOT NULL,
    cohort TEXT NOT NULL,
    business_id TEXT NOT NULL,
    recipient TEXT NOT NULL,
    step TEXT NOT NULL,
    status TEXT NOT NULL,
    message_id TEXT NOT NULL DEFAULT '',
    error_class TEXT NOT NULL DEFAULT '',
    error_detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_v2_attempts_id ON dispatch_attempts(attempt_id);
CREATE INDEX IF NOT EXISTS idx_v2_attempts_rcpt ON dispatch_attempts(recipient);

-- Read-only mirror of truth sends.csv
CREATE TABLE IF NOT EXISTS dispatch_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    cohort TEXT NOT NULL,
    business_id TEXT NOT NULL,
    recipient TEXT NOT NULL,
    step TEXT NOT NULL,
    message_id TEXT NOT NULL,
    in_reply_to TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    template_sha256 TEXT NOT NULL DEFAULT '',
    body_sha256 TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_v2_sends_rcpt ON dispatch_sends(recipient);
CREATE INDEX IF NOT EXISTS idx_v2_sends_biz ON dispatch_sends(business_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_v2_sends_msgid ON dispatch_sends(message_id) WHERE message_id != '';

-- Read-only mirror of truth events.csv
CREATE TABLE IF NOT EXISTS mailbox_events (
    event_id TEXT PRIMARY KEY,
    ts_utc TEXT NOT NULL,
    event_type TEXT NOT NULL,
    business_id TEXT NOT NULL DEFAULT '',
    recipient TEXT NOT NULL DEFAULT '',
    matched_message_id TEXT NOT NULL DEFAULT '',
    matched_by TEXT NOT NULL DEFAULT '',
    dsn_action TEXT NOT NULL DEFAULT '',
    dsn_status TEXT NOT NULL DEFAULT '',
    from_addr TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);

-- Read-only mirror of permanent DNC suppressions (strictly separate from prior_contacts)
CREATE TABLE IF NOT EXISTS permanent_suppressions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('email', 'domain')),
    value TEXT NOT NULL,
    classification TEXT NOT NULL CHECK(classification IN (
        'UNSUBSCRIBE',
        'NEGATIVE_REPLY',
        'HARD_BOUNCE_5XX',
        'INVALID_DOMAIN',
        'FABRICATED_ADDRESS',
        'MANUAL_DNC',
        'PRE_POSITIVE'
    )),
    raw_reason TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    added_utc TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    UNIQUE(kind, value, classification)
);

CREATE INDEX IF NOT EXISTS idx_v2_perm_supp_val ON permanent_suppressions(kind, value);

-- Read-only mirror of prior contacts (blocks duplicate T1 without UNSUBSCRIBE classification)
CREATE TABLE IF NOT EXISTS prior_contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL DEFAULT '',
    recipient TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT '',
    cohort TEXT NOT NULL DEFAULT '',
    last_step TEXT NOT NULL DEFAULT '1',
    last_ts_utc TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    blocks_t1 INTEGER NOT NULL DEFAULT 1,
    UNIQUE(recipient, cohort, last_step)
);

CREATE INDEX IF NOT EXISTS idx_v2_prior_rcpt ON prior_contacts(recipient);
CREATE INDEX IF NOT EXISTS idx_v2_prior_biz ON prior_contacts(business_id);

-- Non-secret operational settings only (secrets prohibited at schema boundary)
CREATE TABLE IF NOT EXISTS operational_settings (
    key TEXT PRIMARY KEY CHECK(
        lower(key) NOT LIKE 'smtp.%'
        AND lower(key) NOT LIKE '%password%'
        AND lower(key) NOT LIKE '%secret%'
        AND lower(key) NOT LIKE '%token%'
    ),
    value TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sil_geo_cache (
    id TEXT PRIMARY KEY,
    city TEXT NOT NULL,
    place_name TEXT NOT NULL,
    place_type TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
