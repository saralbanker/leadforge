"""Exercise the reviewed first-touch CLI and scheduler against synthetic TLS."""

from base64 import b64decode
from datetime import datetime
import sqlite3

import pytest

from leadforge.operational import reconcile, scheduler, store as persistence
from leadforge.operational.database import copy_snapshot
from leadforge.operational.dispatch import dispatch
from leadforge.operational.phase2 import main
from leadforge.operational.store import Denied, Message, OperationalStore
from leadforge.operational.synthetic import decode, digest, encode
from test_operational_phase2 import apply, approval, rows, tls  # noqa: F401
from test_operational_provider import ACCOUNT, RECIPIENT, capture, profile_file, smtp_session
from test_operational_provider import loopback  # noqa: F401, F811

OTHER = "second@recipient.example"


@pytest.fixture
def scheduled(tmp_path, loopback, monkeypatch):  # noqa: F811
    clock = [int(datetime(2026, 12, 21, 9, 59, tzinfo=persistence.IST).timestamp())]
    monkeypatch.setattr(persistence, "_now", lambda: clock[0])
    db = tmp_path / "operational.db"
    args = ["--db", str(db)]
    assert main(args + ["init-sandbox"]) == 0
    store = OperationalStore(db)
    frozen, template = tmp_path / "list.csv", tmp_path / "template"
    frozen.write_text(f"business_id,email\nfirst,{RECIPIENT}\nsecond,{OTHER}\n")
    template.write_text("Reviewed template")
    assert main(args + ["register-campaign", "--campaign", "pilot", "--sender", ACCOUNT,
                        "--frozen-list", str(frozen), "--template", str(template)]) == 0
    draft_db = tmp_path / "drafts.db"
    with sqlite3.connect(draft_db) as drafts:
        drafts.executescript("""
            CREATE TABLE opportunities (id TEXT PRIMARY KEY, business_id TEXT);
            CREATE TABLE email_drafts (id TEXT PRIMARY KEY, opportunity_id TEXT, recipient_email TEXT,
                                      subject TEXT, body TEXT, status TEXT, sent_at TEXT);
            INSERT INTO opportunities VALUES ('a', 'first'), ('b', 'second');
        """)
        drafts.executemany("INSERT INTO email_drafts VALUES (?, ?, ?, 'A reviewed offer', ?, 'APPROVED', NULL)",
                           [("draft-1", "a", RECIPIENT, "A reviewed body with café."),
                            ("draft-2", "b", OTHER, "The other reviewed body.")])
    source = draft_db.read_bytes()
    output = tmp_path / "batch.json"
    assert main(args + ["prepare-batch", "--campaign", "pilot", "--launch", "reviewed-1", "--draft-db",
                        str(draft_db), "--draft-id", "draft-1", "--draft-id", "draft-2", "--output", str(output)]) == 0
    assert draft_db.read_bytes() == source
    raw, _ = capture(store, loopback)
    reviewed = reconcile.review(store, raw)
    assert apply(store, reviewed, approval(store, reviewed)) == "clean"
    assert main(args + ["resume", "--decision", "synthetic rehearsal only"]) == 0
    return store, clock, output


def authorize(store, output):
    return main(["--db", str(store.path), "authorize-batch", "--batch", str(output),
                 "--digest", digest(output.read_bytes()), "--revision", str(store.status()["revision"]),
                 "--decision", "Reviewed exact wire bytes"])


def test_future_review_date_does_not_authorize_early(scheduled, tmp_path):
    store, clock, original = scheduled
    draft_db = tmp_path / "drafts.db"
    proposed = tmp_path / "tomorrow.json"
    args = ["--db", str(store.path), "prepare-batch", "--campaign", "pilot", "--launch", "future",
            "--draft-db", str(draft_db), "--draft-id", "draft-1", "--output", str(proposed)]
    assert main(args + ["--send-date", "2026-12-22"]) == 0
    assert decode(proposed.read_bytes())["date"] == "2026-12-22"
    assert decode(original.read_bytes())["date"] == "2026-12-21"
    with pytest.raises(SystemExit, match="2"):
        authorize(store, proposed)
    assert scheduler.status(store)["launch"] is None
    with pytest.raises(SystemExit, match="2"):
        main(args + ["--send-date", "2026-12-26"])
    clock[0] += 2 * 86400
    with pytest.raises(SystemExit, match="2"):
        main(args + ["--send-date", "2026-12-22"])


