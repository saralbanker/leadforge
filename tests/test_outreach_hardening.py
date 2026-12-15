import pytest
from unittest.mock import patch
from leadforge.database import get_db_connection, initialize_database, uuidv7
from leadforge.outreach.deliverer import SMTPEmailDeliverer
from leadforge.quarantine import QuarantinedExecutionPathError
from leadforge.outreach.dry_run import build_dry_run_report
from leadforge.outreach.generator import compile_compliance_footer
from leadforge.repositories.settings import SQLiteSettingsRepository, SettingsCache


@pytest.fixture(autouse=True)
def setup_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_outreach_hardening.db"
    monkeypatch.setattr("leadforge.database.DB_PATH", db_file)
    initialize_database()


def test_ph001_quarantined_legacy_smtp_cannot_send_or_retry():
    deliverer = SMTPEmailDeliverer()
    with patch.object(deliverer, "_connect_and_send") as transport, patch("time.sleep") as pause:
        with pytest.raises(QuarantinedExecutionPathError):
            deliverer.send_email("test@example.test", "Fixture subject", "Fixture body")
        transport.assert_not_called()
        pause.assert_not_called()


def test_ph002_legacy_settings_and_drafts_cannot_enable_delivery():
    repo = SQLiteSettingsRepository()
    repo.set("outreach.daily_send_limit", "2")

    conn = get_db_connection()
    cursor = conn.cursor()

    # Clear existing drafts
    cursor.execute("DELETE FROM email_drafts")
    conn.commit()

    # Create 4 APPROVED drafts using existing or new opportunity
    cursor.execute("SELECT id FROM opportunities LIMIT 1")
    opp_row = cursor.fetchone()

    if opp_row:
        opp_id = opp_row[0]
    else:
        biz_id = uuidv7()
        opp_id = uuidv7()
        cursor.execute(
            "INSERT INTO businesses (id, name, normalized_name) VALUES (?, 'Test Business', 'test business')",
            (biz_id,),
        )
        cursor.execute(
            "INSERT INTO opportunities (id, business_id, title, score, pipeline_stage) VALUES (?, ?, 'Test Opportunity', 75.0, 'QUALIFICATION')",
            (opp_id, biz_id),
        )
        conn.commit()

    # Create 4 APPROVED drafts
    for i in range(4):
        draft_id = uuidv7()
        cursor.execute(
            """
            INSERT INTO email_drafts (id, opportunity_id, campaign_name, recipient_email, subject, body, status, created_at, updated_at)
            VALUES (?, ?, 'Campaign A', ?, 'Subj', 'Body', 'APPROVED', '2026-07-21T00:00:00Z', '2026-07-21T00:00:00Z')
            """,
            (draft_id, opp_id, f"lead{i}@example.com"),
        )
    conn.commit()
    conn.close()

    deliverer = SMTPEmailDeliverer()

    with patch("leadforge.outreach.deliverer.SMTP_CONFIGURED", True):
        with patch.object(deliverer, "send_email") as mock_send:
            with pytest.raises(QuarantinedExecutionPathError):
                deliverer.send_approved_drafts()
            mock_send.assert_not_called()

    conn = get_db_connection()
    assert conn.execute("SELECT COUNT(*) FROM email_drafts WHERE status='APPROVED'").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM email_drafts WHERE status='SENT'").fetchone()[0] == 0
    conn.close()


def test_ph002_quarantined_legacy_dispatch_preserves_suppressed_draft():
    repo = SQLiteSettingsRepository()
    repo.set("outreach.daily_send_limit", "10")
    conn = get_db_connection()
    cursor = conn.cursor()
    biz_id, opp_id, draft_id = uuidv7(), uuidv7(), uuidv7()
    cursor.execute("INSERT INTO businesses (id, name, normalized_name, is_suppressed) VALUES (?, ?, ?, 1)", (biz_id, "No Contact", "no contact"))
    cursor.execute("INSERT INTO opportunities (id, business_id, title, score, pipeline_stage) VALUES (?, ?, ?, 75, 'QUALIFICATION')", (opp_id, biz_id, "No send"))
    cursor.execute("INSERT INTO email_drafts (id, opportunity_id, campaign_name, recipient_email, subject, body, status) VALUES (?, ?, ?, ?, ?, ?, 'APPROVED')", (draft_id, opp_id, "Test", "stop@example.com", "Subject", "Body"))
    conn.commit()
    conn.close()

    deliverer = SMTPEmailDeliverer()
    with patch.object(deliverer, "send_email") as send_email:
        with pytest.raises(QuarantinedExecutionPathError):
            deliverer.send_approved_drafts()
        send_email.assert_not_called()

    conn = get_db_connection()
    row = conn.execute("SELECT status, error_message FROM email_drafts WHERE id = ?", (draft_id,)).fetchone()
    conn.close()
    assert row["status"] == "APPROVED"
    assert row["error_message"] is None


