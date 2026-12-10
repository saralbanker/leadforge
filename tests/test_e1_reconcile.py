import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import e1_lib as L  # noqa: E402
import e1_reconcile as R  # noqa: E402
import e1_testkit as K  # noqa: E402

IDENT = "orvion@example.com"
NOW = datetime(2026, 11, 17, 8, 0, tzinfo=timezone.utc)
EPOCH = "2026-11-01T00:00:00Z"
BODY = "Hello,\n\nA short note.\n"


def bh(body=BODY):
    return L.body_sha256(body)


def sends_row(mid="s1@x", rcpt="info@acme.com", biz="B1", step="1", cohort="E1", ts="2026-11-17T06:00:00Z", body=BODY):
    return {"ts_utc": ts, "cohort": cohort, "business_id": biz, "recipient": rcpt, "step": step, "message_id": f"<{mid}>",
            "in_reply_to": "", "subject": "Hi", "sender": IDENT, "template_sha256": "t", "body_sha256": bh(body)}


def sent_mail(mid="s1@x", rcpt="info@acme.com", body=BODY, **kw):
    return K.make_mail(IDENT, rcpt, "Hi", mid, body, **kw)


@pytest.fixture
def truth(tmp_path, monkeypatch):
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "t")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@t.invalid")
    t = tmp_path / "truth"
    t.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(t)], check=True)
    for name, cols in (("sends.csv", L.SENDS_COLS), ("events.csv", L.EVENTS_COLS), ("dnc.csv", L.DNC_COLS)):
        (t / name).write_text(",".join(cols) + "\n")
    (t / "epoch.txt").write_text(EPOCH + "\n")
    (t / "reconcile_state.json").write_text("{}\n")
    (t / "decisions.md").write_text("# Decisions\n")
    L.git(t, "add", "-A")
    L.git(t, "commit", "-q", "-m", "init")
    return t


def put_sends(t, *rows):
    for r in rows:
        L.append_row(t / "sends.csv", L.SENDS_COLS, r)


def put_event(t, event_id, etype="REPLY", biz="B1"):
    ev = dict.fromkeys(L.EVENTS_COLS, "")
    ev.update(event_id=event_id, event_type=etype, business_id=biz)
    L.append_row(t / "events.csv", L.EVENTS_COLS, ev)


def run(truth, sent=(), inbox=(), spam=(), all_mail=(), argv=(), fake=None):
    fake = fake or K.FakeImap({
        R.SENT_FOLDER: list(sent),
        "INBOX": list(inbox),
        "[Gmail]/Spam": list(spam),
        "[Gmail]/All Mail": list(all_mail),
    })
    rc = R.main(list(argv), source=L.ImapSource(client=fake), truth=truth, now=NOW, identity=IDENT)
    return rc, fake


def events(t):
    return L.read_rows(t / "events.csv")


def state(t):
    return json.loads((t / "reconcile_state.json").read_text())


def fixed_ledger(truth):
    put_sends(truth, sends_row())
    return [sent_mail()]


# 1
def test_reply_matched_by_in_reply_to(truth):
    put_sends(truth, sends_row())
    rc, _ = run(truth, [sent_mail()], [K.make_mail("Pat <pat@gmail.com>", IDENT, "Re: Hi", "r1@y", in_reply_to="s1@x")])
    assert rc == 0
    (e,) = events(truth)
    assert (e["event_type"], e["business_id"], e["matched_by"], e["matched_message_id"]) == ("REPLY", "B1", "header", "s1@x")


# 2
def test_reply_matched_by_references_only(truth):
    put_sends(truth, sends_row())
    run(truth, [sent_mail()], [K.make_mail("pat@gmail.com", IDENT, "Re: Hi", "r1@y", references=["zzz@q", "s1@x"])])
    (e,) = events(truth)
    assert (e["event_type"], e["matched_by"]) == ("REPLY", "header")