def test_scheduler_cli_pacing_and_restart(scheduled, loopback, tmp_path):  # noqa: F811
    store, clock, output = scheduled
    assert authorize(store, output) == 0
    waiting = scheduler.status(store)
    assert waiting["state"] == "waiting"
    assert waiting["daily_cap"] == 5 and waiting["next_eligible_at"] == clock[0] + 60
    clock[0] += 60
    profile, server = loopback("smtp", smtp_session, address="::1")
    config = profile_file(profile, tmp_path / "smtp.json")
    assert main(["--db", str(store.path), "tick", "--provider-config", str(config)]) == 0
    first, second = decode(output.read_bytes())["messages"]
    assert server.result(timeout=4)[1] == b64decode(first["payload_b64"])
    restored_path = tmp_path / "restored-sandbox.db"
    copy_snapshot(store.path, restored_path)
    restarted = OperationalStore(restored_path)
    assert scheduler.tick(restarted, profile)["dispatch"] is None
    assert scheduler.status(restarted)["daily_used"] == 1
    assert scheduler.status(restarted)["next_eligible_at"] == clock[0] + 120
    clock[0] += 120
    profile, server = loopback("smtp", smtp_session)
    assert scheduler.tick(restarted, profile)["dispatch"]["state"] == "accepted"
    assert server.result(timeout=4)[1] == b64decode(second["payload_b64"])
    complete = scheduler.status(restarted)
    assert complete["state"] == "complete" and complete["batch"]["states"]["accepted"] == 2
    assert complete["production_enabled"] is False
    assert scheduler.tick(restarted, profile)["dispatch"] is None
    assert rows(restarted.path, "SELECT COUNT(*) FROM reservations") == [(2,)]
    assert rows(store.path, "SELECT COUNT(*) FROM reservations") == [(1,)]


@pytest.mark.parametrize(("failure", "reason"), [
    ("suppression", "Permanent suppression"),
    ("prior", "Prior contact blocks first touch"),
    ("window", "Launch absent, invalidated or expired"),
])
def test_scheduler_blocks_before_opening_smtp(scheduled, failure, reason):
    store, clock, output = scheduled
    assert authorize(store, output) == 0
    clock[0] += 60
    if failure == "suppression":
        store.suppress("email", RECIPIENT, "UNSUBSCRIBE", evidence="fixture opt-out")
    elif failure == "prior":
        store.exclude_prior_contact(RECIPIENT, evidence="fixture prior contact")
    else:
        clock[0] += 7 * 3600
    result = scheduler.tick(store, None)
    assert result["dispatch"] is None
    assert result["status"]["reason"] == reason
    assert result["status"]["daily_used"] == 0


@pytest.mark.parametrize(("stop", "state"), [(False, "ambiguous"), (True, "rejected")])
def test_scheduler_halts_after_ambiguity_or_stop(scheduled, loopback, stop, state):  # noqa: F811
    store, clock, output = scheduled
    assert authorize(store, output) == 0
    clock[0] += 60

    def hook(stage, _wire):
        if stop and stage == b"DATA":
            store.set_stop(True, decision="STOP after envelope")

    profile, server = loopback("smtp", lambda wire: smtp_session(wire, hook=hook, final=b""))
    assert scheduler.tick(store, profile)["dispatch"]["state"] == state
    assert bool(server.result(timeout=4)[1]) != stop
    clock[0] += 120
    assert scheduler.tick(OperationalStore(store.path), profile)["dispatch"] is None
    assert scheduler.status(store)["batch"]["states"]["pending"] == 1


def test_reviewed_batch_revision_scope_and_order(scheduled, loopback):  # noqa: F811
    store, clock, output = scheduled
    raw = output.read_bytes()
    revision = store.status()["revision"]
    with pytest.raises(Denied, match="digest"):
        scheduler.authorize(store, raw + b" ", reviewed_sha256=digest(raw), expected_revision=revision,
                            decision="fixture")
    store.exclude_prior_contact("unrelated@recipient.example", evidence="concurrent change")
    with pytest.raises(Denied, match="Stale launch review"):
        scheduler.authorize(store, raw, reviewed_sha256=digest(raw), expected_revision=revision, decision="fixture")
    inflated = encode(decode(raw) | {"daily_cap": 30})
    with pytest.raises(Denied, match="schedule or limits"):
        scheduler.authorize(store, inflated, reviewed_sha256=digest(inflated),
                            expected_revision=store.status()["revision"], decision="fixture")
    assert authorize(store, output) == 0
    clock[0] += 60
    profile, server = loopback("smtp", smtp_session)
    first, second = decode(raw)["messages"]
    with pytest.raises(Denied, match="Earlier reviewed batch item"):
        dispatch(store, "reviewed-1", Message(**second["identity"]), b64decode(second["payload_b64"]),
                 provider=profile)
    assert scheduler.tick(store, profile)["dispatch"]["state"] == "accepted"
    assert server.result(timeout=4)[1] == b64decode(first["payload_b64"])
