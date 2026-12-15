-- Apply after v2_001 to a new, empty database. The legacy mirror is preserved in place.
PRAGMA application_id = 1279676240;
PRAGMA user_version = 2;

CREATE TABLE control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL CHECK (mode IN ('candidate', 'sandbox')),
    stopped INTEGER NOT NULL CHECK (stopped IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    launch_epoch INTEGER NOT NULL DEFAULT 0 CHECK (launch_epoch >= 0),
    invalidated_through INTEGER NOT NULL,
    daily_cap INTEGER CHECK (daily_cap > 0),
    pacing_seconds INTEGER CHECK (pacing_seconds > 0),
    last_armed_at INTEGER,
    last_pacing_seconds INTEGER,
    current_reconciliation TEXT REFERENCES reconciliations(id)
) STRICT;

CREATE TABLE source_inputs (
    path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    content BLOB NOT NULL
) STRICT;

CREATE TABLE migration_manifest (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    manifest TEXT NOT NULL CHECK (json_valid(manifest))
) STRICT;

CREATE TABLE operational_events (
    revision INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    ts INTEGER NOT NULL,
    details TEXT NOT NULL CHECK (json_valid(details))
) STRICT;

CREATE TABLE reconciliations (
    id TEXT PRIMARY KEY,
    start_revision INTEGER NOT NULL UNIQUE REFERENCES operational_events(revision) DEFERRABLE INITIALLY DEFERRED,
    started_at INTEGER NOT NULL,
    completed_at INTEGER,
    status TEXT NOT NULL CHECK (status IN ('scanning', 'clean', 'blocked', 'superseded')),
    snapshot_sha256 TEXT,
    snapshot_bytes BLOB,
    evidence TEXT CHECK (evidence IS NULL OR json_valid(evidence)),
    CHECK ((status IN ('clean', 'blocked')) = (completed_at IS NOT NULL AND snapshot_sha256 IS NOT NULL AND snapshot_bytes IS NOT NULL AND evidence IS NOT NULL))
) STRICT;

CREATE TABLE quarantine (
    id TEXT PRIMARY KEY,
    detail TEXT NOT NULL,
    source TEXT NOT NULL,
    resolution TEXT,
    resolved_revision INTEGER REFERENCES operational_events(revision) DEFERRABLE INITIALLY DEFERRED,
    CHECK ((resolution IS NULL) = (resolved_revision IS NULL))
) STRICT;

CREATE TABLE campaigns (
    id TEXT PRIMARY KEY,
    sender TEXT NOT NULL,
    list_sha256 TEXT NOT NULL CHECK (length(list_sha256) = 64),
    daily_cap INTEGER NOT NULL CHECK (daily_cap > 0),
    t1_cap INTEGER NOT NULL CHECK (t1_cap > 0 AND t1_cap <= daily_cap),
    start_minute INTEGER NOT NULL CHECK (start_minute BETWEEN 0 AND 1439),
    end_minute INTEGER NOT NULL CHECK (end_minute BETWEEN 1 AND 1440 AND end_minute > start_minute),
    weekdays INTEGER NOT NULL CHECK (weekdays BETWEEN 1 AND 127),
    pacing_seconds INTEGER NOT NULL CHECK (pacing_seconds > 0),
    max_reconcile_age INTEGER NOT NULL CHECK (max_reconcile_age BETWEEN 1 AND 86400)
) STRICT;

CREATE TABLE campaign_steps (
    campaign TEXT NOT NULL REFERENCES campaigns(id),
    step INTEGER NOT NULL CHECK (step BETWEEN 1 AND 3),
    template_sha256 TEXT NOT NULL CHECK (length(template_sha256) = 64),
    offset_seconds INTEGER NOT NULL CHECK (offset_seconds >= 0),
    PRIMARY KEY (campaign, step)
) STRICT;

CREATE TABLE campaign_members (
    campaign TEXT NOT NULL REFERENCES campaigns(id),
    business TEXT NOT NULL,
    recipient TEXT NOT NULL,
    PRIMARY KEY (campaign, business),
    UNIQUE (campaign, recipient),
    UNIQUE (campaign, business, recipient)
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
    reconciliation TEXT NOT NULL REFERENCES reconciliations(id),
    approval TEXT NOT NULL,
    revision INTEGER NOT NULL UNIQUE REFERENCES operational_events(revision) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (campaign, step) REFERENCES campaign_steps(campaign, step)
) STRICT;

CREATE TABLE messages (
    id TEXT PRIMARY KEY,
    campaign TEXT,
    business TEXT,
    recipient TEXT NOT NULL,
    step INTEGER CHECK (step BETWEEN 1 AND 3),
    sender TEXT,
    template_sha256 TEXT,
    payload_sha256 TEXT,
    in_reply_to TEXT,
    subject TEXT,
    body_sha256 TEXT,
    historical INTEGER NOT NULL CHECK (historical IN (0, 1)),
    FOREIGN KEY (campaign, step) REFERENCES campaign_steps(campaign, step),
    FOREIGN KEY (campaign, business, recipient) REFERENCES campaign_members(campaign, business, recipient),
    CHECK (historical = 0 AND campaign IS NOT NULL AND business IS NOT NULL AND step IS NOT NULL
           AND sender IS NOT NULL AND template_sha256 IS NOT NULL AND payload_sha256 IS NOT NULL
           AND subject IS NOT NULL AND body_sha256 IS NOT NULL AND length(body_sha256) = 64
           AND length(template_sha256) = 64 AND length(payload_sha256) = 64
           OR historical = 1 AND campaign IS NULL)
) STRICT;

