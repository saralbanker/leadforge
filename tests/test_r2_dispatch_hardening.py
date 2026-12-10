"""Phase R2 unit & integration tests for dispatch authorization and transmission safety (D01-D06, D10, D17)."""

from __future__ import annotations

import json
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import e1_lib as L  # noqa: E402
import e1_send as S  # noqa: E402
from leadforge.outreach.deliverer import (  # noqa: E402
    DispatchAuthorization,
    SMTPEmailDeliverer,
    SendGateRefused,
)
from leadforge.quarantine import QuarantinedExecutionPathError  # noqa: E402
from leadforge.repositories.settings import SQLiteSettingsRepository  # noqa: E402
from test_dispatch_safety import _init_truth_repo  # noqa: E402

NOW = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)


def _set_smtp_env(monkeypatch, *, use_tls="true", port="587"):
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("SMTP_PORT", port)
    monkeypatch.setenv("SMTP_USERNAME", "fixture@example.test")
    monkeypatch.setenv("SMTP_PASSWORD", "fixture-only")
    monkeypatch.setenv("SMTP_USE_TLS", use_tls)
    monkeypatch.setenv("SMTP_FROM_EMAIL", "orvionstudio.co@gmail.com")


def test_r2_deliverer_refuses_caller_booleans_without_truth_and_reservation(tmp_path, monkeypatch):
    _set_smtp_env(monkeypatch)
    truth, _ = _init_truth_repo(tmp_path, now=NOW)
    deliv = SMTPEmailDeliverer()

    # 1. Missing truth_dir / message_id even with all booleans True
    with pytest.raises(SendGateRefused):
        deliv.dispatch_authorized_email(
            to_email="sales@acmepumps.in",
            subject="Subj",
            body="Body\n",
            auth=DispatchAuthorization(
                cohort_id="E1_TEST",
                launch_id="auth_v2_001",
                step=1,
                batch_id="batch_01",
                attempt_id="att_missing",
                list_sha256="a" * 64,
                template_sha256="b" * 64,
                expires_at_utc=NOW + timedelta(hours=2),
                stop_inactive=True,
                dnc_and_prior_ok=True,
                reconcile_fresh_and_clear=True,
                attempt_lock_acquired=True,
                caps_ok=True,
                in_window_ok=True,
                preflight_verified=True,
            ),
            now_utc=NOW,
        )

    # 2. Direct _connect_and_send cannot be called without verified boundary
    with pytest.raises(SendGateRefused):
        deliv._connect_and_send(None, "sales@acmepumps.in")  # type: ignore[arg-type]

    # 3. With truth_dir + reservation, mismatched body or missing lock is refused
    monkeypatch.setenv("LEADFORGE_SEND_MODE", "LIVE")
    fz = L.parse_freeze(truth / "cohorts" / "E1_TEST.md")
    L.append_row(truth / "attempts.csv", L.ATTEMPTS_COLS, {
        "attempt_id": "att_1",
        "ts_utc": "2026-12-10T09:59:00Z",
        "cohort": "E1_TEST",
        "business_id": "biz-1",
        "recipient": "sales@acmepumps.in",
        "step": "1",
        "status": "initiated",
        "message_id": "<pre-1@orviontech.xyz>",
        "error_class": "",
        "error_detail": "",
    })
    L.append_reservation(truth, {
        "attempt_id": "att_1",
        "cohort_id": "E1_TEST",
        "launch_id": "auth_v2_001",
        "batch_id": "batch_01",
        "business_id": "biz-1",
        "step": 1,
        "recipient": "sales@acmepumps.in",
        "sender": "orvionstudio.co@gmail.com",
        "subject": "Acme Pumps enquiry check",
        "message_id": "<pre-1@orviontech.xyz>",
        "in_reply_to": "",
        "references": "",
        "list_sha256": fz["list_sha256"],
        "template_sha256": fz["t1_sha256"],
        "body_sha256": L.body_sha256("Expected body\n"),
    })
    auth = DispatchAuthorization(
        cohort_id="E1_TEST",
        launch_id="auth_v2_001",
        step=1,
        batch_id="batch_01",
        attempt_id="att_1",
        list_sha256=fz["list_sha256"],
        template_sha256=fz["t1_sha256"],
        expires_at_utc=NOW + timedelta(hours=2),
        truth_dir=truth,
        message_id="<pre-1@orviontech.xyz>",
        sender="orvionstudio.co@gmail.com",
        business_id="biz-1",
        now_fn=lambda: NOW,
    )
    # Without truth_lock held -> refused
    with pytest.raises(SendGateRefused, match="truth_lock"):
        deliv.dispatch_authorized_email(
            to_email="sales@acmepumps.in",
            subject="Acme Pumps enquiry check",
            body="Expected body\n",
            auth=auth,
            now_utc=NOW,
        )
    # With truth_lock held, mismatched body -> refused
    with L.truth_lock(truth, blocking=False):
        with pytest.raises(SendGateRefused, match="reservation"):
            deliv.dispatch_authorized_email(
                to_email="sales@acmepumps.in",
                subject="Acme Pumps enquiry check",
                body="Tampered body\n",
                auth=auth,
                now_utc=NOW,
            )


