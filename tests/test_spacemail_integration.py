"""Focused regression tests for Spacemail SMTP/IMAP integration, quotas, and Control Room status."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from leadforge.control_room_api import create_control_room_router
from leadforge.operational import owner, scheduler, store as persistence
from leadforge.operational.provider import SPACEMAIL_HOST, Provider, provider_label, spacemail_submission
from leadforge.operational.store import Denied, OperationalStore
from leadforge.pipeline import monitor
from leadforge.pipeline.workspace import WorkspaceStore


def test_spacemail_provider_profile_validation(tmp_path):
    secret = tmp_path / "smtp.secret"
    secret.write_text("dummy-test-value\n", encoding="utf-8")
    secret.chmod(0o600)

    assert spacemail_submission(SPACEMAIL_HOST) is True
    assert provider_label(SPACEMAIL_HOST) == "Spacemail"
    assert provider_label("smtp.gmail.com") == "Gmail"

    smtp = Provider(
        protocol="smtp",
        account="hello@orviontech.xyz",
        hostname=SPACEMAIL_HOST,
        address="198.177.121.32",
        port=465,
        tls="implicit",
        auth="password",
        secret_file=secret,
    )
    assert smtp.login_account == "hello@orviontech.xyz"

    imap = Provider(
        protocol="imap",
        account="hello@orviontech.xyz",
        hostname=SPACEMAIL_HOST,
        address="198.177.121.32",
        port=993,
        tls="implicit",
        auth="password",
        secret_file=secret,
        folders=(
            ("inbox", "INBOX"),
            ("sent", "Sent"),
            ("spam", "Spam"),
            ("all_mail", "Archive"),
            ("trash", "Trash"),
        ),
    )
    assert dict(imap.folders)["sent"] == "Sent"

    with pytest.raises(Denied):
        Provider(
            protocol="smtp",
            account="hello@orviontech.xyz",
            hostname=SPACEMAIL_HOST,
            address="198.177.121.32",
            port=587,
            tls="starttls",
            auth="password",
            secret_file=secret,
        )


def test_imap_folder_discovery_and_mailbox_namespacing():
    fake_imap = MagicMock()
    fake_imap.list.return_value = (
        "OK",
        [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Sent) "/" "Sent"',
            b'(\\HasNoChildren \\Junk) "/" "Spam"',
            b'(\\HasNoChildren \\Trash) "/" "Trash"',
            b'(\\HasNoChildren \\Archive) "/" "Archive"',
        ],
    )
    folders = monitor.discover_imap_folders(fake_imap)
    assert folders["inbox"] == "INBOX"
    assert folders["sent"] == "Sent"
    assert folders["spam"] == "Spam"
    assert folders["trash"] == "Trash"
    assert folders["archive"] == "Archive"

    # Gmail keeps legacy folder key; Spacemail is namespaced by account
    assert monitor._folder_key("imap.gmail.com", "orvionstudio.co@gmail.com") == "INBOX"
    assert monitor._folder_key(SPACEMAIL_HOST, "hello@orviontech.xyz") == "hello@orviontech.xyz:INBOX"


def test_owner_migration_preserves_history_and_enforces_spacemail_trial_quota(tmp_path):
    ws = WorkspaceStore(tmp_path / "ws.db")
    ws.initialize()
    src = scheduler.create_sandbox(tmp_path / "cand.db", daily_cap=5)
    src.suppress("email", "bounce@example.org", "HARD_BOUNCE_5XX", evidence="old bounce")

    gmail_db = tmp_path / "gmail_owner.db"
    owner.create(
        gmail_db,
        draft_db=ws.path,
        sender="hello@orviontech.xyz",
        login="orvionstudio.co@gmail.com",
        daily_cap=20,
        exclusions_from=src.path,
        smtp_host="smtp.gmail.com",
    )
    gmail_store = OperationalStore(gmail_db)
    gmail_before = gmail_store.status()

    sm_db = tmp_path / "spacemail_owner.db"
    owner.create(
        sm_db,
        draft_db=ws.path,
        sender="hello@orviontech.xyz",
        login="hello@orviontech.xyz",
        daily_cap=20,
        exclusions_from=gmail_db,
        smtp_host=SPACEMAIL_HOST,
    )
    sm_store = OperationalStore(sm_db)
    sm_status = scheduler.status(sm_store)

    assert gmail_store.status() == gmail_before
    assert sm_status["stopped"] is True
    assert sm_status["delivery"]["authentication"] == "unverified"
    assert sm_status["delivery"]["suppressed_addresses"] == 1
    assert owner._settings(sm_store)["smtp_host"] == SPACEMAIL_HOST
    assert owner._settings(sm_store)["login"] == "hello@orviontech.xyz"

    # Verify Spacemail quota metadata and trial cap enforcement
    quota = owner.provider_quota(SPACEMAIL_HOST, trial=True)
    assert quota["hourly_cap"] == 20
    assert quota["auto_fallback"] is False
    now = persistence._now()
    with sqlite3.connect(sm_db) as db:
        for i in range(20):
            mid = f"msg-{i}@orviontech.xyz"
            db.execute("INSERT INTO messages(id, recipient, historical) VALUES (?, ?, 1)", (mid, f"r{i}@example.org"))
            db.execute("INSERT INTO acceptances(message_id, accepted_at, evidence) VALUES (?, ?, 'SMTP 250')", (mid, now - 60))
        db.commit()
    with pytest.raises(Denied, match="hourly quota"):
        owner._check_hourly_quota(sm_store, SPACEMAIL_HOST, now=now, trial=True)


def test_spacemail_diagnostic_send_and_no_gmail_fallback(tmp_path, monkeypatch):
    ws = WorkspaceStore(tmp_path / "ws.db")
    ws.initialize()
    env_file = tmp_path / ".env"
    env_file.write_text("SPACEMAIL_PASSWORD=test-only-not-real\n", encoding="utf-8")
    env_file.chmod(0o600)
    cand = scheduler.create_sandbox(tmp_path / "cand.db", daily_cap=5)
    owner_db = tmp_path / "owner.db"
    owner.create(
        owner_db,
        draft_db=ws.path,
        sender="hello@orviontech.xyz",
        login="hello@orviontech.xyz",
        daily_cap=20,
        exclusions_from=cand.path,
        smtp_host=SPACEMAIL_HOST,
    )

    captured = {}

    class FakeSMTP:
        def __init__(self, host, port, context=None, timeout=20):
            captured["host"] = host
            captured["port"] = port
            self.sock = SimpleNamespace(version=lambda: "TLSv1.3")
            self.final_response = (250, b"2.0.0 Ok: queued as TEST123")

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def ehlo(self, name):
            captured["ehlo"] = name

        def login(self, user, pwd):
            captured["login"] = user

        def send_message(self, msg, from_addr=None, to_addrs=None):
            captured["from_header"] = str(msg["From"])
            captured["reply_to"] = str(msg["Reply-To"])
            captured["subject"] = str(msg["Subject"])
            captured["body"] = msg.get_content()
            captured["envelope_from"] = from_addr
            captured["to_addrs"] = to_addrs

    monkeypatch.setattr(monitor.smtplib, "SMTP_SSL", FakeSMTP)
    imap = MagicMock()
    imap.list.return_value = ("OK", [b'(\\Sent) "/" "Sent"'])
    imap.append.return_value = ("OK", [b"appended"])
    fake_imap = MagicMock()
    fake_imap.return_value.__enter__.return_value = imap
    monkeypatch.setattr(monitor.imaplib, "IMAP4_SSL", fake_imap)
    monkeypatch.delenv("LEADFORGE_STRICT_OFFLINE", raising=False)
    res = monitor.send_authorized_diagnostic(
        ws,
        to_email="markusmax360@gmail.com",
        authorization_ref="unit-test-auth",
        env_file=env_file,
        owner_db=owner_db,
    )
    assert res["provider"] == "Spacemail"
    assert res["smtp_host"] == SPACEMAIL_HOST
    assert res["smtp_port"] == 465
    assert res["tls_version"] == "TLSv1.3"
    assert res["smtp_code"] == 250
    assert res["sent_folder_appended"] and res["sent_folder"] == "Sent"
    assert fake_imap.call_args.args == (SPACEMAIL_HOST, 993)
    assert res["message_id"].encode() in imap.append.call_args.args[-1]
    assert res["envelope_sender"] == "hello@orviontech.xyz"
    assert res["reply_to"] == "hello@orviontech.xyz"
    assert "Saral Banker | OrvionTech" in captured["from_header"]
    assert captured["from_header"].endswith("<hello@orviontech.xyz>")
    assert captured["subject"] == monitor.DEFAULT_SPACEMAIL_DIAGNOSTIC_SUBJECT
    assert "Regards,\nSaral Banker\nOrvionTech" in captured["body"]
    assert "duration_seconds" in res

    # Failure must raise rather than fall back to Gmail
    class FailingSMTP(FakeSMTP):
        def login(self, user, pwd):
            raise RuntimeError("Spacemail auth failed")

    monkeypatch.setattr(monitor.smtplib, "SMTP_SSL", FailingSMTP)
    with pytest.raises(RuntimeError, match="Spacemail auth failed"):
        monitor.send_authorized_diagnostic(
            ws,
            to_email="markusmax360@gmail.com",
            authorization_ref="unit-test-auth-2",
            env_file=env_file,
            owner_db=owner_db,
        )


def test_control_room_exposes_non_secret_mail_provider(tmp_path):
    ws = WorkspaceStore(tmp_path / "ws.db")
    ws.initialize()
    ws.set_setting("outreach.smtp_host", SPACEMAIL_HOST)
    ws.set_setting("outreach.imap_host", SPACEMAIL_HOST)
    ws.set_setting("outreach.display_name", "Saral Banker | OrvionTech")
    ws.set_setting("outreach.sender_address", "hello@orviontech.xyz")
    ws.set_setting("outreach.reply_to", "hello@orviontech.xyz")
    ws.set_setting("outreach.envelope_sender", "hello@orviontech.xyz")
    ws.set_setting("outreach.login", "hello@orviontech.xyz")
    ws.set_setting("outreach.provider_plan", "trial")

    app = FastAPI()
    app.include_router(create_control_room_router(workspace_db=ws.path))
    with TestClient(app) as client:
        for path in ("/api/control-room/health", "/api/control-room/overview", "/api/control-room/settings"):
            data = client.get(path).json()
            mp = data["mail_provider"]
            assert mp["provider"] == "Spacemail"
            assert mp["smtp_host"] == SPACEMAIL_HOST
            assert mp["smtp_port"] == 465
            assert mp["imap_host"] == SPACEMAIL_HOST
            assert mp["imap_port"] == 993
            assert mp["from_display"] == "Saral Banker | OrvionTech <hello@orviontech.xyz>"
            assert mp["reply_to"] == "hello@orviontech.xyz"
            assert mp["envelope_sender"] == "hello@orviontech.xyz"
            assert mp["auto_fallback"] is False
            assert mp["quota"]["hourly_cap"] == 20
            assert "password" not in json.dumps(mp).lower()
