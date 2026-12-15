"""Phase R1 unit & integration tests for mailbox reconciliation and truth integrity (D06-D11)."""

from __future__ import annotations

import csv
import email
import json
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import e1_lib as L  # noqa: E402
import e1_reconcile as R  # noqa: E402
from test_reconcile_readonly import _FakeReadOnlyImapClient, _init_truth, _make_reply_msg, _make_sent_msg  # noqa: E402

NOW = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
IDENT = "orvionstudio.co@gmail.com"


def test_r1_imap_tls_context_and_bounded_timeout(monkeypatch):
    captured = []

    class _FakeSock:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, t):
            self.timeouts.append(t)

    class _FakeIMAP:
        def __init__(self, host, port, *, ssl_context=None, timeout=None):
            self.sock = _FakeSock()
            captured.append((host, port, ssl_context, timeout, self.sock))

        def login(self, u, p):
            pass

    monkeypatch.setattr(L.imaplib, "IMAP4_SSL", _FakeIMAP)
    src = L.ImapSource(creds=("imap.example.test", "u@example.test", "pw"), timeout=15.0)
    assert len(captured) == 1
    host, port, ctx, timeout, sock = captured[0]
    assert host == "imap.example.test" and port == 993
    assert ctx.check_hostname is True
    assert ctx.verify_mode == L.ssl.CERT_REQUIRED
    assert timeout == 15.0
    assert sock.timeouts == [15.0]
    assert src.timeout == 15.0

    with pytest.raises(ValueError):
        L.ImapSource(creds=("imap.example.test", "u", "pw"), timeout=0)
    with pytest.raises(ValueError):
        L.ImapSource(creds=("imap.example.test", "u", "pw"), timeout=999)


def test_r1_per_recipient_dsn_blocks_isolated():
    msg = EmailMessage()
    msg["From"] = "mailer-daemon@googlemail.com"
    msg["To"] = IDENT
    msg["Subject"] = "Delivery Status Notification"
    msg["Message-ID"] = "<multi-dsn@googlemail.com>"
    msg["Date"] = "Thu, 10 Dec 2026 09:20:00 +0000"
    msg.make_mixed()
    msg.replace_header("Content-Type", 'multipart/report; report-type=delivery-status; boundary="BND"')

    raw = (
        "From: mailer-daemon@googlemail.com\n"
        f"To: {IDENT}\n"
        "Subject: Delivery Status Notification\n"
        "Message-ID: <multi-dsn@googlemail.com>\n"
        "Date: Thu, 10 Dec 2026 09:20:00 +0000\n"
        "MIME-Version: 1.0\n"
        'Content-Type: multipart/report; report-type=delivery-status; boundary="BND"\n\n'
        "--BND\nContent-Type: text/plain\n\nReport\n\n"
        "--BND\nContent-Type: message/delivery-status\n\n"
        "Reporting-MTA: dns; googlemail.com\n\n"
        "Final-Recipient: rfc822; other@example.test\n"
        "Action: failed\n"
        "Status: 5.1.1\n\n"
        "Final-Recipient: rfc822; target@example.test\n"
        "Action: failed\n"
        "Status: unknown\n\n"
        "--BND\nContent-Type: text/rfc822-headers\n\n"
        "Message-ID: <out-target@example.test>\n\n"
        "--BND--\n"
    )
    parsed_msg = email.message_from_string(raw)
    row = dict(zip(L.SENDS_COLS, [
        "2026-12-10T09:00:00Z", "E1_TEST", "biz-target", "target@example.test", "1",
        "<out-target@example.test>", "", "Subj", IDENT, "a" * 64, "b" * 64,
    ], strict=True))
    res = R.reconcile([row], [], [], [parsed_msg], NOW - timedelta(days=2), IDENT, NOW)
    assert res.blocking
    assert res.new_dnc == []
    assert res.new_events[0]["event_type"] == "UNCLASSIFIED_DSN"


