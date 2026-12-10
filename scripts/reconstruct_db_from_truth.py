#!/usr/bin/env python3
"""Reconstruct LeadForge V2 lean operational SQLite DB from isolated July 21 backup + truth CSVs.

- Never modifies the original July 21 backup file or /home/virus/leadforge_truth/.
- Applies legacy 001..031 migrations ONLY to an isolated temp copy in /mnt/data/leadforge_data/extract_tmp/.
- Strips any secret / smtp.* settings.
- Strictly separates `permanent_suppressions` (DNC + 5.x.x hard bounces) from `prior_contacts`.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import re
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BACKUP_DB = REPO_ROOT / "backups" / "leadforge_backup_20260721_164855.db"
DEFAULT_LEGACY_MIGRATIONS = REPO_ROOT / "leadforge" / "migrations"
DEFAULT_V2_SCHEMA = REPO_ROOT / "leadforge" / "migrations_v2" / "v2_001_lean_operational.sql"
DEFAULT_TRUTH_DIR = Path("/home/virus/leadforge_truth")
DEFAULT_EXTRACT_TMP = Path("/mnt/data/leadforge_data/extract_tmp")
DEFAULT_OUTPUT_DB = Path("/mnt/data/leadforge_data/db/leadforge.db")

_SECRET_KEY_RE = re.compile(r"^(smtp\.|.*(?:password|secret|token|api_key))", re.IGNORECASE)
_HARD_BOUNCE_RE = re.compile(r"\b5\.\d+\.\d+\b")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_email(val: str) -> str:
    raw = (val or "").strip().lower()
    if raw.startswith("%20"):
        raw = raw[3:].strip()
    return raw


def _email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1] if "@" in email else ""


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _make_uuid_str(seed: str) -> str:
    h = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def extract_from_legacy_backup(
    backup_db: Path,
    legacy_migrations_dir: Path,
    extract_tmp_dir: Path,
) -> dict[str, list[dict]]:
    """Copy July 21 backup to isolated temp file, apply 001..031, and extract clean records."""
    extract_tmp_dir.mkdir(parents=True, exist_ok=True)
    compat_db = extract_tmp_dir / "july21_compat_extract.db"
    shutil.copy2(backup_db, compat_db)

    conn = sqlite3.connect(compat_db)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS migration_history (
                id TEXT PRIMARY KEY,
                migration_name TEXT NOT NULL UNIQUE,
                applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            )
            """
        )
        applied = {r[0] for r in conn.execute("SELECT migration_name FROM migration_history")}
        for sql_file in sorted(legacy_migrations_dir.glob("*.sql")):
            if sql_file.name in applied:
                continue
            conn.executescript(sql_file.read_text(encoding="utf-8"))
            conn.execute(
                "INSERT INTO migration_history (id, migration_name) VALUES (?, ?)",
                (_make_uuid_str(f"mig:{sql_file.name}"), sql_file.name),
            )
            conn.commit()

        businesses = [
            dict(r)
            for r in conn.execute(
                """
                SELECT b.id, b.name, b.normalized_name,
                       COALESCE(b.website_domain, '') AS website_domain,
                       COALESCE(b.display_phone, '') AS display_phone,
                       COALESCE(b.contact_email, '') AS contact_email,
                       COALESCE(a.city, '') AS city,
                       COALESCE(a.area, '') AS area,
                       COALESCE(b.categories, '') AS categories,
                       b.rating, b.review_count,
                       COALESCE(b.first_discovered_at, b.created_at) AS discovered_at_utc,
                       b.created_at, b.updated_at
                FROM businesses b
                LEFT JOIN addresses a ON a.business_id = b.id AND a.is_primary = 1
                WHERE b.deleted_at IS NULL
                """
            )
        ]
        geo_cache = [dict(r) for r in conn.execute("SELECT id, city, place_name, place_type, fetched_at FROM sil_geo_cache")]
        settings = [
            dict(r)
            for r in conn.execute("SELECT key, value, COALESCE(description, '') AS description, updated_at FROM settings")
            if not _SECRET_KEY_RE.match(r["key"])
        ]
    finally:
        conn.close()

    return {
        "businesses": businesses,
        "sil_geo_cache": geo_cache,
        "settings": settings,
    }


