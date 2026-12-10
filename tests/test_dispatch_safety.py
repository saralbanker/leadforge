"""Operational safety & failure-mode tests for V2 8-gate dispatch (ACC-01..ACC-06)."""

from __future__ import annotations

import csv
import fcntl
import hashlib
import json
import smtplib
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import e1_lib as L  # noqa: E402
import e1_send as S  # noqa: E402
from leadforge.outreach.deliverer import (  # noqa: E402
    DispatchAuthorization,
    SMTPEmailDeliverer,
    SendGateRefused,
)
from leadforge.quarantine import QuarantinedExecutionPathError  # noqa: E402


def _sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _init_truth_repo(
    tmp_path: Path,
    *,
    now: datetime,
    include_stop: bool = False,
    include_valid_auth: bool = True,
    expired_auth: bool = False,
    wrong_list_hash: bool = False,
    wrong_tpl_hash: bool = False,
    blocking_quarantine: int = 0,
    reconcile_age_hours: float = 1.0,
    extra_dnc_rows: list[list[str]] | None = None,
    prior_sends: list[list[str]] | None = None,
    prior_attempts: list[list[str]] | None = None,
    extra_events: list[list[str]] | None = None,
) -> tuple[Path, Path]:
    truth = tmp_path / "truth"
    app_root = tmp_path / "app"
    (app_root / "scripts" / "systemd").mkdir(parents=True)
    truth.mkdir()
    (truth / "cohorts").mkdir()
    (truth / "templates").mkdir()

    subprocess.run(["git", "init", "-q", str(truth)], check=True)
    subprocess.run(["git", "-C", str(truth), "config", "user.email", "test@local"], check=True)
    subprocess.run(["git", "-C", str(truth), "config", "user.name", "Test"], check=True)

    list_path = truth / "cohorts" / "E1_TEST.list.csv"
    with list_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(S.LIST_COLS)
        w.writerow([
            "biz-1", "Acme Pumps", "industrial pumps", "Ahmedabad", "Hello,",
            "sales@acmepumps.in", "role", "https://acmepumps.in/contact", "",
            "your contact page shows an enquiry form", "https://acmepumps.in/contact",
            "0", "0",
        ])

    t1 = truth / "templates" / "E1_TEST_T1.txt"
    t2 = truth / "templates" / "E1_TEST_T2.txt"
    t3 = truth / "templates" / "E1_TEST_T3.txt"
    t1.write_text("Subject: {Company} enquiry check\n\n{greeting}\nSaw {observation}.\n", encoding="utf-8")
    t2.write_text("{greeting}\nFollowing up on {product}.\n", encoding="utf-8")
    t3.write_text("{greeting}\nLast note for {Company}.\n", encoding="utf-8")

    list_sha = _sha_file(list_path)
    t1_sha = _sha_file(t1)
    t2_sha = _sha_file(t2)
    t3_sha = _sha_file(t3)

    (truth / "cohorts" / "E1_TEST.md").write_text(
        "```freeze\n"
        "cohort: E1_TEST\n"
        "n: 1\n"
        f"list_sha256: {list_sha}\n"
        f"t1_sha256: {t1_sha}\n"
        f"t2_sha256: {t2_sha}\n"
        f"t3_sha256: {t3_sha}\n"
        "sender: orvionstudio.co@gmail.com\n"
        "tz: Asia/Kolkata\n"
        "window_days: mon,tue,wed,thu,fri,sat,sun\n"
        "window_start: 00:00\n"
        "window_end: 23:59\n"
        "t1_per_day: 5\n"
        "total_per_day: 10\n"
        "t2_offset_days: 3\n"
        "t3_offset_days: 7\n"
        "send_delay_seconds: 0-0\n"
        "start_date: 2026-10-01\n"
        "max_reconcile_age_hours: 24\n"
        "```\n",
        encoding="utf-8",
    )

    with (truth / "sends.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(L.SENDS_COLS)
        for row in prior_sends or []:
            w.writerow(row)

    with (truth / "attempts.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(L.ATTEMPTS_COLS)
        for row in prior_attempts or []:
            w.writerow(row)

    with (truth / "events.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(L.EVENTS_COLS)
        for row in extra_events or []:
            w.writerow(row)

    with (truth / "dnc.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(L.DNC_COLS)
        for row in extra_dnc_rows or []:
            w.writerow(row)

    reconcile_ts = (now - timedelta(hours=reconcile_age_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (truth / "reconcile_state.json").write_text(
        json.dumps(
            {
                "ts_utc": reconcile_ts,
                "epoch": "2026-10-08T10:09:44Z",
                "sent_checked": 0,
                "ledger_rows": len(prior_sends or []),
                "mismatches": [],
                "blocking_quarantine": blocking_quarantine,
                "new_events": 0,
            }
        ) + "\n",
        encoding="utf-8",
    )

    inv_ts = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    issued_ts = (now - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    expires_ts = (now + timedelta(hours=-1 if expired_auth else 4)).strftime("%Y-%m-%dT%H:%M:%SZ")

    lines = [
        "# Decisions",
        "LAUNCH: E1_TEST T1 T2 ALL",
        f"INVALIDATE_LAUNCH: prior_to={inv_ts} reason=incident-recovery",
    ]
    if include_stop:
        lines.append(f"STOP: {issued_ts} safety-hold")
    elif include_valid_auth:
        auth_obj = {
            "launch_id": "auth_v2_001",
            "cohort_id": "E1_TEST",
            "steps": [1, 2, 3],
            "batch_id": "batch_01",
            "list_sha256": ("0" * 64) if wrong_list_hash else list_sha,
            "template_hashes": {
                "1": ("1" * 64) if wrong_tpl_hash else t1_sha,
                "2": t2_sha,
                "3": t3_sha,
            },
            "max_batch_cap": 5,
            "daily_cap": 10,
            "allowed_window_ist": "00:00-23:59",
            "issued_at_utc": issued_ts,
            "expires_at_utc": expires_ts,
        }
        lines.append(f"LAUNCH_AUTH: {json.dumps(auth_obj)}")

    (truth / "decisions.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(truth), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(truth), "commit", "-q", "-m", "init"], check=True)
    return truth, app_root


class _FakeDeliverer:
    def __init__(self, *, fail_exc: Exception | None = None, from_email: str = "orvionstudio.co@gmail.com"):
        self.from_email = from_email
        self.fail_exc = fail_exc
        self.calls: list[dict] = []

    def dispatch_authorized_email(self, *, to_email, subject, body, auth, in_reply_to=None, references=None, now_utc=None):
        self.calls.append({"to": to_email, "auth": auth})
        if self.fail_exc is not None:
            raise self.fail_exc
        return "<msg-001@orviontech.xyz>"


def test_acc01_network_isolation_blocks_live_mail_and_sockets(strict_network_isolation):
    """ACC-01: Live SMTP/IMAP and external sockets fail closed under network isolation."""
    import imaplib

    with pytest.raises(ConnectionRefusedError):
        smtplib.SMTP("smtp.gmail.com", 587)
    with pytest.raises(ConnectionRefusedError):
        imaplib.IMAP4_SSL("imap.gmail.com", 993)
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("93.184.216.34", 443), timeout=1)


def test_quarantined_legacy_deliverer_methods_stay_blocked():
    """P0-4 quarantine remains active on un-gated send_email and send_approved_drafts."""
    d = SMTPEmailDeliverer()
    with pytest.raises(QuarantinedExecutionPathError):
        d.send_email("x@example.com", "subj", "body")
    with pytest.raises(QuarantinedExecutionPathError):
        d.send_approved_drafts()


def test_acc02_crash_recovery_blocks_duplicate_after_initiated_write(tmp_path):
    """ACC-02: Crash leaving `initiated` row in attempts.csv blocks re-send until reconciled."""
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    prior_attempts = [[
        "att_crashed_1", "2026-12-10T09:50:00Z", "E1_TEST", "biz-1",
        "sales@acmepumps.in", "1", "initiated", "", "", "",
    ]]
    truth, app_root = _init_truth_repo(tmp_path, now=now, prior_attempts=prior_attempts)
    deliv = _FakeDeliverer()

    rc = S.main(
        ["--cohort", "E1_TEST", "--live"],
        truth=truth,
        now_fn=lambda: now,
        sleep_fn=lambda _: None,
        input_fn=lambda _: "SEND 1",
        deliverer_factory=lambda: deliv,
        app_root=app_root,
    )
    assert rc == 0
    assert deliv.calls == []
    assert len(L.read_rows(truth / "sends.csv")) == 0


def test_acc03_concurrent_dispatch_lock_prevents_double_send(tmp_path):
    """ACC-03: Holding e1_send.lock causes concurrent live invocation to exit 2 cleanly."""
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    truth, app_root = _init_truth_repo(tmp_path, now=now)
    deliv = _FakeDeliverer()

    lock_f = open(truth / ".git" / "e1_send.lock", "w", encoding="utf-8")
    fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        rc = S.main(
            ["--cohort", "E1_TEST", "--live"],
            truth=truth,
            now_fn=lambda: now,
            sleep_fn=lambda _: None,
            input_fn=lambda _: "SEND 1",
            deliverer_factory=lambda: deliv,
            app_root=app_root,
        )
        assert rc == 2
        assert deliv.calls == []
    finally:
        fcntl.flock(lock_f, fcntl.LOCK_UN)
        lock_f.close()


def test_acc04_ambiguous_smtp_outcome_marks_ambiguous_and_blocks_retry(tmp_path, monkeypatch):
    """ACC-04: Post-DATA disconnect raises AmbiguousDeliveryError, marks ambiguous, never retries."""
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    truth, app_root = _init_truth_repo(tmp_path, now=now)

    # Real deliverer with mocked smtplib.SMTP throwing post-DATA disconnect
    class _DisconnectingSMTP:
        def __init__(self, *a, **kw):
            pass

        def ehlo(self):
            pass

        def starttls(self, context=None):
            pass

        def login(self, u, p):
            pass

        def sendmail(self, frm, to, payload):
            raise smtplib.SMTPServerDisconnected("EOF after DATA")

        def quit(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP", _DisconnectingSMTP)
    monkeypatch.setenv("SMTP_HOST", "smtp.mock.local")
    monkeypatch.setenv("SMTP_USERNAME", "orvionstudio.co@gmail.com")
    monkeypatch.setenv("SMTP_PASSWORD", "test-secret")
    monkeypatch.setenv("SMTP_FROM_EMAIL", "orvionstudio.co@gmail.com")

    rc = S.main(
        ["--cohort", "E1_TEST", "--live"],
        truth=truth,
        now_fn=lambda: now,
        sleep_fn=lambda _: None,
        input_fn=lambda _: "SEND 1",
        deliverer_factory=SMTPEmailDeliverer,
        app_root=app_root,
    )
    assert rc == 3
    attempts = L.read_attempts(truth / "attempts.csv")
    assert [a["status"] for a in attempts] == ["initiated", "ambiguous"]
    assert attempts[1]["error_class"] == "AmbiguousDeliveryError"
    assert len(L.read_rows(truth / "sends.csv")) == 0

    # Subsequent live invocation refuses re-send while ambiguous attempt remains
    rc2 = S.main(
        ["--cohort", "E1_TEST", "--live"],
        truth=truth,
        now_fn=lambda: now,
        sleep_fn=lambda _: None,
        input_fn=lambda _: "SEND 1",
        deliverer_factory=SMTPEmailDeliverer,
        app_root=app_root,
    )
    assert rc2 == 0
    assert len(L.read_attempts(truth / "attempts.csv")) == 2


def test_acc05_stale_launch_stop_expired_stale_reconcile_and_quarantine_block(tmp_path):
    """ACC-05: Historical Oct LAUNCH, active STOP, expired auth, mismatched hashes, stale reconcile, or blocking_quarantine > 0 refuse dispatch."""
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)

    cases = [
        {"include_valid_auth": False},      # historical LAUNCH: invalidated
        {"include_stop": True},             # STOP active
        {"expired_auth": True},             # expired launch_id
        {"wrong_list_hash": True},          # list_sha256 mismatch
        {"wrong_tpl_hash": True},           # template_sha256 mismatch
        {"reconcile_age_hours": 30.0},      # stale reconcile
        {"blocking_quarantine": 1},         # blocking quarantine > 0
    ]
    for kwargs in cases:
        sub = tmp_path / f"case_{len(list(tmp_path.iterdir()))}"
        sub.mkdir()
        truth, app_root = _init_truth_repo(sub, now=now, **kwargs)
        deliv = _FakeDeliverer()
        rc = S.main(
            ["--cohort", "E1_TEST", "--live"],
            truth=truth,
            now_fn=lambda: now,
            sleep_fn=lambda _: None,
            input_fn=lambda _: "SEND 1",
            deliverer_factory=lambda: deliv,
            app_root=app_root,
        )
        assert rc == 2, f"Expected refusal for {kwargs}"
        assert deliv.calls == []

    # Direct deliverer gate check also refuses incomplete DispatchAuthorization
    with pytest.raises(SendGateRefused):
        SMTPEmailDeliverer().dispatch_authorized_email(
            to_email="a@b.com",
            subject="s",
            body="b",
            auth=DispatchAuthorization(
                cohort_id="E1_TEST",
                launch_id="",
                step=1,
                batch_id="b1",
                attempt_id="att1",
                list_sha256="a" * 64,
                template_sha256="b" * 64,
                expires_at_utc=now + timedelta(hours=1),
                stop_inactive=True,
                dnc_and_prior_ok=True,
                reconcile_fresh_and_clear=True,
                attempt_lock_acquired=True,
                caps_ok=True,
                in_window_ok=True,
            ),
        )


def test_acc06_dnc_vs_prior_contact_separation(tmp_path):
    """ACC-06: Permanent DNC (incl. 5.7.1 bounce) blocks T1/T2; PRIOR_SENT blocks T1 only without UNSUBSCRIBE."""
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)

    # 1. Permanent DNC via 5.7.1 DSN_FAILED event blocks even if prior T1 was sent
    prior_t1 = [[
        "2026-12-01T10:00:00Z", "E1_TEST", "biz-1", "sales@acmepumps.in", "1",
        "<t1@orviontech.xyz>", "", "Subj", "orvionstudio.co@gmail.com", "a" * 64, "b" * 64,
    ]]
    bounce_ev = [[
        "ev_bounce_1", "2026-12-01T10:01:00Z", "DSN_FAILED", "biz-1", "sales@acmepumps.in",
        "t1@orviontech.xyz", "dsn_original_message_id", "failed", "5.7.1",
        "mailer-daemon@googlemail.com", "Delivery Status Notification", "",
    ]]
    truth1, _ = _init_truth_repo(tmp_path / "c1", now=now, prior_sends=prior_t1, extra_events=bounce_ev)
    c1, errs1 = S.preflight(truth1, "E1_TEST", now, False, truth1)
    assert any("permanent DNC" in e for e in errs1)

    # 2. PRIOR_SENT-only in dnc.csv blocks T1 in another cohort, WITHOUT blocking T2 if T1 was sent in E1_TEST
    prior_sent_dnc = [["email", "sales@acmepumps.in", "PRIOR_SENT", "sent_mailbox", "2026-10-08T10:22:59Z"]]
    truth2, _ = _init_truth_repo(tmp_path / "c2", now=now, extra_dnc_rows=prior_sent_dnc, prior_sends=prior_t1)
    c2, errs2 = S.preflight(truth2, "E1_TEST", now, False, truth2)
    assert not any("permanent DNC" in e for e in errs2)
    plan2, _ = S.plan_sends(c2, L.read_rows(truth2 / "sends.csv"), [], L.load_dnc(truth2), now)
    assert len(plan2) == 1 and plan2[0].step == 2

    # 3. PRIOR_SENT-only blocks a fresh T1 (zero sends in E1_TEST)
    truth3, _ = _init_truth_repo(tmp_path / "c3", now=now, extra_dnc_rows=prior_sent_dnc)
    c3, errs3 = S.preflight(truth3, "E1_TEST", now, False, truth3)
    assert not errs3
    plan3, skips3 = S.plan_sends(c3, [], [], L.load_dnc(truth3), now)
    assert plan3 == []
    assert skips3 and "prior contact" in skips3[0][1]
