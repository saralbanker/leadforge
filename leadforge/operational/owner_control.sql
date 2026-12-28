CREATE TABLE control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL CHECK (mode = 'owner'),
    stopped INTEGER NOT NULL CHECK (stopped IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    launch_epoch INTEGER NOT NULL DEFAULT 0 CHECK (launch_epoch >= 0),
    invalidated_through INTEGER NOT NULL,
    daily_cap INTEGER NOT NULL CHECK (daily_cap > 0),
    pacing_seconds INTEGER NOT NULL CHECK (pacing_seconds >= 120),
    last_armed_at INTEGER,
    last_pacing_seconds INTEGER,
    current_reconciliation TEXT CHECK (current_reconciliation IS NULL)
) STRICT;