def test_r2_smtp_security_tls_465_and_no_plaintext_or_db_fallback(tmp_path, monkeypatch):
    truth, _ = _init_truth_repo(tmp_path, now=NOW)
    # Plaintext SMTP refused
    _set_smtp_env(monkeypatch, use_tls="false", port="587")
    monkeypatch.setenv("LEADFORGE_SEND_MODE", "LIVE")
    with pytest.raises(SendGateRefused, match="plaintext"):
        SMTPEmailDeliverer().dispatch_authorized_email(
            to_email="sales@acmepumps.in",
            subject="s",
            body="b\n",
            auth=DispatchAuthorization(
                cohort_id="E1_TEST",
                launch_id="auth_v2_001",
                step=1,
                batch_id="batch_01",
                attempt_id="att_1",
                list_sha256="a" * 64,
                template_sha256="b" * 64,
                expires_at_utc=NOW + timedelta(hours=1),
                truth_dir=truth,
                message_id="<m@x>",
            ),
            now_utc=NOW,
        )

    # DB settings fallback refused on MVO dispatch path
    monkeypatch.delenv("SMTP_HOST", raising=False)
    repo = SQLiteSettingsRepository()
    repo.set("smtp.host", "smtp.db.local")
    repo.set("smtp.username", "dbu")
    repo.set("smtp.password", "dbp")
    repo.set("smtp.from_email", "orvionstudio.co@gmail.com")
    with pytest.raises(SendGateRefused, match="SQLite"):
        SMTPEmailDeliverer().dispatch_authorized_email(
            to_email="sales@acmepumps.in",
            subject="s",
            body="b\n",
            auth=DispatchAuthorization(
                cohort_id="E1_TEST",
                launch_id="auth_v2_001",
                step=1,
                batch_id="batch_01",
                attempt_id="att_1",
                list_sha256="a" * 64,
                template_sha256="b" * 64,
                expires_at_utc=NOW + timedelta(hours=1),
                truth_dir=truth,
                message_id="<m@x>",
            ),
            now_utc=NOW,
        )

    # Port 465 SMTP_SSL receives verified ssl_context
    ssl_contexts = []

    class _FakeSSL:
        def __init__(self, host, port, *, timeout=None, context=None):
            ssl_contexts.append(context)

        def login(self, u, p):
            pass

        def sendmail(self, frm, to, payload):
            return {}

        def quit(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP_SSL", _FakeSSL)
    monkeypatch.delenv("LEADFORGE_SEND_MODE", raising=False)
    _set_smtp_env(monkeypatch, use_tls="false", port="465")
    sent_rc = S.main(["--cohort", "E1_TEST", "--live"], truth=truth, app_root=tmp_path / "app", now_fn=lambda: NOW, input_fn=lambda _: "SEND 1")
    assert sent_rc == 0
    assert len(ssl_contexts) == 1
    assert ssl_contexts[0] is not None and ssl_contexts[0].check_hostname is True
    assert ssl_contexts[0].verify_mode == L.ssl.CERT_REQUIRED


def test_r2_preallocated_msgid_and_same_batch_freshness_and_pacing(tmp_path, monkeypatch):
    _set_smtp_env(monkeypatch)
    sent_msgs = []

    class _FakeSMTP:
        def __init__(self, *a, **kw):
            pass

        def ehlo(self):
            pass

        def starttls(self, *, context):
            pass

        def login(self, u, p):
            pass

        def sendmail(self, frm, to, payload):
            sent_msgs.append(payload)
            return {}

        def quit(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
    truth, app = _init_truth_repo(tmp_path, now=NOW)
    # Expand cohort to 2 rows and set send_delay_seconds: 30-30
    cohort_csv = truth / "cohorts" / "E1_TEST.list.csv"
    first = L.read_rows(cohort_csv)[0]
    second = dict(first, business_id="biz-2", email="buyer@other.example")
    L.append_row(cohort_csv, S.LIST_COLS, second)
    digest = L.sha256_file(cohort_csv)
    freeze_md = truth / "cohorts" / "E1_TEST.md"
    old_digest = L.parse_freeze(freeze_md)["list_sha256"]
    freeze_md.write_text(
        freeze_md.read_text().replace(old_digest, digest).replace("n: 1", "n: 2").replace("send_delay_seconds: 0-0", "send_delay_seconds: 30-30"),
        encoding="utf-8",
    )
    # Update LAUNCH_AUTH list_sha256
    dec = truth / "decisions.md"
    lines = dec.read_text().splitlines()
    rec = json.loads(lines[-1].split(": ", 1)[1])
    rec["list_sha256"] = digest
    lines[-1] = "LAUNCH_AUTH: " + json.dumps(rec)
    dec.write_text("\n".join(lines) + "\n", encoding="utf-8")
    L.git(truth, "add", "-A")
    L.git(truth, "commit", "-qm", "two rows with pacing")

    clock = [NOW]
    sleeps = []

    def advance_sleep(sec):
        sleeps.append(sec)
        clock[0] += timedelta(seconds=sec)

    # Invocation 1 sends 1 message at NOW (later than reconcile ts NOW-1h)
    rc1 = S.main(
        ["--cohort", "E1_TEST", "--live", "--limit", "1"],
        truth=truth, app_root=app, now_fn=lambda: clock[0], sleep_fn=advance_sleep, input_fn=lambda _: "SEND 1",
    )
    assert rc1 == 0
    assert len(sent_msgs) == 1
    # Verify initiated row ALREADY had the pre-allocated Message-ID!
    attempts = L.read_attempts(truth / "attempts.csv")
    assert attempts[0]["status"] == "initiated" and attempts[0]["message_id"] == attempts[1]["message_id"] != ""

    # Invocation 2 10 seconds later: must enforce remaining 20s pacing AND allow same-batch send 1 newer than reconcile
    clock[0] += timedelta(seconds=10)
    rc2 = S.main(
        ["--cohort", "E1_TEST", "--live", "--limit", "1"],
        truth=truth, app_root=app, now_fn=lambda: clock[0], sleep_fn=advance_sleep, input_fn=lambda _: "SEND 1",
    )
    assert rc2 == 0
    assert len(sent_msgs) == 2
    assert any(abs(s - 20.0) < 0.5 for s in sleeps)


def test_r2_stop_supersedes_prior_launch_auth_and_unknown_dnc_fails_closed(tmp_path):
    truth, app = _init_truth_repo(tmp_path, now=NOW)
    # Append STOP then RESUME without a fresh LAUNCH_AUTH -> old LAUNCH_AUTH must stay superseded!
    with (truth / "decisions.md").open("a", encoding="utf-8") as f:
        f.write("STOP: 2026-12-10T09:40:00Z hold\n")
        f.write("RESUME: 2026-12-10T09:45:00Z resume-without-new-auth\n")
    _, errs = S.preflight(truth, "E1_TEST", NOW, True, app)
    assert any("superseded by a subsequent STOP" in e for e in errs)

    # Unknown DNC reason fails closed
    truth2, app2 = _init_truth_repo(
        tmp_path / "u", now=NOW,
        extra_dnc_rows=[["email", "sales@acmepumps.in", "MYSTERY_BLOCK", "manual", "2026-12-10T09:00:00Z"]],
    )
    _, errs2 = S.preflight(truth2, "E1_TEST", NOW, False, app2)
    assert any("permanent DNC" in e for e in errs2)


def test_r2_narrow_e0_seed_exceptions_and_legacy_login_quarantine(tmp_path):
    truth, app = _init_truth_repo(tmp_path, now=NOW)
    # Build an E0 cohort with 2 rows: only one listed in seed_exceptions.csv
    import csv
    with (truth / "cohorts" / "E0_TEST.list.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(S.LIST_COLS)
        w.writerow(["e0-1", "Seed One", "p", "a", "Hello,", "allowed@one.example.test", "role", "https://one.example.test", "", "obs", "https://one.example.test", "0", "0"])
        w.writerow(["e0-2", "Seed Two", "p", "a", "Hello,", "blocked@two.example.test", "role", "https://two.example.test", "", "obs", "https://two.example.test", "0", "0"])
    for s, txt in ((1, "Subject: S\n\n{greeting} {Company}\n"), (2, "{greeting}\n"), (3, "{greeting}\n")):
        (truth / "templates" / f"E0_TEST_T{s}.txt").write_text(txt, encoding="utf-8")
    (truth / "cohorts" / "E0_TEST.md").write_text(
        "```freeze\n"
        "cohort: E0_TEST\nn: 2\n"
        f"list_sha256: {L.sha256_file(truth / 'cohorts' / 'E0_TEST.list.csv')}\n"
        f"t1_sha256: {L.sha256_file(truth / 'templates' / 'E0_TEST_T1.txt')}\n"
        f"t2_sha256: {L.sha256_file(truth / 'templates' / 'E0_TEST_T2.txt')}\n"
        f"t3_sha256: {L.sha256_file(truth / 'templates' / 'E0_TEST_T3.txt')}\n"
        "sender: orvionstudio.co@gmail.com\ntz: Asia/Kolkata\n"
        "window_days: mon,tue,wed,thu,fri,sat,sun\nwindow_start: 00:00\nwindow_end: 23:59\n"
        "t1_per_day: 5\ntotal_per_day: 10\nt2_offset_days: 3\nt3_offset_days: 7\n"
        "send_delay_seconds: 0-0\nstart_date: 2026-10-01\nmax_reconcile_age_hours: 24\n```\n",
        encoding="utf-8",
    )
    L.append_row(truth / "dnc.csv", L.DNC_COLS, {
        "kind": "email", "value": "allowed@one.example.test", "reason": "PRIOR_SENT", "source": "sent_mailbox", "added_utc": "2026-10-08T00:00:00Z",
    })
    L.append_row(truth / "dnc.csv", L.DNC_COLS, {
        "kind": "email", "value": "blocked@two.example.test", "reason": "PRIOR_SENT", "source": "sent_mailbox", "added_utc": "2026-10-08T00:00:00Z",
    })
    (truth / L.SEED_EXC_FILE).write_text(
        "value,authorised_by,decision_ref,added_utc\n"
        "allowed@one.example.test,founder,D-SEED-1,2026-10-09T00:00:00Z\n",
        encoding="utf-8",
    )
    L.git(truth, "add", "-A")
    L.git(truth, "commit", "-qm", "E0 cohort")

    c, errs = S.preflight(truth, "E0_TEST", NOW, False, app)
    assert not any("[1]" in e or "[2]" in e or "[6]" in e for e in errs)
    plan, skips = S.plan_sends(
        c, [], [], L.effective_dnc(L.load_dnc(truth), "E0_TEST", truth), NOW,
        seed_exceptions=L.load_seed_exceptions(truth),
    )
    assert [p.row["business_id"] for p in plan] == ["e0-1"]
    assert skips and skips[0][0] == "e0-2"

    # Legacy SMTP login helpers quarantined (D17)
    import antigravity_mail
    import daily_outreach
    with pytest.raises(QuarantinedExecutionPathError):
        daily_outreach.ensure_smtp()
    with pytest.raises(QuarantinedExecutionPathError):
        antigravity_mail.cmd_test_smtp(None)