# 3
def test_reply_matched_by_business_domain_and_by_freemail_address(truth):
    put_sends(truth, sends_row("s1@x", "info@acme.com", "B1"), sends_row("s2@x", "shop@gmail.com", "B2"))
    run(truth, [sent_mail("s1@x", "info@acme.com"), sent_mail("s2@x", "shop@gmail.com")],
        [K.make_mail("boss@acme.com", IDENT, "Hi", "r1@y"), K.make_mail("Shop@Gmail.com", IDENT, "yes", "r2@y")])
    by_id = {e["event_id"]: e for e in events(truth)}
    assert (by_id["r1@y"]["event_type"], by_id["r1@y"]["matched_by"], by_id["r1@y"]["business_id"]) == ("REPLY", "domain", "B1")
    assert (by_id["r2@y"]["event_type"], by_id["r2@y"]["matched_by"], by_id["r2@y"]["business_id"]) == ("REPLY", "address", "B2")


# 4
def test_other_gmail_user_does_not_match_freemail_recipient_by_domain(truth):
    put_sends(truth, sends_row("s2@x", "shop@gmail.com", "B2"))
    rc, _ = run(truth, [sent_mail("s2@x", "shop@gmail.com")], [K.make_mail("stranger@gmail.com", IDENT, "Hi", "r1@y")])
    (e,) = events(truth)
    assert e["event_type"] == "UNMATCHED" and e["business_id"] == "" and rc == 0


# 5
def test_failed_dsn_attributed_to_business(truth):
    put_sends(truth, sends_row("s1@x", "info@acme.com", "B1"), sends_row("s2@x", "info@other.com", "B2"))
    run(truth, [sent_mail("s1@x", "info@acme.com"), sent_mail("s2@x", "info@other.com")], [K.make_dsn("failed", "s2@x", "info@other.com")])
    (e,) = events(truth)
    assert (e["event_type"], e["business_id"], e["dsn_action"], e["dsn_status"]) == ("DSN_FAILED", "B2", "failed", "5.1.1")


# 6
def test_delayed_dsn_is_not_failure_and_later_failed_is(truth):
    put_sends(truth, sends_row())
    run(truth, [sent_mail()], [K.make_dsn("delayed", "s1@x", "info@acme.com", "4.4.1", dsn_id="d1@g")])
    assert [e["event_type"] for e in events(truth)] == ["DSN_DELAYED"]
    run(truth, [sent_mail()], [K.make_dsn("delayed", "s1@x", "info@acme.com", "4.4.1", dsn_id="d1@g"),
                               K.make_dsn("failed", "s1@x", "info@acme.com", dsn_id="d2@g")])
    assert [e["event_type"] for e in events(truth)] == ["DSN_DELAYED", "DSN_FAILED"]


# 7
def test_unknown_dsn_is_blocking_until_resolved(truth):
    put_sends(truth, sends_row())
    dsn = K.make_dsn("failed", "unknown@x", "who@where.com", dsn_id="d9@g")
    rc, _ = run(truth, [sent_mail()], [dsn])
    assert rc == 1 and events(truth)[0]["event_type"] == "UNMATCHED_DSN"
    assert state(truth)["blocking_quarantine"] == 1
    rc, _ = run(truth, [sent_mail()], [dsn])  # still blocking on the second run: it is remembered, not forgotten
    assert rc == 1
    (truth / "decisions.md").write_text("# Decisions\nRESOLVED: d9@g not ours\n")
    rc, _ = run(truth, [sent_mail()], [dsn])
    assert rc == 0 and state(truth)["blocking_quarantine"] == 0


# 8
def test_unrelated_inbound_is_unmatched_non_blocking(truth):
    rc, _ = run(truth, [], [K.make_mail("news@letter.com", IDENT, "Weekly", "n1@y")])
    assert rc == 0 and events(truth)[0]["event_type"] == "UNMATCHED"
    assert state(truth)["blocking_quarantine"] == 0


# 9
def test_auto_reply(truth):
    put_sends(truth, sends_row())
    run(truth, [sent_mail()], [K.make_mail("info@acme.com", IDENT, "Out of office", "a1@y", in_reply_to="s1@x",
                                           extra={"Auto-Submitted": "auto-replied"})])
    (e,) = events(truth)
    assert (e["event_type"], e["business_id"]) == ("AUTO_REPLY", "B1")