def test_r1_conflicting_inbound_message_id_quarantined_and_preserved():
    m1 = email.message_from_bytes(_make_reply_msg(
        "dup-mid@example.test", "a@acme.test", "s1@x", "Re: Hi", "Tell me more.", "Thu, 10 Dec 2026 09:20:00 +0000",
    ))
    m2 = email.message_from_bytes(_make_reply_msg(
        "dup-mid@example.test", "b@acme.test", "s1@x", "Re: Hi", "Please unsubscribe me.", "Thu, 10 Dec 2026 09:21:00 +0000",
    ))
    row = dict(zip(L.SENDS_COLS, [
        "2026-12-10T09:00:00Z", "E1_TEST", "biz-1", "a@acme.test", "1",
        "<s1@x>", "", "Hi", IDENT, "a" * 64, "b" * 64,
    ], strict=True))
    res = R.reconcile([row], [], [], [m1, m2], NOW - timedelta(days=2), IDENT, NOW)
    assert len(res.new_events) == 2
    assert any(ev["event_type"] == "UNSUBSCRIBE" for ev in res.new_events)
    assert any(m["code"] == "CONFLICTING_MESSAGE_ID" for m in res.mismatches)
    assert any("CONFLICTING_MESSAGE_ID:" in b for b in res.blocking)


