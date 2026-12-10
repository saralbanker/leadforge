"""Tests for LeadForge V2 P2-3: Compatibility extraction, lean schema, and DNC vs prior-contact separation."""

import sqlite3
import stat

import pytest

from scripts.reconstruct_db_from_truth import DEFAULT_BACKUP_DB, build_lean_database


def test_build_lean_database_from_july21_and_truth(tmp_path):
    """Builds lean DB in isolated temp path and verifies DNC vs prior-contact separation."""
    out_db = tmp_path / "leadforge_v2.db"
    extract_tmp = tmp_path / "extract_tmp"

    counts = build_lean_database(
        backup_db=DEFAULT_BACKUP_DB,
        extract_tmp_dir=extract_tmp,
        output_db=out_db,
    )

    assert out_db.exists()
    assert stat.S_IMODE(out_db.stat().st_mode) == 0o600
    assert counts["businesses"] == 196
    assert counts["sil_geo_cache"] == 106
    assert counts["operational_settings"] >= 53
    assert counts["dispatch_sends"] == 32
    assert counts["dispatch_attempts"] == 10
    assert counts["mailbox_events"] == 15
    assert counts["permanent_suppressions"] == 20
    assert counts["prior_contacts"] == 95

    conn = sqlite3.connect(out_db)
    try:
        # 1. Secret settings must be stripped and blocked by CHECK constraint
        smtp_rows = conn.execute(
            "SELECT key FROM operational_settings WHERE lower(key) LIKE 'smtp.%'"
        ).fetchall()
        assert smtp_rows == []
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO operational_settings (key, value, updated_at_utc) VALUES ('smtp.password', 'x', '2026-12-10T00:00:00Z')"
            )

        # 2. info@jiyaenterprise.com must be in permanent_suppressions as HARD_BOUNCE_5XX (no DMARC claim)
        jiya = conn.execute(
            "SELECT classification, detail FROM permanent_suppressions WHERE kind='email' AND value='info@jiyaenterprise.com'"
        ).fetchall()
        assert len(jiya) == 1
        assert jiya[0][0] == "HARD_BOUNCE_5XX"
        assert "dmarc" not in jiya[0][1].lower()

        # 3. E1P1 prior sends must be in prior_contacts (blocking T1) WITHOUT UNSUBSCRIBE classification
        e1p1_prior = conn.execute(
            "SELECT recipient, blocks_t1 FROM prior_contacts WHERE cohort='E1P1'"
        ).fetchall()
        assert len(e1p1_prior) >= 1
        assert all(row[1] == 1 for row in e1p1_prior)

        e1p1_rcpt = e1p1_prior[0][0]
        unsub_check = conn.execute(
            "SELECT classification FROM permanent_suppressions WHERE value=? AND classification='UNSUBSCRIBE'",
            (e1p1_rcpt,),
        ).fetchall()
        assert unsub_check == []
    finally:
        conn.close()