def test_unmatched_bulk_mail_is_not_an_auto_reply(truth):
    run(truth, [], [K.make_mail("news@letter.com", IDENT, "Promo", "n1@y", extra={"Precedence": "bulk"})])
    assert events(truth)[0]["event_type"] == "UNMATCHED"


# 10
def test_sent_without_ledger_row_is_a_mismatch_with_paste_ready_row(truth, capsys):
    rc, _ = run(truth, [sent_mail("orphan@x", "somebody@else.com")])
    out = capsys.readouterr().out
    assert rc == 1
    (mm,) = state(truth)["mismatches"]
    assert mm["code"] == "UNLEDGERED_SENT" and "PRE" in mm["detail"] and "<orphan@x>" in mm["detail"]
    assert ",PRE,,somebody@else.com,," in out


# 11
def test_manual_reply_to_logged_inbound_is_auto_adopted(truth):
    put_sends(truth, sends_row())
    inbound = K.make_mail("pat@gmail.com", IDENT, "Re: Hi", "r1@y", in_reply_to="s1@x")
    manual = K.make_mail(IDENT, "pat@gmail.com", "Re: Re: Hi", "man1@x", "Sure, here is the note", in_reply_to="r1@y")
    rc, _ = run(truth, [sent_mail(), manual], [inbound])
    assert rc == 0 and state(truth)["mismatches"] == []
    rows = L.read_rows(truth / "sends.csv")
    assert rows[-1]["cohort"] == "MANUAL" and rows[-1]["business_id"] == "B1" and rows[-1]["message_id"] == "<man1@x>"
    assert "MANUAL_SENT" in [e["event_type"] for e in events(truth)]
    rc, _ = run(truth, [sent_mail(), manual], [inbound])  # now an ordinary ledger match
    assert rc == 0 and len(L.read_rows(truth / "sends.csv")) == 2


# 12
def test_ledger_row_without_sent_message_is_a_mismatch(truth):
    put_sends(truth, sends_row())
    rc, _ = run(truth, [])
    assert rc == 1 and state(truth)["mismatches"][0]["code"] == "LEDGER_WITHOUT_SENT"


def test_fresh_ledger_row_gets_ten_minutes_grace(truth):
    put_sends(truth, sends_row(ts="2026-11-17T07:55:00Z"))
    rc, _ = run(truth, [])
    assert rc == 0


# 13
def test_duplicate_message_id_in_sent(truth):
    put_sends(truth, sends_row())
    rc, _ = run(truth, [sent_mail(), sent_mail()])
    assert rc == 1 and "DUPLICATE_MESSAGE_ID" in [m["code"] for m in state(truth)["mismatches"]]


def test_two_sent_messages_for_same_recipient_and_step(truth):
    put_sends(truth, sends_row("s1@x"), sends_row("s1b@x"))
    rc, _ = run(truth, [sent_mail("s1@x"), sent_mail("s1b@x")])
    assert rc == 1 and "DUPLICATE_STEP" in [m["code"] for m in state(truth)["mismatches"]]


# 14
def test_body_hash_mismatch(truth):
    put_sends(truth, sends_row())
    rc, _ = run(truth, [sent_mail(body="Hello,\n\nA different note.\n")])
    assert rc == 1 and state(truth)["mismatches"][0]["code"] == "BODY_HASH_MISMATCH"


def test_crlf_in_sent_copy_still_matches(truth):
    put_sends(truth, sends_row())
    rc, _ = run(truth, [sent_mail(body=BODY.replace("\n", "\r\n"))])
    assert rc == 0


# 15
def test_mail_before_epoch_is_ignored(truth):
    old = "Mon, 05 Oct 2026 12:00:00 +0530"
    rc, _ = run(truth, [sent_mail("old@x", "x@y.com", date=old)], [K.make_dsn("failed", "old@x", "x@y.com", date=old)])
    assert rc == 0 and events(truth) == [] and state(truth)["sent_checked"] == 0


