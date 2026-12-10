#!/usr/bin/env python3
"""Reconstruct LeadForge V2 lean operational SQLite DB from isolated July 21 backup + truth CSVs.

- Never modifies the original July 21 backup file or /home/virus/leadforge_truth/.
- Applies legacy 001..031 migrations ONLY inside a unique isolated temp workspace.
- Validates all mandatory truth inputs, headers, schemas, and uniqueness invariants before replacement.
- Strips any secret / smtp.* settings and produces deterministic reproducible output from pinned inputs.
- Strictly separates `permanent_suppressions` from `prior_contacts` while excluding unresolved attempts.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import e1_lib as L  # noqa: E402

REPO_ROOT = _SCRIPTS_DIR.parent
DEFAULT_BACKUP_DB = REPO_ROOT / "backups" / "leadforge_backup_20260721_164855.db"
DEFAULT_LEGACY_MIGRATIONS = REPO_ROOT / "leadforge" / "migrations"
DEFAULT_V2_SCHEMA = REPO_ROOT / "leadforge" / "migrations_v2" / "v2_001_lean_operational.sql"
DEFAULT_TRUTH_DIR = Path("/home/virus/leadforge_truth")
DEFAULT_EXTRACT_TMP = Path("/mnt/data/leadforge_data/extract_tmp")
DEFAULT_OUTPUT_DB = Path("/mnt/data/leadforge_data/db/leadforge.db")

_SECRET_KEY_RE = re.compile(r"^(smtp\.|.*(?:password|secret|token|api_key))", re.IGNORECASE)
_HARD_BOUNCE_RE = re.compile(r"\b5\.\d+\.\d+\b")

LIST_COLS = [
    "business_id", "company", "product", "area", "greeting", "email", "contact_type",
    "email_provenance_url", "name_provenance_url", "observation", "observation_url",
    "export_flag", "prior_contacted",
]


def _norm_email(val: str) -> str:
    raw = (val or "").strip().lower()
    if raw.startswith("%20"):
        raw = raw[3:].strip()
    return raw


def _email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1] if "@" in email else ""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _read_csv_strict(path: Path, expected_cols: list[str]) -> list[dict[str, str]]:
    """Read CSV verifying exact header columns and no ragged/missing cells."""
    if not path.exists():
        raise FileNotFoundError(f"Mandatory truth ledger missing: {path}")
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != expected_cols:
            raise ValueError(
                f"{path.name}: header {reader.fieldnames!r} != expected {expected_cols!r}"
            )
        rows = list(reader)
    for idx, row in enumerate(rows, start=2):
        if None in row or any(row.get(c) is None for c in expected_cols):
            raise ValueError(f"{path.name}:{idx}: malformed CSV row column count")
    return rows


def _make_uuid_str(seed: str) -> str:
    h = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def _migrations_digest(legacy_migrations_dir: Path) -> str:
    h = hashlib.sha256()
    for sql_file in sorted(legacy_migrations_dir.glob("*.sql")):
        h.update(sql_file.name.encode("utf-8"))
        h.update(b"\0")
        h.update(sql_file.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def extract_from_legacy_backup(
    backup_db: Path,
    legacy_migrations_dir: Path,
    extract_tmp_dir: Path,
) -> dict[str, object]:
    """Copy July 21 backup to a unique isolated temp workspace, apply 001..031, and extract deterministically."""
    if not backup_db.exists():
        raise FileNotFoundError(f"Backup DB missing: {backup_db}")
    if not legacy_migrations_dir.is_dir():
        raise FileNotFoundError(f"Legacy migrations directory missing: {legacy_migrations_dir}")
    sql_files = sorted(legacy_migrations_dir.glob("*.sql"))
    if not sql_files:
        raise ValueError(f"No legacy migration SQL files found in {legacy_migrations_dir}")

    extract_tmp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="compat_", dir=str(extract_tmp_dir)) as work_dir:
        work_path = Path(work_dir)
        compat_db = work_path / "july21_compat_extract.db"
        shutil.copy2(backup_db, compat_db)
        for sidecar in ("-wal", "-shm"):
            sc = Path(str(backup_db) + sidecar)
            if sc.exists():
                shutil.copy2(sc, Path(str(compat_db) + sidecar))

        conn = sqlite3.connect(compat_db)
        conn.row_factory = sqlite3.Row
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise ValueError(f"Backup DB failed integrity_check: {integrity}")
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.DatabaseError:
                pass

            # Capture pinned max timestamp before running compatibility migrations
            pre_ts_row = conn.execute(
                "SELECT COALESCE(MAX(updated_at), '2026-07-21T16:48:55Z') AS mx FROM settings"
            ).fetchone()
            pinned_backup_ts = (pre_ts_row["mx"] if pre_ts_row and pre_ts_row["mx"] else "2026-07-21T16:48:55Z")
            pre_settings_ts = {
                r["key"]: r["updated_at"]
                for r in conn.execute("SELECT key, updated_at FROM settings")
            }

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
            for sql_file in sql_files:
                if sql_file.name in applied:
                    continue
                conn.executescript(sql_file.read_text(encoding="utf-8"))
                conn.execute(
                    "INSERT INTO migration_history (id, migration_name, applied_at) VALUES (?, ?, ?)",
                    (_make_uuid_str(f"mig:{sql_file.name}"), sql_file.name, pinned_backup_ts),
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
                    ORDER BY b.id
                    """
                )
            ]
            geo_cache = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, city, place_name, place_type, fetched_at FROM sil_geo_cache ORDER BY id"
                )
            ]
            settings = []
            for r in conn.execute(
                "SELECT key, value, COALESCE(description, '') AS description, updated_at FROM settings ORDER BY key"
            ):
                if _SECRET_KEY_RE.match(r["key"]):
                    continue
                row_d = dict(r)
                # Keep pre-existing settings timestamps intact; pin migration-synthesized wall-clock timestamps deterministically
                if row_d["key"] not in pre_settings_ts or row_d["updated_at"] != pre_settings_ts[row_d["key"]]:
                    row_d["updated_at"] = pinned_backup_ts
                settings.append(row_d)
        finally:
            conn.close()

    return {
        "businesses": businesses,
        "sil_geo_cache": geo_cache,
        "settings": settings,
        "pinned_backup_ts": pinned_backup_ts,
        "backup_sha256": _sha256_file(backup_db),
        "migrations_sha256": _migrations_digest(legacy_migrations_dir),
    }