def test_r1_attempt_quarantine_triage_and_verified_sent_resolution(tmp_path):
    truth = _init_truth(tmp_path)
    # Seed an initiated attempt WITH pre-allocated Message-ID & reservation that IS in Sent,
    # and an ambiguous attempt WITHOUT Sent copy that must quarantine until explicit triage.
    body = "Hello,\nVerified body.\n"
    bhash = L.body_sha256(body)
    with (truth / "attempts.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(L.ATTEMPTS_COLS)
        w.writerow([
            "att_sent_1", "2026-12-10T09:05:00Z", "E1_STAGE1", "biz-new",
            "new@example.test", "1", "initiated", "<prealloc-1@orviontech.xyz>", "", "",
        ])
        w.writerow([
            "att_lost_2", "2026-12-10T09:05:30Z", "E1_STAGE1", "biz-lost",
            "lost@example.test", "1", "initiated", "<prealloc-2@orviontech.xyz>", "", "",
        ])
        w.writerow([
            "att_lost_2", "2026-12-10T09:06:00Z", "E1_STAGE1", "biz-lost",
            "lost@example.test", "1", "ambiguous", "<prealloc-2@orviontech.xyz>", "AmbiguousDeliveryError", "EOF",
        ])
    (truth / L.RESERVATIONS_FILE).write_text(
        json.dumps({
            "attempt_id": "att_sent_1",
            "cohort_id": "E1_STAGE1",
            "business_id": "biz-new",
            "recipient": "new@example.test",
            "step": 1,
            "sender": IDENT,
            "subject": "New check",
            "message_id": "<prealloc-1@orviontech.xyz>",
            "template_sha256": "c" * 64,
            "body_sha256": bhash,
        }) + "\n",
        encoding="utf-8",
    )

    sent_msgs = [
        _make_sent_msg("mid-jiya@orviontech.xyz", "info@jiyaenterprise.com", "Jiya check", "Hello,\nSaw your site.\n", "Mon, 26 Oct 2026 04:42:30 +0000"),
        _make_sent_msg("mid-unsub@orviontech.xyz", "buyer@exampleco.in", "Example check", "Hello,\nChecking in.\n", "Mon, 26 Oct 2026 04:43:00 +0000"),
        _make_sent_msg("mid-pos@orviontech.xyz", "founder@goodco.in", "GoodCo check", "Hello,\nFinal note.\n", "Mon, 26 Oct 2026 04:44:00 +0000"),
        _make_sent_msg("prealloc-1@orviontech.xyz", "new@example.test", "New check", body, "Thu, 10 Dec 2026 09:05:00 +0000"),
    ]
    folders = {"[Gmail]/Sent Mail": sent_msgs, "INBOX": [], "[Gmail]/Spam": [], "[Gmail]/All Mail": []}
    rc = R.main([], source=L.ImapSource(client=_FakeReadOnlyImapClient(folders)), truth=truth, now=NOW, identity=IDENT)
    assert rc == 1  # att_lost_2 is still quarantined

    latest = L.latest_attempts_by_id(L.read_attempts(truth / "attempts.csv"))
    assert latest["att_sent_1"]["status"] == "reconciled_sent"
    assert latest["att_lost_2"]["status"] == "quarantined"
    assert any(r["message_id"] == "<prealloc-1@orviontech.xyz>" for r in L.read_rows(truth / "sends.csv"))

    # Rerunning does not duplicate quarantined row
    rc2 = R.main([], source=L.ImapSource(client=_FakeReadOnlyImapClient(folders)), truth=truth, now=NOW, identity=IDENT)
    assert rc2 == 1
    assert sum(1 for r in L.read_attempts(truth / "attempts.csv") if r["attempt_id"] == "att_lost_2") == 3

    # Explicit triage transitions att_lost_2 -> reconciled_rejected and clears blocking
    R._triage_fixture_attempt(truth, "att_lost_2", "reconciled_rejected", "confirmed not in Sent", now=NOW)
    with pytest.raises(ValueError):
        R._triage_fixture_attempt(truth, "att_lost_2", "reconciled_sent", "cannot transition from terminal", now=NOW)

    rc3 = R.main([], source=L.ImapSource(client=_FakeReadOnlyImapClient(folders)), truth=truth, now=NOW, identity=IDENT)
    assert rc3 == 0


def test_r1_failed_scan_invalidates_stale_clean_reconcile_and_git_commit_ignores_unrelated_staged(tmp_path):
    truth = _init_truth(tmp_path)
    # Commit initial truth and write a clean reconcile_state.json
    L.git(truth, "add", "-A")
    L.git(truth, "commit", "-q", "-m", "seed")
    (truth / "reconcile_state.json").write_text(json.dumps({
        "schema_version": 2,
        "scan_status": "OK",
        "complete_scan": True,
        "ts_utc": "2026-12-10T09:50:00Z",
        "mismatches": [],
        "blocking_quarantine": 0,
    }) + "\n", encoding="utf-8")

    # Stage an unrelated file in git index; reconciler must NOT commit it!
    (truth / "unrelated_staged.txt").write_text("do not commit me\n", encoding="utf-8")
    L.git(truth, "add", "unrelated_staged.txt")

    sent_msgs = [
        _make_sent_msg("mid-jiya@orviontech.xyz", "info@jiyaenterprise.com", "Jiya check", "Hello,\nSaw your site.\n", "Mon, 26 Oct 2026 04:42:30 +0000"),
        _make_sent_msg("mid-unsub@orviontech.xyz", "buyer@exampleco.in", "Example check", "Hello,\nChecking in.\n", "Mon, 26 Oct 2026 04:43:00 +0000"),
        _make_sent_msg("mid-pos@orviontech.xyz", "founder@goodco.in", "GoodCo check", "Hello,\nFinal note.\n", "Mon, 26 Oct 2026 04:44:00 +0000"),
    ]
    folders = {"[Gmail]/Sent Mail": sent_msgs, "INBOX": [], "[Gmail]/Spam": [], "[Gmail]/All Mail": []}
    rc = R.main([], source=L.ImapSource(client=_FakeReadOnlyImapClient(folders)), truth=truth, now=NOW, identity=IDENT)
    assert rc == 0
    staged_still = L.git(truth, "diff", "--cached", "--name-only").stdout.strip().splitlines()
    assert staged_still == ["unrelated_staged.txt"]

    # Now simulate an incomplete scan (folder failure) -> must overwrite clean reconcile_state.json
    rc_fail = R.main(
        [],
        source=L.ImapSource(client=_FakeReadOnlyImapClient(folders, fail_folders={"[Gmail]/All Mail"})),
        truth=truth,
        now=NOW + timedelta(minutes=5),
        identity=IDENT,
    )
    assert rc_fail == 1
    st = json.loads((truth / "reconcile_state.json").read_text(encoding="utf-8"))
    assert st["complete_scan"] is False
    assert st["scan_status"] == "INCOMPLETE"
    assert st["blocking_quarantine"] > 0


def test_r1_trash_headers_checked_when_requested(tmp_path):
    truth = _init_truth(tmp_path)
    sent_msgs = [
        _make_sent_msg("mid-jiya@orviontech.xyz", "info@jiyaenterprise.com", "Jiya check", "Hello,\nSaw your site.\n", "Mon, 26 Oct 2026 04:42:30 +0000"),
        _make_sent_msg("mid-unsub@orviontech.xyz", "buyer@exampleco.in", "Example check", "Hello,\nChecking in.\n", "Mon, 26 Oct 2026 04:43:00 +0000"),
        _make_sent_msg("mid-pos@orviontech.xyz", "founder@goodco.in", "GoodCo check", "Hello,\nFinal note.\n", "Mon, 26 Oct 2026 04:44:00 +0000"),
    ]
    trash_reply = _make_reply_msg(
        "trashed-rep@goodco.in", "founder@goodco.in", "mid-pos@orviontech.xyz",
        "Re: GoodCo check", "Ignored body", "Wed, 28 Oct 2026 08:00:00 +0000",
    )
    fake = _FakeReadOnlyImapClient({
        "[Gmail]/Sent Mail": sent_msgs,
        "INBOX": [],
        "[Gmail]/Spam": [],
        "[Gmail]/All Mail": [],
        "[Gmail]/Trash": [trash_reply],
    })
    rc = R.main(["--include-trash"], source=L.ImapSource(client=fake), truth=truth, now=NOW, identity=IDENT)
    assert rc == 1
    st = json.loads((truth / "reconcile_state.json").read_text(encoding="utf-8"))
    assert st["trash_checked"] is True
    assert any("TRASH_REPLY_HEADER:" in item for item in st["blocking_items"])


def test_r1_isolated_truth_copy_repairs_jiya_dnc_and_blocks_cmp34(tmp_path):
    """Clone /home/virus/leadforge_truth to tmp_path; verify Jiya DNC repair & CMP-34 blocking without touching production."""
    prod_truth = Path("/home/virus/leadforge_truth")
    if not prod_truth.exists():
        pytest.skip("authoritative truth directory unavailable")
    scratch_truth = tmp_path / "truth_copy"
    shutil.copytree(prod_truth, scratch_truth)
    subprocess.run(["git", "-C", str(scratch_truth), "config", "user.email", "test@local"], check=True)
    subprocess.run(["git", "-C", str(scratch_truth), "config", "user.name", "Test"], check=True)
    prod_head_before = subprocess.run(["git", "-C", str(prod_truth), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout

    # Run dry-run / live-apply on scratch copy with empty mailbox (or matching 32 sends)
    # Even with empty mailbox, Jiya's 5.7.1 event in events.csv repairs dnc.csv, and CMP-34 blocks!
    rc = R.main([], source=L.ImapSource(client=_FakeReadOnlyImapClient({
        "[Gmail]/Sent Mail": [],
        "INBOX": [],
        "[Gmail]/Spam": [],
        "[Gmail]/All Mail": [],
    })), truth=scratch_truth, now=NOW, identity="hello@orviontech.xyz")
    assert rc == 1

    dnc = L.load_dnc(scratch_truth)
    jiya_rows = [r for r in dnc if r["kind"] == "email" and r["value"] == "info@jiyaenterprise.com"]
    assert any("HARD_BOUNCE_5XX" in L.dnc_reasons(r) and r["source"] == "6adeda38.3757fdea.36e5ea.acf9.GMR@mx.google.com" for r in jiya_rows)

    st = json.loads((scratch_truth / "reconcile_state.json").read_text(encoding="utf-8"))
    assert st["cmp34_status"] == "UNRESOLVED_BLOCKING"
    assert "CMP-34:E1_STAGE1_BATCH_2_UNCERTAIN" in st["blocking_items"]
    assert "dmarc" not in json.dumps(st).lower()

    # Signing off CMP-34 clears the CMP-34 blocker
    with (scratch_truth / "decisions.md").open("a", encoding="utf-8") as f:
        f.write("RESOLVED: CMP-34 triaged against mailbox evidence\n")
    assert L.detect_cmp34_status(scratch_truth) == "RESOLVED_TRIAGED"

    # Production truth remained completely untouched
    prod_head_after = subprocess.run(["git", "-C", str(prod_truth), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
    assert prod_head_before == prod_head_after
    assert not L.dnc_has_reason(L.load_dnc(prod_truth), "email", "info@jiyaenterprise.com", "HARD_BOUNCE_5XX")
