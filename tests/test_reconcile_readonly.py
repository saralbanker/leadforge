"""Read-only multi-folder IMAP reconciliation & BQ-5 classification tests (ACC-07, BQ-5)."""

from __future__ import annotations

import csv
import subprocess
import sys
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import e1_lib as L  # noqa: E402
import e1_reconcile as R  # noqa: E402
import e1_testkit as K  # noqa: E402


class _FakeReadOnlyImapClient:
    """Simulated IMAP server recording every command to prove select(readonly=True)/EXAMINE + BODY.PEEK[]."""

    def __init__(self, folders: dict[str, list[bytes]], fail_folders: set[str] | None = None):
        self.folders = folders
        self.fail_folders = fail_folders or set()
        self.commands: list[tuple] = []
        self.active_folder = ""

    def select(self, folder: str, readonly: bool = False):
        assert readonly is True, "select() must NEVER be called with readonly=False"
        clean = folder.strip('"')
        self.commands.append(("EXAMINE", clean))
        if clean in self.fail_folders:
            return ("NO", [b"Folder unavailable"])
        self.active_folder = clean
        return ("OK", [b"1"])

    def search(self, charset, *criteria):
        self.commands.append(("SEARCH", self.active_folder, criteria))
        msgs = self.folders.get(self.active_folder, [])
        nums = b" ".join(str(i + 1).encode() for i in range(len(msgs)))
        return ("OK", [nums])

    def fetch(self, num: bytes, spec: str):
        assert "BODY.PEEK" in spec, f"Unsafe non-PEEK fetch attempted: {spec}"
        assert "STORE" not in spec and "FLAGS" not in spec
        self.commands.append(("FETCH", self.active_folder, num, spec))
        idx = int(num) - 1
        return ("OK", [(b"1 (BODY[] ...)", self.folders[self.active_folder][idx])])

    def logout(self):
        self.commands.append(("LOGOUT",))


def _make_sent_msg(mid: str, to_addr: str, subject: str, body: str, dt_str: str) -> bytes:
    m = EmailMessage()
    m["Message-ID"] = f"<{mid}>"
    m["From"] = "orvionstudio.co@gmail.com"
    m["To"] = to_addr
    m["Subject"] = subject
    m["Date"] = dt_str
    m.set_content(body)
    return m.as_bytes()


def _make_reply_msg(mid: str, from_addr: str, in_reply_to: str, subject: str, body: str, dt_str: str) -> bytes:
    m = EmailMessage()
    m["Message-ID"] = f"<{mid}>"
    m["From"] = from_addr
    m["To"] = "orvionstudio.co@gmail.com"
    m["In-Reply-To"] = f"<{in_reply_to}>"
    m["Subject"] = subject
    m["Date"] = dt_str
    m.set_content(body)
    return m.as_bytes()


def _make_dsn_msg(mid: str, orig_mid: str, rcpt: str, status: str, dt_str: str) -> bytes:
    return K.make_dsn("failed", orig_mid, rcpt, status=status, dsn_id=mid, date=dt_str).as_bytes()