# 16
def test_second_run_is_idempotent(truth):
    put_sends(truth, sends_row())
    inbox = [K.make_mail("pat@gmail.com", IDENT, "Re: Hi", "r1@y", in_reply_to="s1@x"), K.make_mail("n@l.com", IDENT, "Promo", "n1@y")]
    run(truth, [sent_mail()], inbox)
    n = len(events(truth))
    run(truth, [sent_mail()], inbox)
    assert n == 2 and len(events(truth)) == 2 and state(truth)["new_events"] == 0


# 17
def test_dry_run_leaves_files_byte_identical(truth):
    put_sends(truth, sends_row())
    L.git(truth, "add", "-A")
    L.git(truth, "commit", "-q", "-m", "ledger")
    snap = {p.name: p.read_bytes() for p in truth.iterdir() if p.is_file()}
    head = L.git(truth, "rev-parse", "HEAD").stdout
    rc, _ = run(truth, [sent_mail(), sent_mail("orphan@x", "o@o.com")], [K.make_mail("pat@gmail.com", IDENT, "Re", "r1@y", in_reply_to="s1@x")], argv=["--dry-run"])
    assert rc == 1
    assert {p.name: p.read_bytes() for p in truth.iterdir() if p.is_file()} == snap
    assert L.git(truth, "rev-parse", "HEAD").stdout == head


# 18
def test_mailbox_access_is_provably_read_only(truth):
    put_sends(truth, sends_row())
    _, fake = run(truth, [sent_mail()], [K.make_mail("pat@gmail.com", IDENT, "Re", "r1@y", in_reply_to="s1@x")])
    verbs = {c[0] for c in fake.log}
    assert verbs <= {"SELECT", "SEARCH", "FETCH"}  # no STORE, COPY, EXPUNGE, APPEND, DELETE, CREATE, RENAME, MOVE
    assert all(c[2] is True for c in fake.log if c[0] == "SELECT")
    assert all("BODY.PEEK[" in c[2] for c in fake.log if c[0] == "FETCH")
    assert [c[1] for c in fake.log if c[0] == "SELECT"] == ['"[Gmail]/Sent Mail"', '"INBOX"', '"[Gmail]/Spam"', '"[Gmail]/All Mail"']


def test_fake_imap_rejects_write_commands():
    fake = K.FakeImap({"INBOX": []})
    for verb in ("store", "copy", "expunge", "append", "delete", "create", "rename", "move"):
        with pytest.raises(AssertionError):
            getattr(fake, verb)


# --- extras --------------------------------------------------------------------------------

def test_mail_from_own_identity_in_inbox_is_skipped(truth):
    run(truth, [], [K.make_mail(IDENT, IDENT, "note to self", "self@x")])
    assert events(truth) == []


def test_reply_in_spam_folder_is_found(truth):
    put_sends(truth, sends_row())
    run(truth, [sent_mail()], [], [K.make_mail("info@acme.com", IDENT, "Re: Hi", "r1@y", in_reply_to="s1@x")])
    assert events(truth)[0]["event_type"] == "REPLY"


def test_state_file_and_commit(truth):
    put_sends(truth, sends_row())
    run(truth, [sent_mail()])
    st = state(truth)
    assert st["epoch"] == EPOCH and st["sent_checked"] == 1 and st["ledger_rows"] == 1 and st["mismatches"] == []
    assert L.git(truth, "status", "--porcelain").stdout == ""
    assert L.git(truth, "log", "-1", "--format=%s").stdout.startswith("reconcile ")


def test_summary_s1_triggers_above_15_percent_with_20_sent():
    sends = [sends_row(f"s{i}@x", f"i{i}@b{i}.com", f"B{i}") for i in range(20)]
    evs = [{"event_type": "DSN_FAILED", "business_id": f"B{i}"} for i in range(4)]
    assert any("S1: TRIGGERED" in ln for ln in R.summarize(sends, evs))
    assert any("S1: OK" in ln for ln in R.summarize(sends, evs[:3]))
    assert any("S1: OK" in ln for ln in R.summarize(sends[:10], evs))  # < 20 sent: not evaluated