def _classify_dnc_reason(raw_reason: str) -> str | None:
    """Map truth dnc.csv reason tokens to permanent suppression classifications, or None if prior-contact-only."""
    tokens = {t.strip().upper() for t in (raw_reason or "").split(";") if t.strip()}
    if not tokens:
        raise ValueError("dnc.csv row has empty reason")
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
    return "MANUAL_DNC"


def _validate_and_load_truth(truth_dir: Path) -> dict[str, object]:
    """Strictly validate all mandatory truth files, schemas, and uniqueness constraints before DB build."""
    if not truth_dir.is_dir():
        raise FileNotFoundError(f"Truth directory missing: {truth_dir}")
    cohorts_dir = truth_dir / "cohorts"
    if not cohorts_dir.is_dir():
        raise FileNotFoundError(f"Mandatory truth directory missing: {cohorts_dir}")
    dec_path = truth_dir / "decisions.md"
    if not dec_path.is_file():
        raise FileNotFoundError(f"Mandatory truth file missing: {dec_path}")
    epoch_path = truth_dir / "epoch.txt"
    if epoch_path.exists():
        L.parse_utc_ts(epoch_path.read_text(encoding="utf-8").strip())

    attempts = _read_csv_strict(truth_dir / "attempts.csv", L.ATTEMPTS_COLS)
    for idx, a in enumerate(attempts, start=2):
        if not (a.get("attempt_id") or "").strip():
            raise ValueError(f"attempts.csv:{idx}: empty attempt_id")
        if (a.get("status") or "").strip() not in L.ATTEMPT_STATUSES:
            raise ValueError(f"attempts.csv:{idx}: invalid status {a.get('status')!r}")
    L.latest_attempts_by_id(attempts)

    sends = _read_csv_strict(truth_dir / "sends.csv", L.SENDS_COLS)
    seen_sends_mids: set[str] = set()
    for idx, s in enumerate(sends, start=2):
        if not (s.get("ts_utc") or "").strip() or not _norm_email(s.get("recipient", "")):
            raise ValueError(f"sends.csv:{idx}: missing ts_utc or recipient")
        mid = L.norm_msgid(s.get("message_id"))
        if not mid:
            raise ValueError(f"sends.csv:{idx}: missing message_id")
        if mid in seen_sends_mids:
            raise ValueError(f"sends.csv:{idx}: duplicate message_id <{mid}>")
        seen_sends_mids.add(mid)

    events = _read_csv_strict(truth_dir / "events.csv", L.EVENTS_COLS)
    seen_event_ids: set[str] = set()
    for idx, ev in enumerate(events, start=2):
        eid = L.norm_msgid(ev.get("event_id"))
        if not eid:
            raise ValueError(f"events.csv:{idx}: empty event_id")
        if eid in seen_event_ids:
            raise ValueError(f"events.csv:{idx}: duplicate event_id {eid!r}")
        seen_event_ids.add(eid)
        et = (ev.get("event_type") or "").strip()
        if et not in L.EVENT_TYPES:
            raise ValueError(f"events.csv:{idx}: unknown event_type {et!r}")

    dnc = _read_csv_strict(truth_dir / "dnc.csv", L.DNC_COLS)
    for idx, d in enumerate(dnc, start=2):
        kind = (d.get("kind") or "").strip().lower()
        val = _norm_email(d.get("value", "")) if kind == "email" else (d.get("value") or "").strip().lower()
        if kind not in ("email", "domain") or not val:
            raise ValueError(f"dnc.csv:{idx}: invalid kind/value ({kind!r}, {val!r})")
        if kind == "domain" and L.is_freemail(val):
            raise ValueError(f"dnc.csv:{idx}: freemail domain {val!r} cannot be domain DNC")
        _classify_dnc_reason(d.get("reason", ""))

    cohorts: list[tuple[str, str, list[dict[str, str]]]] = []
    for list_csv in sorted(cohorts_dir.glob("*.list.csv")):
        cohort_id = list_csv.name[: -len(".list.csv")]
        raw_list = list_csv.read_bytes()
        list_sha = _sha256_bytes(raw_list)
        rows = _read_csv_strict(list_csv, LIST_COLS)
        seen_biz: set[str] = set()
        for idx, row in enumerate(rows, start=2):
            bid = (row.get("business_id") or "").strip()
            if not bid:
                raise ValueError(f"{list_csv.name}:{idx}: empty business_id")
            if bid in seen_biz:
                raise ValueError(f"{list_csv.name}:{idx}: duplicate business_id {bid!r}")
            seen_biz.add(bid)
        md_path = cohorts_dir / f"{cohort_id}.md"
        if md_path.exists():
            try:
                fz = L.parse_freeze(md_path)
            except L.FreezeError:
                fz = None
            if fz is not None and fz["list_sha256"] != list_sha:
                raise ValueError(
                    f"{list_csv.name}: sha256 {list_sha[:12]} != freeze list_sha256 {fz['list_sha256'][:12]}"
                )
        cohorts.append((cohort_id, list_sha, rows))

    # Derive deterministic import timestamp solely from pinned inputs (no wall-clock drift)
    ts_candidates = [
        r["ts_utc"] for r in (*sends, *attempts, *events) if (r.get("ts_utc") or "").strip()
    ] + [r["added_utc"] for r in dnc if (r.get("added_utc") or "").strip()]
    rec_path = truth_dir / "reconcile_state.json"
    if rec_path.exists():
        try:
            rec_obj = json.loads(rec_path.read_text(encoding="utf-8"))
            if rec_obj.get("ts_utc"):
                ts_candidates.append(rec_obj["ts_utc"])
        except Exception:
            pass
    deterministic_ts = max(ts_candidates) if ts_candidates else "2026-10-08T10:09:44Z"

    return {
        "attempts": attempts,
        "sends": sends,
        "events": events,
        "dnc": dnc,
        "cohorts": cohorts,
        "deterministic_ts": deterministic_ts,
        "truth_hashes": {
            "sends.csv": _sha256_file(truth_dir / "sends.csv"),
            "attempts.csv": _sha256_file(truth_dir / "attempts.csv"),
            "events.csv": _sha256_file(truth_dir / "events.csv"),
            "dnc.csv": _sha256_file(truth_dir / "dnc.csv"),
        },
    }