def _init_truth(tmp_path: Path) -> Path:
    truth = tmp_path / "truth"
    truth.mkdir()
    subprocess.run(["git", "init", "-q", str(truth)], check=True)
    subprocess.run(["git", "-C", str(truth), "config", "user.email", "test@local"], check=True)
    subprocess.run(["git", "-C", str(truth), "config", "user.name", "Test"], check=True)

    (truth / "epoch.txt").write_text("2026-10-08T10:09:44Z\n", encoding="utf-8")
    (truth / "decisions.md").write_text("# Decisions\nSTOP: 2026-12-10T09:06:11Z freeze\n", encoding="utf-8")

    body1 = "Hello,\nSaw your site.\n"
    body2 = "Hello,\nChecking in.\n"
    body3 = "Hello,\nFinal note.\n"
    with (truth / "sends.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(L.SENDS_COLS)
        w.writerow([
            "2026-10-26T04:42:30Z", "E1_STAGE1", "biz-jiya", "info@jiyaenterprise.com",
            "1", "<mid-jiya@orviontech.xyz>", "", "Jiya check", "orvionstudio.co@gmail.com",
            "a" * 64, L.body_sha256(body1),
        ])
        w.writerow([
            "2026-10-26T04:43:00Z", "E1_STAGE1", "biz-unsub", "buyer@exampleco.in",
            "1", "<mid-unsub@orviontech.xyz>", "", "Example check", "orvionstudio.co@gmail.com",
            "a" * 64, L.body_sha256(body2),
        ])
        w.writerow([
            "2026-10-26T04:44:00Z", "E1_STAGE1", "biz-pos", "founder@goodco.in",
            "1", "<mid-pos@orviontech.xyz>", "", "GoodCo check", "orvionstudio.co@gmail.com",
            "a" * 64, L.body_sha256(body3),
        ])

    for name, cols in (("events.csv", L.EVENTS_COLS), ("dnc.csv", L.DNC_COLS), ("attempts.csv", L.ATTEMPTS_COLS)):
        with (truth / name).open("w", newline="", encoding="utf-8") as f:
            csv.writer(f, lineterminator="\n").writerow(cols)

    return truth


def test_acc07_readonly_multifolder_reconcile_and_bq5_classification(tmp_path):
    """ACC-07 & BQ-5: EXAMINE + BODY.PEEK[] across All Mail/Sent/INBOX/Spam updates CSVs with zero remote mutations."""
    truth = _init_truth(tmp_path)
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)

    sent_msgs = [
        _make_sent_msg("mid-jiya@orviontech.xyz", "info@jiyaenterprise.com", "Jiya check", "Hello,\nSaw your site.\n", "Mon, 26 Oct 2026 04:42:30 +0000"),
        _make_sent_msg("mid-unsub@orviontech.xyz", "buyer@exampleco.in", "Example check", "Hello,\nChecking in.\n", "Mon, 26 Oct 2026 04:43:00 +0000"),
        _make_sent_msg("mid-pos@orviontech.xyz", "founder@goodco.in", "GoodCo check", "Hello,\nFinal note.\n", "Mon, 26 Oct 2026 04:44:00 +0000"),
    ]
    # 5.7.1 DSN in INBOX, archived positive reply in [Gmail]/All Mail, unsubscribe in [Gmail]/Spam
    dsn_jiya = _make_dsn_msg("dsn-jiya@google.com", "mid-jiya@orviontech.xyz", "info@jiyaenterprise.com", "5.7.1", "Mon, 26 Oct 2026 04:42:32 +0000")
    reply_unsub = _make_reply_msg("rep-unsub@exampleco.in", "buyer@exampleco.in", "mid-unsub@orviontech.xyz", "Re: Example check", "Please unsubscribe me from your list.", "Tue, 27 Oct 2026 06:00:00 +0000")
    reply_pos = _make_reply_msg("rep-pos@goodco.in", "founder@goodco.in", "mid-pos@orviontech.xyz", "Re: GoodCo check", "Yes, please send details and pricing.", "Wed, 28 Oct 2026 07:00:00 +0000")

    fake_client = _FakeReadOnlyImapClient(
        {
            "[Gmail]/Sent Mail": sent_msgs,
            "INBOX": [dsn_jiya],
            "[Gmail]/Spam": [reply_unsub],
            "[Gmail]/All Mail": [reply_pos, reply_unsub],  # duplicate reply_unsub across Spam + All Mail must deduplicate
        }
    )
    src = L.ImapSource(client=fake_client)
    rc = R.main([], source=src, truth=truth, now=now, identity="orvionstudio.co@gmail.com")
    assert rc == 0

    # Verify protocol read-only: EXAMINE + BODY.PEEK[] across all 4 folders, zero mutating commands
    examined = [c[1] for c in fake_client.commands if c[0] == "EXAMINE"]
    assert set(examined) == {"[Gmail]/Sent Mail", "INBOX", "[Gmail]/Spam", "[Gmail]/All Mail"}
    fetches = [c for c in fake_client.commands if c[0] == "FETCH"]
    assert fetches and all("BODY.PEEK" in f[3] for f in fetches)

    # Verify DNC persisted info@jiyaenterprise.com (HARD_BOUNCE_5XX) and buyer@exampleco.in (UNSUBSCRIBED)
    dnc = L.load_dnc(truth)
    assert L.dnc_has_reason(dnc, "email", "info@jiyaenterprise.com", "HARD_BOUNCE_5XX")
    assert L.dnc_has_reason(dnc, "email", "buyer@exampleco.in", "UNSUBSCRIBED")
    assert not any(r["value"] == "founder@goodco.in" for r in dnc)

    # Verify BQ-5 summary and epistemic gap reporting in reconcile_state.json
    state = (truth / "reconcile_state.json").read_text(encoding="utf-8")
    assert "HARD_BOUNCE_5XX" in state
    assert "UNSUBSCRIBE" in state
    assert "REPLY_POSITIVE" in state
    assert "MATCHED_SENT_FOLDER" in state
    assert "unavailable_evidence_gaps" in state
    assert "dmarc" not in state.lower()


def test_reconcile_fails_closed_when_folder_unavailable(tmp_path):
    """Unavailable IMAP folder increments blocking_quarantine and returns non-zero."""
    truth = _init_truth(tmp_path)
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)

    fake_client = _FakeReadOnlyImapClient(
        {"[Gmail]/Sent Mail": [], "INBOX": [], "[Gmail]/Spam": []},
        fail_folders={"[Gmail]/All Mail"},
    )
    src = L.ImapSource(client=fake_client)
    rc = R.main(["--dry-run"], source=src, truth=truth, now=now, identity="orvionstudio.co@gmail.com")
    assert rc == 1