def _classify_dnc_reason(raw_reason: str) -> str | None:
    """Map truth dnc.csv reason tokens to permanent suppression classifications, or None if prior-contact-only."""
    tokens = {t.strip().upper() for t in (raw_reason or "").split(";") if t.strip()}
    if "UNSUBSCRIBED" in tokens or "UNSUBSCRIBE" in tokens:
        return "UNSUBSCRIBE"
    if "NEGATIVE_REPLY" in tokens:
        return "NEGATIVE_REPLY"
    if "DSN_FAILED" in tokens or "HARD_BOUNCE_5XX" in tokens:
        return "HARD_BOUNCE_5XX"
    if "PRE_POSITIVE" in tokens:
        return "PRE_POSITIVE"
    if "INVALID_DOMAIN" in tokens:
        return "INVALID_DOMAIN"
    if "FABRICATED_ADDRESS" in tokens:
        return "FABRICATED_ADDRESS"
    if "MANUAL_DNC" in tokens:
        return "MANUAL_DNC"
    if tokens == {"PRIOR_SENT"}:
        return None
    if tokens:
        return "MANUAL_DNC"
    return None


def build_lean_database(
    *,
    backup_db: Path = DEFAULT_BACKUP_DB,
    legacy_migrations_dir: Path = DEFAULT_LEGACY_MIGRATIONS,
    v2_schema_path: Path = DEFAULT_V2_SCHEMA,
    truth_dir: Path = DEFAULT_TRUTH_DIR,
    extract_tmp_dir: Path = DEFAULT_EXTRACT_TMP,
    output_db: Path = DEFAULT_OUTPUT_DB,
) -> dict[str, int]:
    """Build lean V2 operational SQLite database atomically with mode 0600."""
    extracted = extract_from_legacy_backup(backup_db, legacy_migrations_dir, extract_tmp_dir)
    schema_sql = v2_schema_path.read_text(encoding="utf-8")
    now_utc = _utc_now()

    output_db.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".leadforge_v2_", suffix=".db", dir=str(output_db.parent))
    os.close(fd)
    tmp_db = Path(tmp_name)

    try:
        conn = sqlite3.connect(tmp_db)
        conn.executescript(schema_sql)

        # 1. Businesses from July 21 extract
        for b in extracted["businesses"]:
            conn.execute(
                """
                INSERT OR IGNORE INTO businesses (
                    id, name, normalized_name, website_domain, display_phone, contact_email,
                    city, area, categories, rating, review_count, source_url, source_type,
                    discovered_at_utc, extractor_version, created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'july21_backup_extract', ?, 'legacy_compat', ?, ?)
                """,
                (
                    b["id"],
                    b["name"],
                    b["normalized_name"],
                    b["website_domain"],
                    b["display_phone"],
                    _norm_email(b["contact_email"]),
                    b["city"],
                    b["area"],
                    b["categories"],
                    b["rating"],
                    b["review_count"],
                    b["discovered_at_utc"],
                    b["created_at"],
                    b["updated_at"],
                ),
            )

        # 2. Geo cache + non-secret settings
        for g in extracted["sil_geo_cache"]:
            conn.execute(
                "INSERT OR IGNORE INTO sil_geo_cache (id, city, place_name, place_type, fetched_at) VALUES (?, ?, ?, ?, ?)",
                (g["id"], g["city"], g["place_name"], g["place_type"], g["fetched_at"]),
            )
        for s in extracted["settings"]:
            conn.execute(
                "INSERT OR IGNORE INTO operational_settings (key, value, description, updated_at_utc) VALUES (?, ?, ?, ?)",
                (s["key"], s["value"], s["description"], s["updated_at"]),
            )

        # 3. Cohorts & members from truth repo
        cohorts_dir = truth_dir / "cohorts"
        for list_csv in sorted(cohorts_dir.glob("*.list.csv")):
            cohort_id = list_csv.name[: -len(".list.csv")]
            list_sha = hashlib.sha256(list_csv.read_bytes()).hexdigest()
            conn.execute(
                """
                INSERT OR IGNORE INTO cohorts (cohort_id, status, list_sha256, imported_at_utc)
                VALUES (?, 'FROZEN_IMPORTED', ?, ?)
                """,
                (cohort_id, list_sha, now_utc),
            )
            for row in _read_csv_rows(list_csv):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO cohort_members (
                        id, cohort_id, business_id, company, product, area, greeting, email,
                        contact_type, email_provenance_url, observation, observation_url,
                        export_flag, prior_contacted
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _make_uuid_str(f"cm:{cohort_id}:{row.get('business_id', '')}"),
                        cohort_id,
                        row.get("business_id", ""),
                        row.get("company", ""),
                        row.get("product", ""),
                        row.get("area", ""),
                        row.get("greeting", ""),
                        _norm_email(row.get("email", "")),
                        row.get("contact_type", ""),
                        row.get("email_provenance_url", ""),
                        row.get("observation", ""),
                        row.get("observation_url", ""),
                        int(row.get("export_flag") or 0),
                        int(row.get("prior_contacted") or 0),
                    ),
                )

        # 4. Read-only mirrors of attempts.csv, sends.csv, events.csv
        attempts = _read_csv_rows(truth_dir / "attempts.csv")
        for a in attempts:
            conn.execute(
                """
                INSERT INTO dispatch_attempts (
                    attempt_id, ts_utc, cohort, business_id, recipient, step, status,
                    message_id, error_class, error_detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    a.get("attempt_id", ""),
                    a.get("ts_utc", ""),
                    a.get("cohort", ""),
                    a.get("business_id", ""),
                    _norm_email(a.get("recipient", "")),
                    a.get("step", ""),
                    a.get("status", ""),
                    a.get("message_id", ""),
                    a.get("error_class", ""),
                    a.get("error_detail", ""),
                ),
            )

        sends = _read_csv_rows(truth_dir / "sends.csv")
        for s in sends:
            rcpt = _norm_email(s.get("recipient", ""))
            conn.execute(
                """
                INSERT INTO dispatch_sends (
                    ts_utc, cohort, business_id, recipient, step, message_id, in_reply_to,
                    subject, sender, template_sha256, body_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    s.get("ts_utc", ""),
                    s.get("cohort", ""),
                    s.get("business_id", ""),
                    rcpt,
                    s.get("step", ""),
                    s.get("message_id", ""),
                    s.get("in_reply_to", ""),
                    s.get("subject", ""),
                    s.get("sender", ""),
                    s.get("template_sha256", ""),
                    s.get("body_sha256", ""),
                ),
            )
            # Populate prior_contacts from sends.csv (never tagged UNSUBSCRIBE)
            conn.execute(
                """
                INSERT OR IGNORE INTO prior_contacts (
                    business_id, recipient, domain, cohort, last_step, last_ts_utc, source, blocks_t1
                ) VALUES (?, ?, ?, ?, ?, ?, 'sends.csv', 1)
                """,
                (
                    s.get("business_id", ""),
                    rcpt,
                    _email_domain(rcpt),
                    s.get("cohort", ""),
                    s.get("step", "1"),
                    s.get("ts_utc", ""),
                ),
            )

        events = _read_csv_rows(truth_dir / "events.csv")
        for ev in events:
            rcpt = _norm_email(ev.get("recipient", ""))
            conn.execute(
                """
                INSERT OR IGNORE INTO mailbox_events (
                    event_id, ts_utc, event_type, business_id, recipient, matched_message_id,
                    matched_by, dsn_action, dsn_status, from_addr, subject, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev.get("event_id", ""),
                    ev.get("ts_utc", ""),
                    ev.get("event_type", ""),
                    ev.get("business_id", ""),
                    rcpt,
                    ev.get("matched_message_id", ""),
                    ev.get("matched_by", ""),
                    ev.get("dsn_action", ""),
                    ev.get("dsn_status", ""),
                    _norm_email(ev.get("from_addr", "")),
                    ev.get("subject", ""),
                    ev.get("note", ""),
                ),
            )
            # Permanent 5.x.x hard bounces from events.csv (e.g. info@jiyaenterprise.com 5.7.1)
            if (
                ev.get("event_type") == "DSN_FAILED"
                and _HARD_BOUNCE_RE.search(ev.get("dsn_status", ""))
                and rcpt
            ):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO permanent_suppressions (
                        kind, value, classification, raw_reason, source, added_utc, detail
                    ) VALUES ('email', ?, 'HARD_BOUNCE_5XX', ?, ?, ?, ?)
                    """,
                    (
                        rcpt,
                        f"DSN_FAILED:{ev.get('dsn_status', '')}",
                        f"events.csv:{ev.get('event_id', '')}",
                        ev.get("ts_utc", ""),
                        f"unattributed_smtp_dsn_{ev.get('dsn_status', '')}",
                    ),
                )

        # 5. dnc.csv -> separate permanent_suppressions vs prior_contacts
        for d in _read_csv_rows(truth_dir / "dnc.csv"):
            kind = (d.get("kind") or "").strip().lower()
            val = _norm_email(d.get("value", "")) if kind == "email" else (d.get("value") or "").strip().lower()
            if not kind or not val:
                continue
            cls = _classify_dnc_reason(d.get("reason", ""))
            if cls is None:
                # PRIOR_SENT-only entry belongs in prior_contacts, not permanent_suppressions
                if kind == "email":
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO prior_contacts (
                            business_id, recipient, domain, cohort, last_step, last_ts_utc, source, blocks_t1
                        ) VALUES ('', ?, ?, 'HISTORICAL_SENT_MAILBOX', '1', ?, ?, 1)
                        """,
                        (val, _email_domain(val), d.get("added_utc", ""), f"dnc.csv:{d.get('source', '')}"),
                    )
            else:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO permanent_suppressions (
                        kind, value, classification, raw_reason, source, added_utc, detail
                    ) VALUES (?, ?, ?, ?, ?, ?, 'dnc.csv')
                    """,
                    (
                        kind,
                        val,
                        cls,
                        d.get("reason", ""),
                        d.get("source", ""),
                        d.get("added_utc", ""),
                    ),
                )

        conn.commit()
        counts = {
            "businesses": conn.execute("SELECT COUNT(*) FROM businesses").fetchone()[0],
            "sil_geo_cache": conn.execute("SELECT COUNT(*) FROM sil_geo_cache").fetchone()[0],
            "operational_settings": conn.execute("SELECT COUNT(*) FROM operational_settings").fetchone()[0],
            "cohorts": conn.execute("SELECT COUNT(*) FROM cohorts").fetchone()[0],
            "cohort_members": conn.execute("SELECT COUNT(*) FROM cohort_members").fetchone()[0],
            "dispatch_attempts": conn.execute("SELECT COUNT(*) FROM dispatch_attempts").fetchone()[0],
            "dispatch_sends": conn.execute("SELECT COUNT(*) FROM dispatch_sends").fetchone()[0],
            "mailbox_events": conn.execute("SELECT COUNT(*) FROM mailbox_events").fetchone()[0],
            "permanent_suppressions": conn.execute("SELECT COUNT(*) FROM permanent_suppressions").fetchone()[0],
            "prior_contacts": conn.execute("SELECT COUNT(*) FROM prior_contacts").fetchone()[0],
        }
        conn.close()
        os.chmod(tmp_db, 0o600)
        os.replace(tmp_db, output_db)
        os.chmod(output_db, 0o600)
        return counts
    except Exception:
        tmp_db.unlink(missing_ok=True)
        raise


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--backup-db", type=Path, default=DEFAULT_BACKUP_DB)
    ap.add_argument("--legacy-migrations", type=Path, default=DEFAULT_LEGACY_MIGRATIONS)
    ap.add_argument("--v2-schema", type=Path, default=DEFAULT_V2_SCHEMA)
    ap.add_argument("--truth-dir", type=Path, default=DEFAULT_TRUTH_DIR)
    ap.add_argument("--extract-tmp", type=Path, default=DEFAULT_EXTRACT_TMP)
    ap.add_argument("--output-db", type=Path, default=DEFAULT_OUTPUT_DB)
    args = ap.parse_args()

    counts = build_lean_database(
        backup_db=args.backup_db,
        legacy_migrations_dir=args.legacy_migrations,
        v2_schema_path=args.v2_schema,
        truth_dir=args.truth_dir,
        extract_tmp_dir=args.extract_tmp,
        output_db=args.output_db,
    )
    print(f"Lean V2 DB built at {args.output_db} (mode 0600): {counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