def build_lean_database(
    *,
    backup_db: Path = DEFAULT_BACKUP_DB,
    legacy_migrations_dir: Path = DEFAULT_LEGACY_MIGRATIONS,
    v2_schema_path: Path = DEFAULT_V2_SCHEMA,
    truth_dir: Path = DEFAULT_TRUTH_DIR,
    extract_tmp_dir: Path = DEFAULT_EXTRACT_TMP,
    output_db: Path = DEFAULT_OUTPUT_DB,
) -> dict[str, int]:
    """Validate inputs, build lean V2 operational SQLite database deterministically, and replace atomically."""
    if not v2_schema_path.is_file():
        raise FileNotFoundError(f"V2 schema SQL missing: {v2_schema_path}")

    truth_data = _validate_and_load_truth(truth_dir)
    extracted = extract_from_legacy_backup(backup_db, legacy_migrations_dir, extract_tmp_dir)
    schema_bytes = v2_schema_path.read_bytes()
    schema_sql = schema_bytes.decode("utf-8")
    deterministic_ts = str(truth_data["deterministic_ts"])

    output_db.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".leadforge_v2_", suffix=".db", dir=str(output_db.parent))
    os.close(fd)
    tmp_db = Path(tmp_name)

    try:
        conn = sqlite3.connect(tmp_db)
        conn.executescript(schema_sql)

        # 1. Businesses from July 21 extract (preserve empty source_url without fabrication)
        for b in extracted["businesses"]:
            conn.execute(
                """
                INSERT INTO businesses (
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

        # 2. Geo cache + non-secret settings + deterministic ETL provenance
        for g in extracted["sil_geo_cache"]:
            conn.execute(
                "INSERT INTO sil_geo_cache (id, city, place_name, place_type, fetched_at) VALUES (?, ?, ?, ?, ?)",
                (g["id"], g["city"], g["place_name"], g["place_type"], g["fetched_at"]),
            )
        for s in extracted["settings"]:
            conn.execute(
                "INSERT INTO operational_settings (key, value, description, updated_at_utc) VALUES (?, ?, ?, ?)",
                (s["key"], s["value"], s["description"], s["updated_at"]),
            )
        provenance_settings = [
            ("etl.backup_sha256", str(extracted["backup_sha256"]), "Pinned July 21 backup SHA-256"),
            ("etl.migrations_sha256", str(extracted["migrations_sha256"]), "Pinned legacy 001..031 SQL SHA-256"),
            ("etl.v2_schema_sha256", _sha256_bytes(schema_bytes), "Pinned V2 lean schema SHA-256"),
        ] + [
            (f"etl.truth_{k.replace('.', '_')}_sha256", v, f"Pinned truth {k} SHA-256")
            for k, v in sorted(truth_data["truth_hashes"].items())
        ]
        for k, v, desc in provenance_settings:
            conn.execute(
                "INSERT OR REPLACE INTO operational_settings (key, value, description, updated_at_utc) VALUES (?, ?, ?, ?)",
                (k, v, desc, deterministic_ts),
            )

        # 3. Cohorts & members from truth repo
        for cohort_id, list_sha, rows in truth_data["cohorts"]:
            conn.execute(
                """
                INSERT INTO cohorts (cohort_id, status, list_sha256, imported_at_utc)
                VALUES (?, 'FROZEN_IMPORTED', ?, ?)
                """,
                (cohort_id, list_sha, deterministic_ts),
            )
            for row in rows:
                conn.execute(
                    """
                    INSERT INTO cohort_members (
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
        attempts = truth_data["attempts"]
        for a in attempts:
            conn.execute(
                """
                INSERT INTO dispatch_attempts (
                    attempt_id, ts_utc, cohort, business_id, recipient, step, status,
                    message_id, error_class, error_detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    a["attempt_id"],
                    a["ts_utc"],
                    a["cohort"],
                    a["business_id"],
                    _norm_email(a["recipient"]),
                    a["step"],
                    a["status"],
                    a["message_id"],
                    a["error_class"],
                    a["error_detail"],
                ),
            )
        # Include unresolved attempts (initiated / ambiguous / quarantined) in prior_contacts exclusion
        latest_attempts = L.latest_attempts_by_id(attempts)
        for att in latest_attempts.values():
            if att["status"] in L.UNRESOLVED_ATTEMPT_STATUSES:
                rcpt = _norm_email(att["recipient"])
                conn.execute(
                    """
                    INSERT OR IGNORE INTO prior_contacts (
                        business_id, recipient, domain, cohort, last_step, last_ts_utc, source, blocks_t1
                    ) VALUES (?, ?, ?, ?, ?, ?, 'attempts.csv', 1)
                    """,
                    (
                        att["business_id"],
                        rcpt,
                        _email_domain(rcpt),
                        att["cohort"],
                        att["step"] or "1",
                        att["ts_utc"],
                    ),
                )

        for s in truth_data["sends"]:
            rcpt = _norm_email(s["recipient"])
            conn.execute(
                """
                INSERT INTO dispatch_sends (
                    ts_utc, cohort, business_id, recipient, step, message_id, in_reply_to,
                    subject, sender, template_sha256, body_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    s["ts_utc"],
                    s["cohort"],
                    s["business_id"],
                    rcpt,
                    s["step"],
                    s["message_id"],
                    s["in_reply_to"],
                    s["subject"],
                    s["sender"],
                    s["template_sha256"],
                    s["body_sha256"],
                ),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO prior_contacts (
                    business_id, recipient, domain, cohort, last_step, last_ts_utc, source, blocks_t1
                ) VALUES (?, ?, ?, ?, ?, ?, 'sends.csv', 1)
                """,
                (
                    s["business_id"],
                    rcpt,
                    _email_domain(rcpt),
                    s["cohort"],
                    s["step"] or "1",
                    s["ts_utc"],
                ),
            )

        for ev in truth_data["events"]:
            rcpt = _norm_email(ev["recipient"])
            conn.execute(
                """
                INSERT INTO mailbox_events (
                    event_id, ts_utc, event_type, business_id, recipient, matched_message_id,
                    matched_by, dsn_action, dsn_status, from_addr, subject, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev["event_id"],
                    ev["ts_utc"],
                    ev["event_type"],
                    ev["business_id"],
                    rcpt,
                    ev["matched_message_id"],
                    ev["matched_by"],
                    ev["dsn_action"],
                    ev["dsn_status"],
                    _norm_email(ev["from_addr"]),
                    ev["subject"],
                    ev["note"],
                ),
            )
            if (
                ev["event_type"] == "DSN_FAILED"
                and _HARD_BOUNCE_RE.search(ev["dsn_status"])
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
                        f"DSN_FAILED:{ev['dsn_status']}",
                        f"events.csv:{ev['event_id']}",
                        ev["ts_utc"],
                        f"unattributed_smtp_dsn_{ev['dsn_status']}",
                    ),
                )

        # 5. dnc.csv -> separate permanent_suppressions vs prior_contacts preserving provenance
        for d in truth_data["dnc"]:
            kind = d["kind"].strip().lower()
            val = _norm_email(d["value"]) if kind == "email" else d["value"].strip().lower()
            raw_reason = d["reason"]
            cls = _classify_dnc_reason(raw_reason)
            if cls is None:
                if kind == "email":
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO prior_contacts (
                            business_id, recipient, domain, cohort, last_step, last_ts_utc, source, blocks_t1
                        ) VALUES ('', ?, ?, 'HISTORICAL_SENT_MAILBOX', '1', ?, ?, 1)
                        """,
                        (val, _email_domain(val), d["added_utc"], f"dnc.csv:{d['source']}"),
                    )
            else:
                tokens = {t.strip().upper() for t in raw_reason.split(";") if t.strip()}
                detail = (
                    "legacy_dsn_failed_token_unattributed"
                    if ("DSN_FAILED" in tokens and "HARD_BOUNCE_5XX" not in tokens)
                    else "dnc.csv"
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO permanent_suppressions (
                        kind, value, classification, raw_reason, source, added_utc, detail
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        kind,
                        val,
                        cls,
                        raw_reason,
                        d["source"],
                        d["added_utc"],
                        detail,
                    ),
                )

        conn.commit()
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise ValueError(f"Constructed V2 DB failed integrity_check: {integrity}")
        fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_errors:
            raise ValueError(f"Constructed V2 DB failed foreign_key_check: {fk_errors[:3]}")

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
