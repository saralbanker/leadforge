"""Scheduled outreach containment and retained compliance and validation controls."""

import os
from unittest.mock import patch

import pytest

import leadforge.database
from leadforge.database import initialize_database, get_db_connection
from leadforge.outreach.compliance import validate_postal_address
from leadforge.outreach.circuit_breaker import (
    validate_draft_content,
    trip_content_circuit_breaker,
    clear_content_circuit_breaker,
    is_content_circuit_breaker_tripped,
)
from leadforge.outreach.deliverer import SMTPEmailDeliverer
from leadforge.quarantine import QuarantinedExecutionPathError


@pytest.fixture(scope="module", autouse=True)
def setup_and_teardown(tmp_path_factory):
    database = tmp_path_factory.mktemp("scheduled-safety") / "scheduled.db"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(leadforge.database, "DB_PATH", database)
        initialize_database()
        yield


@pytest.fixture
def smtp_env():
    """Mock SMTP configuration environment."""
    with patch.dict(os.environ, {
        "SMTP_HOST": "smtp.example.com",
        "SMTP_PORT": "587",
        "SMTP_USERNAME": "testuser",
        "SMTP_PASSWORD": "testpass",
        "SMTP_FROM_EMAIL": "outreach@orvion.com",
        "SMTP_FROM_NAME": "Orvion",
        "SMTP_USE_TLS": "True",
    }), patch("leadforge.outreach.deliverer.SMTP_CONFIGURED", True), \
         patch("leadforge.outreach.deliverer.SMTP_HOST", "smtp.example.com"), \
         patch("leadforge.outreach.deliverer.SMTP_PORT", 587), \
         patch("leadforge.outreach.deliverer.SMTP_USERNAME", "testuser"), \
         patch("leadforge.outreach.deliverer.SMTP_PASSWORD", "testpass"), \
         patch("leadforge.outreach.deliverer.SMTP_FROM_EMAIL", "outreach@orvion.com"), \
         patch("leadforge.outreach.deliverer.SMTP_FROM_NAME", "Orvion"), \
         patch("leadforge.outreach.deliverer.SMTP_USE_TLS", True):
        yield


# --- 1. Compliance: Postal Address Validation ---

def test_postal_address_validation_rejects_empty_or_short():
    valid, reason = validate_postal_address("")
    assert not valid
    assert "missing or empty" in reason.lower()

    valid, reason = validate_postal_address("12 Main St")
    assert not valid
    assert "too short" in reason.lower()


def test_postal_address_validation_rejects_placeholders():
    valid, reason = validate_postal_address("123 Example Road, Testville 12345")
    assert not valid
    assert "placeholder" in reason.lower()

    valid, reason = validate_postal_address("123 Fake Street, Springfield 99999")
    assert not valid
    assert "placeholder" in reason.lower()


def test_postal_address_validation_accepts_genuine_address():
    addr = "402 Silicon Square, SG Highway, Ahmedabad, Gujarat 380054, India"
    valid, reason = validate_postal_address(addr)
    assert valid
    assert "valid" in reason.lower()

    addr_us = "Suite 500, 100 Congress Ave, Austin, TX 78701, USA"
    valid_us, _ = validate_postal_address(addr_us)
    assert valid_us


# --- 2. Content Validation & Circuit Breaker ---

def test_validate_draft_content_detects_defects():
    # Defect 1: Word count under budget (25 words)
    short_body = (
        "Hi, we notice your plant in Ahmedabad.\n\n"
        "I found your textile catalog online.\n\n"
        "Would you be open to talking?"
    )
    valid, issues = validate_draft_content(
        body=short_body,
        subject="Quick question",
        city="Ahmedabad",
        has_website=True,
        scraped_text="textile machinery parts",
    )
    assert not valid
    assert any("budget" in issue.lower() or "word count" in issue.lower() for issue in issues)

    # Defect 2: Missing contact bridge
    no_bridge_body = (
        "Hi, we notice your manufacturing operations in Ahmedabad.\n\n"
        "We help industrial suppliers automate their incoming quote workflow so your sales team never loses another high-value inquiry to a slow response.\n\n"
        "Would you be open to a brief conversation this week?"
    )
    valid2, issues2 = validate_draft_content(
        body=no_bridge_body,
        subject="textile machinery parts at ABC Corp",
        city="Ahmedabad",
        has_website=True,
        scraped_text="",
    )
    # Either word count or bridge issue
    assert not valid2

    # Defect 3: Subject line > 50 chars
    valid3, issues3 = validate_draft_content(
        body=short_body,
        subject="This is an extremely long subject line that completely exceeds fifty characters limit",
        city="Ahmedabad",
        has_website=True,
    )
    assert not valid3
    assert any("subject" in issue.lower() for issue in issues3)


def test_circuit_breaker_trip_and_clear():
    conn = get_db_connection()
    clear_content_circuit_breaker(conn)

    tripped, _ = is_content_circuit_breaker_tripped(conn)
    assert not tripped

    trip_content_circuit_breaker(conn, reason="Draft body length 68 words exceeded 40-60 budget")
    tripped, reason = is_content_circuit_breaker_tripped(conn)
    assert tripped
    assert "68 words" in reason

    clear_content_circuit_breaker(conn)
    tripped, _ = is_content_circuit_breaker_tripped(conn)
    assert not tripped
    conn.close()


@pytest.mark.parametrize("options", [{"max_sends": 2}, {"max_sends": 5, "enforce_content_validation": True}])
def test_legacy_draft_delivery_refuses_before_opening_smtp(smtp_env, options):
    deliverer = SMTPEmailDeliverer()
    with patch("smtplib.SMTP") as smtp, patch("smtplib.SMTP_SSL") as smtp_ssl:
        with pytest.raises(QuarantinedExecutionPathError, match="Un-gated SQLite draft delivery is disabled"):
            deliverer.send_approved_drafts(**options)
    smtp.assert_not_called()
    smtp_ssl.assert_not_called()
