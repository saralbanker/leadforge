"""Phase 1 verification using real databases, locks and process termination."""

from contextlib import closing
import csv
from dataclasses import replace
from hashlib import sha256
import io
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from leadforge.operational import migrate as migration
from leadforge.operational import store as persistence
from leadforge.operational.database import connect, copy_snapshot, transaction, validate
from leadforge.operational.store import Campaign, Denied, Launch, Message, OperationalStore
from scripts import e1_lib as legacy

DIGEST = "a" * 64
SENDER = "sender@example.test"
RECIPIENT = "one@example.test"
OTHER = "two@example.test"
TS = "2026-10-26T04:44:37Z"
INVALIDATION = "2026-12-10T09:06:11Z"
COVERAGE = dict.fromkeys(persistence.REQUIRED_FOLDERS, True)
PAYLOAD = b"test payload"
SNAPSHOT = b"reviewed reconciliation snapshot"
SNAPSHOT_SHA = sha256(SNAPSHOT).hexdigest()


def csv_bytes(header, rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, header, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode()


@pytest.fixture
def historical():
    rows = {
        "sends.csv": (legacy.SENDS_COLS, [
            dict(ts_utc=TS, cohort="pilot", business_id="jiya", recipient="info@jiyaenterprise.com",
                 step="1", message_id="<jiya@example.test>", sender=SENDER, template_sha256=DIGEST),
        ]),
        "attempts.csv": (legacy.ATTEMPTS_COLS, [
            dict(attempt_id="uncertain", ts_utc=TS, cohort="pilot", business_id="unknown", recipient=RECIPIENT,
                 step="1", status="initiated"),
            dict(attempt_id="uncertain", ts_utc=TS, cohort="pilot", business_id="unknown", recipient=RECIPIENT,
                 step="1", status="ambiguous"),
        ]),
        "events.csv": (legacy.EVENTS_COLS, [
            dict(event_id="event@example.test", ts_utc=TS, event_type="DSN_FAILED", business_id="jiya",
                 recipient="info@jiyaenterprise.com", matched_message_id="jiya@example.test",
                 matched_by="dsn_original_message_id", dsn_action="failed", dsn_status="5.7.1"),
        ]),
        "dnc.csv": (legacy.DNC_COLS, [
            dict(kind="email", value=OTHER, reason="PRIOR_SENT", source="mail evidence", added_utc=TS),
        ]),
    }
    return {
        **{name: csv_bytes(*data) for name, data in rows.items()},
        "decisions.md": (f"LAUNCH: E1_STAGE1 T1 BATCH:2 CAP:15\nSTOP: {INVALIDATION} recovery\n"
                         f"INVALIDATE_LAUNCH: prior_to={INVALIDATION} reason=recovery\n").encode(),
        "epoch.txt": b"2026-10-08T10:09:44Z\n",
        "reconcile_state.json": json.dumps(dict(ts_utc=TS, epoch="2026-10-08T10:09:44Z", blocking_quarantine=0,
                                               ledger_rows=1, sent_checked=1, mismatches=[], new_events=1)).encode(),
    }


def rows(path, sql):
    with closing(connect(path, readonly=True)) as db:
        return [tuple(row) for row in db.execute(sql)]


def dump(path):
    with closing(connect(path, readonly=True)) as db:
        validate(db)
        return list(db.iterdump())


def test_deterministic_idempotent_provenance_and_backup(historical, tmp_path):
    path = tmp_path / "candidate.db"
    other = tmp_path / "second.db"
    manifest = migration.migrate(historical, "fixture", path)
    assert migration.migrate(dict(reversed(list(historical.items()))), "fixture", other) == manifest
    assert dump(path) == dump(other)
    assert path.read_bytes() == other.read_bytes()
    before = path.stat()
    assert migration.migrate(historical, "fixture", path) == manifest
    assert path.stat().st_ino == before.st_ino and path.stat().st_mtime_ns == before.st_mtime_ns
    stored = rows(path, "SELECT path,content,sha256 FROM source_inputs")
    for name, content, digest in stored:
        assert sha256(content).hexdigest() == digest == manifest["inputs_sha256"][name]
        if name.startswith("truth/"):
            assert content == historical[name.removeprefix("truth/")]
    assert rows(path, "SELECT stopped,mode,revision,invalidated_through FROM control") == [
        (1, "candidate", 1, migration.utc(INVALIDATION)),
    ]
    assert rows(path, "SELECT id,state,message_id FROM attempts") == [("uncertain", "quarantined", None)]
    assert rows(path, "SELECT id FROM quarantine ORDER BY id") == [("CMP-34",), ("attempt:uncertain",)]
    assert rows(path, "SELECT status FROM reconciliations") == [("blocked",)]
    assert rows(path, "SELECT * FROM launch_authorizations") == []
    with pytest.raises(Denied, match="held inactive"):
        OperationalStore(path).set_stop(False, decision="test")
    assert rows(path, "SELECT value,classification,raw_reason,source FROM permanent_suppressions") == [
        ("info@jiyaenterprise.com", "HARD_BOUNCE_5XX", "DSN_FAILED:5.7.1", "events.csv:2"),
    ]
    assert rows(path, f"SELECT cohort,last_step FROM prior_contacts WHERE recipient='{OTHER}'") == [(None, None)]
    backup, restored = tmp_path / "backup.db", tmp_path / "restored.db"
    copy_snapshot(path, backup)
    copy_snapshot(backup, restored, restore=True)
    assert dump(path) == dump(backup) == dump(restored)
    with pytest.raises(FileExistsError):
        copy_snapshot(path, restored)
    assert dump(restored) == dump(path)


@pytest.mark.parametrize(("name", "damage"), [
    ("sends.csv", lambda b: b.replace(b"ts_utc,", b"utc,")),
    ("sends.csv", lambda b: b + b.splitlines(keepends=True)[1]),
    ("sends.csv", lambda b: b.replace(b"2026-10-", b"bad-10-")),
    ("events.csv", lambda b: b + b'malformed,"quote\n'),
    ("attempts.csv", lambda b: b.replace(b",ambiguous,", b",armed,")),
    ("attempts.csv", lambda b: b.replace(b",ambiguous,", b",initiated,")),
    ("attempts.csv", lambda b: b.replace(b",unknown,one@example.test,1,ambiguous,",
                                        b",wrong,one@example.test,1,ambiguous,")),
    ("reconcile_state.json", lambda b: b'{"ts_utc":1,"ts_utc":2}'),
    ("decisions.md", lambda b: b.replace(b"prior_to=", b"wrong=")),
    ("reservations.jsonl", lambda b: b"[]\n"),
    ("authorizations.jsonl", lambda b: b'{"launch_id":"incomplete"}\n'),
    ("seed_exceptions.csv", lambda b: b"invalid header\n"),
    ("dnc.csv", lambda b: b + b"email,%20two@example.test,UNSUBSCRIBE,other,2026-10-26T04:44:37Z\n"),
])
def test_reject_malformed_without_replacing_candidate(historical, tmp_path, name, damage):
    path = tmp_path / "candidate.db"
    migration.migrate(historical, "fixture", path)
    before = path.read_bytes()
    historical[name] = damage(historical.get(name))
    with pytest.raises((ValueError, KeyError, csv.Error, sqlite3.IntegrityError)):
        migration.migrate(historical, "fixture", path)
    assert before == path.read_bytes()
    target = tmp_path / "absent.db"
    with pytest.raises((ValueError, KeyError, csv.Error, sqlite3.IntegrityError)):
        migration.migrate(historical, "fixture", target)
    assert not target.exists()


def test_missing_inputs_and_existing_legacy_db_are_preserved(historical, tmp_path):
    target = tmp_path / "legacy.db"
    with closing(sqlite3.connect(target)) as db:
        db.execute("CREATE TABLE existing(v)")
        db.execute("INSERT INTO existing VALUES (42)")
        db.commit()
    before = target.read_bytes()
    with pytest.raises(ValueError, match="Unsupported"):
        migration.migrate(historical, "fixture", target)
    assert target.read_bytes() == before
    del historical["epoch.txt"]
    with pytest.raises(ValueError, match="Missing"):
        migration.migrate(historical, "fixture", target)
    assert target.read_bytes() == before


def test_recovery_repo_blob_pinning(tmp_path):
    repo = tmp_path / "source"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    path = repo / "decisions.md"
    path.write_bytes(b"pinned original\n")
    subprocess.run(["git", "-C", str(repo), "add", "decisions.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.test",
                    "commit", "-qm", "Pin"], check=True)
    commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    path.write_bytes(b"changed worktree\n")
    assert migration.git_inputs(repo, commit) == {"decisions.md": b"pinned original\n"}
    with pytest.raises(Denied, match="Full truth commit"):
        migration.git_inputs(repo, "HEAD")


def test_real_historical_candidate(tmp_path):
    raw_repo = os.environ.get("LEADFORGE_PHASE1_TRUTH")
    raw_audit = os.environ.get("LEADFORGE_PHASE1_AUDIT")
    if not raw_repo or not raw_audit:
        pytest.skip("Pinned historical truth and audit paths required")
    commit = "0ef8e35c89f895eca0f0fa27e3f2a13ae2526130"
    inputs = migration.git_inputs(raw_repo, commit)
    inputs[migration.AUDIT] = Path(raw_audit).read_bytes()
    assert sha256(inputs[migration.AUDIT]).hexdigest() == (
        "305fe74b376fcf918fab4e1e5799b4c62af642c600e205f74d1f14800a3c7947"
    )
    path = tmp_path / "candidate.db"
    first = migration.migrate(inputs, commit, path)
    second_path = tmp_path / "another.db"
    assert migration.migrate(inputs, commit, second_path) == first
    assert migration.migrate(inputs, commit, path) == first
    assert dump(path) == dump(second_path)
    assert first["counts"] == {
        "acceptances": 32, "attempts": 5, "cohort_members": 30, "cohorts": 3,
        "dispatch_attempts": 10, "dispatch_sends": 32, "launch_authorizations": 0, "mailbox_events": 15,
        "permanent_suppressions": 20, "prior_contacts": 112, "quarantine": 1, "source_inputs": 53,
    }
    assert rows(path, "SELECT id,resolution FROM quarantine") == [("CMP-34", None)]
    assert rows(path, "SELECT state,COUNT(*) FROM attempts GROUP BY state") == [("accepted", 5)]
    prior_addresses = {
        row["value"].lower().removeprefix("%20")
        for row in csv.DictReader(io.StringIO(inputs["dnc.csv"].decode()))
        if row["kind"] == "email" and "PRIOR_SENT" in row["reason"].split(";")
    }
    prior_addresses.update(row["recipient"].lower() for row in csv.DictReader(io.StringIO(inputs["sends.csv"].decode())))
    assert len(prior_addresses) == 98
    assert set(rows(path, "SELECT DISTINCT recipient FROM prior_contacts")) == {(value,) for value in prior_addresses}
    assert rows(path, """SELECT dsn_status,dsn_action,matched_by,classification,detail
                          FROM mailbox_events e JOIN permanent_suppressions p ON e.recipient=p.value
                          WHERE e.recipient='info@jiyaenterprise.com'""") == [
        ("5.7.1", "failed", "dsn_original_message_id", "HARD_BOUNCE_5XX", "unattributed SMTP rejection"),
    ]


def reconcile(store, **kwargs):
    scan, revision = store.begin_reconciliation()
    return store.finish_reconciliation(
        scan, revision, snapshot=SNAPSHOT, snapshot_sha256=SNAPSHOT_SHA, coverage=COVERAGE, review="reviewed fixture", **kwargs,
    )


def msg(index=1):
    return Message(f"msg{index}@example.test", f"business{index}", RECIPIENT if index == 1 else OTHER,
                   SENDER, DIGEST, sha256(PAYLOAD).hexdigest(), "Fixture subject", DIGEST)


def make_store(path, *, daily_cap=8):
    store = OperationalStore.create_sandbox(path, daily_cap=daily_cap, pacing_seconds=2)
    store.register_campaign(
        Campaign("pilot", SENDER, DIGEST, 8, 8, 0, 1440, 127, 3, 3600),
        steps=[(1, DIGEST, 0), (2, DIGEST, 5)],
        members=[("business1", RECIPIENT), ("business2", OTHER)],
    )
    assert reconcile(store) == "clean"
    store.set_stop(False, decision="sandbox test")
    return store


def launch(*, key="launch", step=1, cap=5):
    return Launch(key, "pilot", step, "batch-" + key, cap, 5, persistence._now() + 300, 0, 1440,
                  "fixture approval")


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    clock = [int(time.time())]
    monkeypatch.setattr(persistence, "_now", lambda: clock[0])
    store = make_store(tmp_path / "store.db")
    store.authorize(launch())
    return store, clock


def payload_fence(store, handle, payload=PAYLOAD):
    return store.payload_fence(handle, payload=payload, envelope_sender=SENDER, recipients=(RECIPIENT,))


def test_reserve_consume_accept_and_followup(runtime):
    store, clock = runtime
    attempt = store.reserve("launch", msg())
    assert rows(store.path, "SELECT state FROM attempts") == [("reserved",)]
    handle = store.arm(attempt)
    with pytest.raises(Denied, match="already used"):
        store.arm(attempt)
    with payload_fence(store, handle):
        pass
    with pytest.raises(Denied, match="already used"):
        with payload_fence(store, handle):
            pytest.fail("permit reused")
    store.record_result(handle, "accepted", evidence="fixture final accept")
    assert rows(store.path, "SELECT state FROM attempts") == [("accepted",)]
    assert rows(store.path, "SELECT message_id FROM acceptances") == [(msg().id,)]
    clock[0] += 3
    store.authorize(launch(key="followup", step=2))
    touch = replace(msg(), id="followup@example.test", in_reply_to=msg().id)
    with pytest.raises(Denied, match="not due"):
        store.reserve("followup", touch)
    clock[0] += 2
    store.reserve("followup", touch)
    revision = store.status()["revision"]
    assert rows(store.path, "SELECT revision FROM operational_events ORDER BY revision") == [
        (rev,) for rev in range(1, revision + 1)
    ]


@pytest.mark.parametrize("change", ["STOP", "suppression", "payload", "recipient", "expired", "scan"])
def test_final_fence_refuses_changed_authority(runtime, change):
    store, clock = runtime
    attempt = store.reserve("launch", msg())
    handle = store.arm(attempt)
    recipients, payload = (RECIPIENT,), PAYLOAD
    if change == "STOP":
        store.set_stop(True, decision="operator stop")
    elif change == "suppression":
        store.suppress("email", RECIPIENT, "UNSUBSCRIBE", evidence="verified opt-out")
    elif change == "payload":
        payload = b"changed bytes"
    elif change == "recipient":
        recipients = (RECIPIENT, OTHER)
    elif change == "expired":
        clock[0] += 301
    else:
        store.begin_reconciliation()
    with pytest.raises(Denied):
        with store.payload_fence(handle, payload=payload, envelope_sender=SENDER, recipients=recipients):
            pytest.fail("fence was bypassed")
    assert rows(store.path, "SELECT state FROM attempts") == [("armed",)]
    store.record_result(handle, "rejected", evidence="payload did not cross local handoff")
    if change == "STOP":
        store.set_stop(False, decision="sandbox test")
        with pytest.raises(Denied, match="invalidated"):
            store.reserve("launch", msg(2))


def test_ambiguity_needs_review_and_stale_scan_cannot_apply(runtime):
    store, _ = runtime
    attempt = store.reserve("launch", msg())
    handle = store.arm(attempt)
    with pytest.raises(RuntimeError, match="after handoff"):
        with payload_fence(store, handle):
            raise RuntimeError("after handoff")
    store.record_result(handle, "ambiguous", evidence="fixture transport interruption")
    with pytest.raises(Denied, match="unresolved"):
        store.reserve("launch", msg(2))
    scan, rev = store.begin_reconciliation()
    store.exclude_prior_contact(OTHER, evidence="new reviewed evidence")
    with pytest.raises(Denied, match="Stale"):
        store.finish_reconciliation(scan, rev, snapshot=SNAPSHOT, snapshot_sha256=SNAPSHOT_SHA, coverage=COVERAGE, review="stale")
    assert reconcile(store) == "blocked"
    with pytest.raises(Denied, match="Outcome evidence"):
        reconcile(store, resolutions=[(attempt, "rejected", "")])
    assert reconcile(store, resolutions=[(attempt, "accepted", "exact Sent match reviewed")]) == "clean"
    assert rows(store.path, "SELECT state FROM attempts") == [("accepted",)]
    with pytest.raises(Denied, match="Reconciliation changed"):
        store.reserve("launch", msg(2))
    store.authorize(launch(key="fresh"))
    with pytest.raises(Denied, match="Prior contact"):
        store.reserve("fresh", msg(2))


def test_apply_rollback_including_event_and_revision(runtime):
    store, _ = runtime
    scan, rev = store.begin_reconciliation()
    with pytest.raises(Denied, match="Invalid permanent suppression"):
        store.finish_reconciliation(
            scan, rev, snapshot=SNAPSHOT, snapshot_sha256=SNAPSHOT_SHA, coverage=COVERAGE, review="fixture",
            quarantines=[("q", "uncertain", "provenance")],
            suppressions=[("email", OTHER, "UNSUBSCRIBE", "valid"), ("email", RECIPIENT, "INVALID", "bad")],
        )
    assert store.status()["revision"] == rev
    assert rows(store.path, "SELECT id FROM quarantine") == []
    assert rows(store.path, "SELECT value FROM permanent_suppressions") == []
    assert rows(store.path, "SELECT status FROM reconciliations WHERE id=(SELECT current_reconciliation FROM control)") == [
        ("scanning",),
    ]


def test_reservation_rollback_and_native_constraints(runtime):
    store, _ = runtime
    rev = store.status()["revision"]
    with closing(connect(store.path)) as db:
        db.execute("""CREATE TRIGGER injected_failure BEFORE INSERT ON reservations
                      BEGIN SELECT RAISE(ABORT, 'injected after attempt insert'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        store.reserve("launch", msg())
    assert store.status()["revision"] == rev
    assert rows(store.path, "SELECT id FROM messages") == []
    assert rows(store.path, "SELECT id FROM attempts") == []
    with closing(connect(store.path)) as db:
        db.execute("DROP TRIGGER injected_failure")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute("INSERT INTO reservations VALUES ('missing','launch',0,NULL)")
    attempt = store.reserve("launch", msg())
    store.cancel(attempt, evidence="no local payload boundary reached")
    with closing(connect(store.path)) as db, pytest.raises(sqlite3.IntegrityError, match="invalid attempt transition"):
        db.execute("UPDATE attempts SET state='armed' WHERE id=?", (attempt,))


def test_persistent_limits_pacing_and_launch_supersession(runtime):
    store, clock = runtime
    store.authorize(launch(key="superseding", cap=1))
    with pytest.raises(Denied, match="superseded"):
        store.reserve("launch", msg())
    handle = store.arm(store.reserve("superseding", msg()))
    with payload_fence(store, handle):
        pass
    store.record_result(handle, "accepted", evidence="accepted")
    reopened = OperationalStore(store.path)
    with pytest.raises(Denied, match="cap"):
        reopened.reserve("superseding", msg(2))
    reopened.authorize(launch(key="next"))
    with pytest.raises(Denied, match="pacing"):
        reopened.reserve("next", msg(2))
    clock[0] += 3
    reopened.reserve("next", msg(2))


def _reserve_child(path, ready, start, output):
    store = OperationalStore(path)
    ready.put(os.getpid())
    start.wait(5)
    try:
        output.put(("reserved", store.reserve("launch", msg())))
    except Denied:
        output.put(("denied", None))


def test_multi_process_reservation_unique(tmp_path):
    store = make_store(tmp_path / "race.db")
    store.authorize(launch())
    ctx = multiprocessing.get_context("spawn")
    ready, output, start = ctx.Queue(), ctx.Queue(), ctx.Event()
    processes = [ctx.Process(target=_reserve_child, args=(store.path, ready, start, output)) for _ in range(2)]
    try:
        for proc in processes:
            proc.start()
        for _ in processes:
            ready.get(timeout=8)
        start.set()
        assert sorted(output.get(timeout=8)[0] for _ in processes) == ["denied", "reserved"]
    finally:
        for proc in processes:
            proc.join(2)
            if proc.is_alive():
                proc.kill()
                proc.join(2)
    assert rows(store.path, "SELECT COUNT(*) FROM reservations") == [(1,)]
    assert rows(store.path, "SELECT COUNT(*) FROM attempts") == [(1,)]


def test_writer_contention_is_bounded(runtime):
    store, _ = runtime
    with closing(connect(store.path)) as db, transaction(db):
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            store.reserve("launch", msg())
        assert 0.8 < time.monotonic() - started < 3
    assert rows(store.path, "SELECT COUNT(*) FROM attempts") == [(0,)]


def test_kill_during_payload_fence_preserves_armed_and_rolls_back_pending(tmp_path):
    store = make_store(tmp_path / "crash.db")
    store.authorize(launch())
    attempt = store.reserve("launch", msg())
    script = """
import sys
from leadforge.operational.store import OperationalStore
store = OperationalStore(sys.argv[1])
handle = store.arm(sys.argv[2])
with store.payload_fence(handle, payload=b'test payload', envelope_sender='sender@example.test',
                         recipients=('one@example.test',)):
    print('armed and fenced', flush=True)
    sys.stdin.read()
"""
    proc = subprocess.Popen([sys.executable, "-c", script, str(store.path), attempt],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        import select
        assert select.select([proc.stdout], [], [], 8)[0]
        assert proc.stdout.readline().strip() == "armed and fenced"
    finally:
        proc.kill()
        proc.communicate(timeout=5)
    assert rows(store.path, "SELECT state FROM attempts") == [("armed",)]
    assert rows(store.path, "SELECT consumed_at IS NOT NULL FROM reservations") == [(1,)]
    assert rows(store.path, "SELECT kind FROM operational_events WHERE kind='PAYLOAD_HANDOFF'") == []
    with pytest.raises(Denied, match="already used"):
        OperationalStore(store.path).arm(attempt)
    assert reconcile(store) == "blocked"


def test_reconciliation_snapshot_identity_and_adoption(runtime):
    store, clock = runtime
    scan, rev = store.begin_reconciliation()
    with pytest.raises(Denied, match="digest mismatch"):
        store.finish_reconciliation(
            scan, rev, snapshot=b"altered content", snapshot_sha256=SNAPSHOT_SHA, coverage=COVERAGE,
            review="approved digest", observations=[("sent/42", {"uid": 42})],
        )
    assert store.status()["revision"] == rev
    adoption = ("manual@example.test", OTHER, SENDER, clock[0], "sent/42 exact recipient and sender")
    assert store.finish_reconciliation(
        scan, rev, snapshot=SNAPSHOT, snapshot_sha256=SNAPSHOT_SHA, coverage=COVERAGE,
        review="approved digest", observations=[("sent/42", {"uid": 42})], adoptions=[adoption],
    ) == "clean"
    assert reconcile(store, observations=[("sent/42", {"uid": 42})], adoptions=[adoption]) == "clean"
    assert rows(store.path, "SELECT COUNT(*) FROM acceptances") == [(1,)]
    with pytest.raises(Denied, match="Conflicting reconciliation observation"):
        reconcile(store, observations=[("sent/42", {"uid": 43})])
    assert rows(store.path, "SELECT COUNT(*) FROM reconciliation_observations") == [(1,)]


def test_daily_limit_counts_across_launches(tmp_path):
    store = make_store(tmp_path / "limits.db", daily_cap=1)
    store.authorize(launch())
    attempt = store.reserve("launch", msg())
    store.cancel(attempt, evidence="cancelled before payload")
    store.authorize(launch(key="second"))
    with pytest.raises(Denied, match="Sending cap"):
        store.reserve("second", msg(2))


def test_conflicting_freeze_and_orphan_reservation(historical, tmp_path):
    fields = dict(attempt_id="orphan", cohort_id="pilot", launch_id="old", batch_id="1",
                  business_id="other", step=1, recipient=OTHER, sender=SENDER, subject="historical",
                  message_id="orphan@example.test", list_sha256=DIGEST, template_sha256=DIGEST,
                  body_sha256=DIGEST, created_at_utc=TS)
    historical["reservations.jsonl"] = (json.dumps(fields) + "\n").encode()
    target = tmp_path / "orphan.db"
    migration.migrate(historical, "fixture", target)
    assert rows(target, "SELECT id,state FROM attempts WHERE id='orphan'") == [("orphan", "quarantined")]
    assert rows(target, "SELECT COUNT(*) FROM reservations") == [(0,)]
    assert rows(target, "SELECT source FROM quarantine WHERE id='attempt:orphan'") == [("reservations.jsonl:1",)]
    historical["cohorts/pilot.md"] = b"```freeze\nmalformed\n```\n"
    with pytest.raises(Denied, match="frozen cohort list missing"):
        migration.migrate(historical, "fixture", target)
    historical["cohorts/pilot.list.csv"] = csv_bytes(migration.LIST_COLS, [])
    with pytest.raises(legacy.FreezeError, match="malformed"):
        migration.migrate(historical, "fixture", target)
