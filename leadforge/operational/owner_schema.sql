-- Only for a new empty owner database, before inserting the first control row.
-- A manual history review belongs to one launch. It is never an IMAP reconciliation.
CREATE TEMP TABLE require_empty (rows INTEGER CHECK (rows = 0));
INSERT INTO require_empty SELECT count(*) FROM control;
DROP TABLE require_empty;
DROP TABLE control;
DROP TABLE launch_authorizations;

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
