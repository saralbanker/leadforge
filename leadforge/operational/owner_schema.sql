-- Only for a new empty owner database, before inserting the first control row.
-- A manual history review belongs to one launch. It is never an IMAP reconciliation.
CREATE TEMP TABLE require_empty (rows INTEGER CHECK (rows = 0));
INSERT INTO require_empty SELECT count(*) FROM control;
DROP TABLE require_empty;
PRAGMA user_version = 3;
DROP TABLE control;
DROP TABLE launch_authorizations;

CREATE TABLE control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL CHECK (mode = 'owner'),
    stopped INTEGER NOT NULL CHECK (stopped IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    launch_epoch INTEGER NOT NULL DEFAULT 0 CHECK (launch_epoch >= 0),
    invalidated_through INTEGER NOT NULL,
    daily_cap INTEGER NOT NULL CHECK (daily_cap BETWEEN 1 AND 20),
    pacing_seconds INTEGER NOT NULL CHECK (pacing_seconds >= 120),
    last_armed_at INTEGER,
    last_pacing_seconds INTEGER,
    current_reconciliation TEXT CHECK (current_reconciliation IS NULL)
) STRICT;

CREATE TABLE launch_authorizations (
    id TEXT PRIMARY KEY,
    campaign TEXT NOT NULL,
    step INTEGER NOT NULL,
    batch TEXT NOT NULL UNIQUE,
    batch_cap INTEGER NOT NULL CHECK (batch_cap > 0),
    daily_cap INTEGER NOT NULL CHECK (daily_cap > 0),
    issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL CHECK (expires_at > issued_at),
    start_minute INTEGER NOT NULL CHECK (start_minute BETWEEN 0 AND 1439),
    end_minute INTEGER NOT NULL CHECK (end_minute BETWEEN 1 AND 1440 AND end_minute > start_minute),
    launch_epoch INTEGER NOT NULL,
    owner_review TEXT NOT NULL CHECK (length(trim(owner_review)) > 0),
    approval TEXT NOT NULL,
    revision INTEGER NOT NULL UNIQUE REFERENCES operational_events(revision) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (campaign, step) REFERENCES campaign_steps(campaign, step)
) STRICT;