def test_pre_send_dry_run_reports_eligibility_without_sending(monkeypatch):
    repo = SQLiteSettingsRepository()
    repo.set("outreach.daily_send_limit", "2")
    conn = get_db_connection()
    cursor = conn.cursor()
    biz_id, opp_id, draft_id = uuidv7(), uuidv7(), uuidv7()
    cursor.execute("INSERT INTO businesses (id, name, normalized_name) VALUES (?, ?, ?)", (biz_id, "Dry Run", "dry run"))
    cursor.execute("INSERT INTO opportunities (id, business_id, title, score, pipeline_stage) VALUES (?, ?, ?, 75, 'QUALIFICATION')", (opp_id, biz_id, "Dry run"))
    cursor.execute("INSERT INTO email_drafts (id, opportunity_id, campaign_name, recipient_email, subject, body, status) VALUES (?, ?, ?, ?, ?, ?, 'APPROVED')", (draft_id, opp_id, "Test", "ready@example.com", "Subject", "Body"))
    conn.commit()
    conn.close()

    async def mx_ok(self, domain):
        return domain == "example.com"

    monkeypatch.setattr("leadforge.enrichment.aggregator.EmailCandidateAggregator._check_domain_has_mx", mx_ok)
    report = __import__("asyncio").run(build_dry_run_report([draft_id]))
    assert report["approved"] == 1
    assert report["mx_pass"] == 1
    assert report["eligible"] == 1
    assert report["effective_send_count"] == 1
    assert get_db_connection().execute("SELECT status FROM email_drafts WHERE id = ?", (draft_id,)).fetchone()["status"] == "APPROVED"

def test_ph003_compliance_footer_compilation():
    """PH-003: Verifies compliance footer is built dynamically from settings."""
    repo = SQLiteSettingsRepository()
    repo.set("outreach.footer_company_name", "Acme Growth Consultants")
    repo.set("outreach.footer_website", "https://acmegrowth.com")
    repo.set("outreach.footer_opt_out_text", "Reply STOP to unsubscribe.")

    cache = SettingsCache()
    footer = compile_compliance_footer(cache)

    assert "Acme Growth Consultants" in footer
    assert "https://acmegrowth.com" in footer
    assert "Reply STOP to unsubscribe." in footer
    assert "---" in footer


def test_ph004_delivery_metrics_endpoint():
    """PH-004: Verifies FastAPI GET /api/outreach/metrics endpoint output structure."""
    from fastapi.testclient import TestClient
    from leadforge.server import app

    client = TestClient(app)
    response = client.get("/api/outreach/metrics")
    assert response.status_code == 200
    data = response.json()

    assert "sent_today" in data
    assert "failed_today" in data
    assert "approved_waiting" in data
    assert "pending_approval" in data
    assert "daily_send_limit" in data
    assert isinstance(data["sent_today"], int)
    assert isinstance(data["daily_send_limit"], int)


def test_opt_out_suppression_prevents_draft_generation_via_table_and_business():
    """Suppressed businesses and unsubscribed email addresses reject draft generation before Ollama hook generation."""
    from fastapi.testclient import TestClient
    from leadforge.server import app

    client = TestClient(app)
    conn = get_db_connection()
    cursor = conn.cursor()

    # A category matching the sole active manufacturer campaign is required
    # so routing succeeds and the opt-out check (which runs AFTER routing in
    # generate_draft) is what actually gets exercised - otherwise a business
    # with no matching category 422s on "No campaign matches" first.
    bt_id = uuidv7()
    cursor.execute("INSERT OR IGNORE INTO business_types (id, name) VALUES (?, 'Manufacturers')", (bt_id,))
    cursor.execute("SELECT id FROM business_types WHERE name = 'Manufacturers'")
    bt_id = cursor.fetchone()[0]

    b_id1 = uuidv7()
    opp_id1 = uuidv7()
    cursor.execute(
        "INSERT INTO businesses (id, name, normalized_name, contact_email, is_suppressed, business_type_id) VALUES (?, ?, ?, ?, 1, ?)",
        (b_id1, "Suppressed Direct", "suppressed direct", "optout1@example.com", bt_id),
    )
    cursor.execute(
        "INSERT INTO opportunities (id, business_id, title, score, pipeline_stage) VALUES (?, ?, ?, 75, 'QUALIFICATION')",
        (opp_id1, b_id1, "Opp 1"),
    )

    b_id2 = uuidv7()
    opp_id2 = uuidv7()
    cursor.execute(
        "INSERT INTO businesses (id, name, normalized_name, contact_email, is_suppressed, business_type_id) VALUES (?, ?, ?, ?, 0, ?)",
        (b_id2, "Suppressed In Table", "suppressed in table", "unsub2@example.com", bt_id),
    )
    cursor.execute(
        "INSERT INTO opportunities (id, business_id, title, score, pipeline_stage) VALUES (?, ?, ?, 75, 'QUALIFICATION')",
        (opp_id2, b_id2, "Opp 2"),
    )
    cursor.execute(
        "INSERT OR IGNORE INTO unsubscribe_suppressions (id, email, reason, created_at) VALUES (?, ?, 'User opt-out', '2026-09-20T00:00:00Z')",
        (uuidv7(), "unsub2@example.com"),
    )
    conn.commit()
    conn.close()

    res1 = client.post("/api/outreach/drafts/generate", json={"opportunity_id": opp_id1})
    assert res1.status_code == 422
    assert "Opt-Out Guard" in res1.json()["detail"]

    res2 = client.post("/api/outreach/drafts/generate", json={"opportunity_id": opp_id2})
    assert res2.status_code == 422
    assert "Opt-Out Guard" in res2.json()["detail"]