CREATE TABLE attempts (
    id TEXT PRIMARY KEY,
    message_id TEXT UNIQUE REFERENCES messages(id),
    cohort TEXT NOT NULL,
    business TEXT NOT NULL,
    recipient TEXT NOT NULL,
    step INTEGER NOT NULL CHECK (step BETWEEN 1 AND 3),
    state TEXT NOT NULL CHECK (state IN ('reserved', 'armed', 'accepted', 'rejected', 'ambiguous', 'quarantined')),
    started_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL CHECK (updated_at >= started_at),
    historical INTEGER NOT NULL CHECK (historical IN (0, 1)),
    CHECK (historical = 1 OR message_id IS NOT NULL)
) STRICT;

CREATE UNIQUE INDEX attempt_exclusion ON attempts(cohort, business, recipient, step)
    WHERE state IN ('reserved', 'armed', 'accepted', 'ambiguous', 'quarantined');
CREATE INDEX attempt_recipient ON attempts(recipient, business, state);

CREATE TRIGGER attempt_transition BEFORE UPDATE ON attempts
WHEN OLD.state <> NEW.state AND NOT (
    (OLD.state = 'reserved' AND NEW.state IN ('armed','rejected','quarantined')) OR
    (OLD.state = 'armed' AND NEW.state IN ('accepted','ambiguous','rejected','quarantined')) OR
    (OLD.state = 'ambiguous' AND NEW.state IN ('accepted','rejected','quarantined')) OR
    (OLD.state = 'quarantined' AND NEW.state IN ('accepted','rejected'))
)
BEGIN
    SELECT RAISE(ABORT, 'invalid attempt transition');
END;

CREATE TABLE reservations (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
    launch_id TEXT NOT NULL REFERENCES launch_authorizations(id),
    created_at INTEGER NOT NULL,
    consumed_at INTEGER CHECK (consumed_at >= created_at)
) STRICT;
CREATE INDEX reservations_launch ON reservations(launch_id, created_at);

CREATE TRIGGER reservation_consumed BEFORE UPDATE ON reservations
WHEN OLD.consumed_at IS NOT NULL OR NEW.consumed_at IS NULL
BEGIN
    SELECT RAISE(ABORT, 'one-use reservation');
END;

CREATE TABLE acceptances (
    message_id TEXT PRIMARY KEY REFERENCES messages(id),
    accepted_at INTEGER NOT NULL,
    evidence TEXT NOT NULL
) STRICT;
CREATE INDEX acceptance_date ON acceptances(accepted_at);

-- Candidate-specific replacement of the empty mirror projection. Unknown historical data stays NULL.
DROP TABLE prior_contacts;
CREATE TABLE prior_contacts (
    id INTEGER PRIMARY KEY,
    business_id TEXT,
    recipient TEXT NOT NULL,
    domain TEXT NOT NULL,
    cohort TEXT,
    last_step INTEGER CHECK (last_step BETWEEN 1 AND 3),
    last_ts_utc TEXT,
    source TEXT NOT NULL UNIQUE
) STRICT;
CREATE INDEX prior_recipient ON prior_contacts(recipient);
CREATE INDEX prior_business ON prior_contacts(business_id);

CREATE TABLE sequence_blocks (
    campaign TEXT NOT NULL,
    business TEXT NOT NULL,
    recipient TEXT NOT NULL,
    evidence TEXT NOT NULL,
    PRIMARY KEY (campaign, business, recipient),
    FOREIGN KEY (campaign, business, recipient) REFERENCES campaign_members(campaign, business, recipient)
) STRICT;

CREATE TABLE reconciliation_observations (
    id TEXT PRIMARY KEY,
    first_seen_in TEXT NOT NULL REFERENCES reconciliations(id),
    evidence TEXT NOT NULL CHECK (json_valid(evidence))
) STRICT;

CREATE TRIGGER permanent_suppression_update BEFORE UPDATE ON permanent_suppressions
BEGIN
    SELECT RAISE(ABORT, 'permanent suppression is immutable');
END;

CREATE TRIGGER permanent_suppression_delete BEFORE DELETE ON permanent_suppressions
BEGIN
    SELECT RAISE(ABORT, 'permanent suppression is immutable');
END;

CREATE TRIGGER operational_event_update BEFORE UPDATE ON operational_events
BEGIN
    SELECT RAISE(ABORT, 'operational event is immutable');
END;

CREATE TRIGGER operational_event_delete BEFORE DELETE ON operational_events
BEGIN
    SELECT RAISE(ABORT, 'operational event is immutable');
END;
