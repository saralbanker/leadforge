"""SQLite Phase 2 regressions with TLS protocol fixtures and real process death."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime
from email.message import EmailMessage
from email.policy import SMTP
import sqlite3
import socket
import ssl
import subprocess
import sys
from threading import Event
import time

import pytest

from leadforge.operational import dispatch as transport, imap, phase2, reconcile
from leadforge.operational.store import Denied, Message, OperationalStore
from leadforge.operational.synthetic import decode, digest, encode
from test_operational_sqlite import DIGEST, OTHER, RECIPIENT, SENDER, launch, make_store


def rows(path, sql, params=()):
    from contextlib import closing

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql, params).fetchall()


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    path = tmp_path_factory.mktemp("tls")
    ca, key = path / "cert.pem", path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=leadforge.test", "-addext", "subjectAltName=DNS:smtp.leadforge.test,DNS:imap.leadforge.test",
         "-keyout", str(key), "-out", str(ca)],
        check=True, capture_output=True, timeout=10,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(ca, key)
    return ca, context


@pytest.fixture
def provider(tls, tmp_path):
    ca, context = tls
    endpoint = tmp_path / "mail.sock"
    with socket.socket(socket.AF_UNIX) as listener, ThreadPoolExecutor(max_workers=1) as pool:
        listener.bind(str(endpoint))
        listener.listen()
        listener.settimeout(4)

        def run(converse):
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(4)
                with context.wrap_socket(connection, server_side=True) as wire, wire.makefile("rb") as reader:
                    return converse(wire, reader)

        yield ca, endpoint, lambda converse: pool.submit(run, converse)


def serialized(index=1, *, step=1, body="Fixture\n.body", subject="Approved subject", parent=None):
    recipient = RECIPIENT if index == 1 else OTHER
    mail = EmailMessage(policy=SMTP)
    mid = f"phase2-{step}-{index}@example.test"
    mail["From"], mail["To"], mail["Subject"], mail["Message-ID"] = SENDER, recipient, subject, f"<{mid}>"
    if parent:
        mail["In-Reply-To"] = f"<{parent}>"
    mail.set_content(body)
    raw = mail.as_bytes()
    return Message(mid, f"business{index}", recipient, SENDER, DIGEST, digest(raw), subject,
                   digest(raw.split(b"\r\n\r\n", 1)[1]), parent), raw


def line_or_eof(reader):
    try:
        return reader.readline()
    except (BrokenPipeError, ConnectionResetError):
        return b""


def smtp(wire, reader, *, hook=lambda stage: None, final=b"250 stored\r\n", reject_at=None):
    wire.sendall(transport.GREETING)
    transcript = []
    for cmd, response in (
        (b"EHLO", b"250-leadforge.test\r\n250 AUTH PLAIN\r\n"),
        (b"AUTH", b"235 authenticated\r\n"),
        (b"MAIL FROM:", b"250 sender ok\r\n"),
        (b"RCPT TO:", b"250 recipient ok\r\n"),
        (b"DATA", b"354 go ahead\r\n"),
    ):
        line = line_or_eof(reader)
        if not line:
            return transcript, b""
        assert line.startswith(cmd)
        transcript.append(line)
        hook(cmd)
        if cmd == reject_at:
            wire.sendall(b"550 denied\r\n")
            return transcript, b""
        try:
            wire.sendall(response)
        except (BrokenPipeError, ConnectionResetError):
            return transcript, b""
    lines = []
    for line in iter(lambda: line_or_eof(reader), b""):
        if line == b".\r\n":
            hook(b"payload")
            if final:
                wire.sendall(final)
            break
        lines.append(line.removeprefix(b".") if line.startswith(b"..") else line)
    return transcript, b"".join(lines)


@pytest.fixture
def authorized(tmp_path, monkeypatch, provider):
    from leadforge.operational import store as persistence

    clock = [int(time.time())]
    monkeypatch.setattr(persistence, "_now", lambda: clock[0])
    store = make_store(tmp_path / "store.db")
    inspection, _ = capture(store, provider)
    reviewed = reconcile.review(store, inspection)
    assert apply(store, reviewed, approval(store, reviewed)) == "clean"
    store.authorize(launch())
    return store, clock


def send(store, provider, message=None, *, launch_id="launch"):
    ca, endpoint, _ = provider
    approved, raw = message or serialized()
    return transport.dispatch(store, launch_id, approved, raw, fixture_socket=endpoint, fixture_ca=ca)


@pytest.mark.parametrize(("stage", "change"), [
    (b"AUTH", "STOP"), (b"AUTH", "expiry"), (b"RCPT TO:", "STOP"), (b"RCPT TO:", "expiry"),
    (b"DATA", "STOP"), (b"DATA", "expiry"),
])
def test_stop_and_expiry_before_payload(authorized, provider, stage, change):
    store, clock = authorized

    def change_authority(command):
        if command == stage:
            if change == "STOP":
                OperationalStore(store.path).set_stop(True, decision="synthetic STOP committed")
            else:
                clock[0] += 301

    server = provider[2](lambda wire, reader: smtp(wire, reader, hook=change_authority))
    assert send(store, provider).state == "rejected"
    transcript, payload = server.result(timeout=5)
    assert any(line.startswith(b"RCPT TO:") for line in transcript)
    assert (b"DATA\r\n" in transcript) == (stage == b"DATA")
    assert payload == b""
    assert rows(store.path, "SELECT state FROM attempts") == [("rejected",)]
    assert rows(store.path, "SELECT * FROM acceptances") == []
    assert rows(store.path, "SELECT revision FROM operational_events WHERE kind='PAYLOAD_HANDOFF'") == []


@pytest.mark.parametrize(("reject_at", "final", "expected"), [
    (b"RCPT TO:", None, "rejected"), (b"DATA", None, "rejected"),
    (None, b"250 stored\r\n", "accepted"), (None, b"450 declined\r\n", "rejected"),
    (None, b"550 declined\r\n", "rejected"), (None, None, "ambiguous"),
])
def test_smtp_wire_identity_and_outcomes(authorized, provider, reject_at, final, expected):
    store, clock = authorized
    approved, raw = serialized()
    server = provider[2](lambda wire, reader: smtp(wire, reader, reject_at=reject_at, final=final))
    assert send(store, provider, (approved, raw)).state == expected
    transcript, payload = server.result(timeout=5)
    assert f"MAIL FROM:<{SENDER}>\r\n".encode() in transcript
    assert [line for line in transcript if line.startswith(b"RCPT")] == [f"RCPT TO:<{RECIPIENT}>\r\n".encode()]
    assert payload == (b"" if reject_at else raw)
    assert rows(store.path, "SELECT state FROM attempts") == [(expected,)]
    assert bool(rows(store.path, "SELECT * FROM acceptances")) == (expected == "accepted")
    if expected == "ambiguous":
        clock[0] += 10
        with pytest.raises(Denied, match="unresolved transmission"):
            send(store, provider, serialized(2))


def test_identity_binding_and_tls_hostname(authorized, provider, monkeypatch):
    store, _ = authorized
    approved, raw = serialized()
    with pytest.raises(Denied, match="approved identity"):
        send(store, provider, (replace(approved, recipient=OTHER), raw))
    with pytest.raises(Denied, match="approved identity"):
        send(store, provider, (approved, raw.replace(b".body", b".evil")))
    assert rows(store.path, "SELECT * FROM attempts") == []
    original = transport._SMTP.__init__

    def wrong_hostname(self, *args, **kwargs):
        original(self, *args, **{**kwargs, "hostname": "wrong.leadforge.test"})

    monkeypatch.setattr(transport._SMTP, "__init__", wrong_hostname)
    server = provider[2](lambda *_: pytest.fail("wrong TLS hostname"))
    assert send(store, provider).state == "rejected"
    with pytest.raises(ssl.SSLError):
        server.result(timeout=5)


def test_concurrent_adapters_open_only_one_connection(authorized, provider):
    store, _ = authorized
    server = provider[2](smtp)
    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = [pool.submit(send, OperationalStore(store.path), provider) for _ in range(2)]
        outcomes = []
        for run in runs:
            try:
                outcomes.append(run.result(timeout=5).state)
            except Denied:
                outcomes.append("denied")
    assert sorted(outcomes) == ["accepted", "denied"]
    assert server.result(timeout=5)[1] == serialized()[1]
    assert len(rows(store.path, "SELECT * FROM attempts")) == 1


@pytest.mark.parametrize(("stage", "state", "transmitted"), [
    (b"AUTH", "reserved", False), (b"DATA", "armed", False), (b"payload", "armed", True),
])
def test_kill_actual_dispatch_subprocess(authorized, provider, tmp_path, stage, state, transmitted):
    store, clock = authorized
    approved, raw = serialized()
    identity, payload = tmp_path / "message.json", tmp_path / "message.eml"
    identity.write_bytes(encode(asdict(approved)))
    payload.write_bytes(raw)
    reached, released = Event(), Event()

    def pause(command):
        if command == stage:
            reached.set()
            assert released.wait(4)

    server = provider[2](lambda wire, reader: smtp(wire, reader, hook=pause, final=None))
    command = [sys.executable, "-m", "leadforge.operational.phase2", "--db", str(store.path), "dispatch",
               "--launch", "launch", "--message", str(identity), "--payload", str(payload),
               "--fixture-socket", str(provider[1]), "--fixture-ca", str(provider[0])]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            assert reached.wait(4)
            assert rows(store.path, "SELECT state FROM attempts") == [(state,)]
            child.kill()
            assert child.wait(3) == -9
        finally:
            released.set()
    assert server.result(timeout=5)[1] == (raw if transmitted else b"")
    assert rows(store.path, "SELECT state FROM attempts") == [(state,)]
    assert rows(store.path, "SELECT * FROM acceptances") == []
    assert bool(rows(store.path, "SELECT consumed_at FROM reservations WHERE consumed_at IS NOT NULL")) == (state == "armed")
    # The subprocess uses the system clock while the parent fixture holds its initial time.
    clock[0] = max(clock[0], rows(store.path, "SELECT MAX(ts) FROM operational_events")[0][0])
    with pytest.raises(Denied, match="unresolved transmission"):
        send(store, provider)


def imap_provider(wire, reader, *, messages=None, refuse=None, wrong_uid=False, rollover=False, delay=0):
    messages = messages or {}
    wire.sendall(b"* OK synthetic IMAP\r\n")
    commands = []
    folder = None
    examines = 0
    for line in iter(lambda: line_or_eof(reader), b""):
        tag, command = line.rstrip(b"\r\n").split(b" ", 1)
        commands.append(command)
        if delay:
            time.sleep(delay)
        if command == f'LOGIN "{SENDER}" "fixture"'.encode():
            untagged, response = b"", b"OK login"
        elif command.startswith(b'EXAMINE "'):
            selected = command.split(b'"')[1].decode()
            examines = examines + 1 if selected == folder else 1
            folder = selected
            assert folder in imap.FOLDERS.values()
            if folder == refuse:
                untagged, response = b"", b"NO unavailable"
            else:
                validity = 222 if rollover and examines == 2 else 111
                next_uid = max(messages.get(folder, {0: None}), default=0) + 1
                untagged = f"* OK [UIDVALIDITY {validity}]\r\n* OK [UIDNEXT {next_uid}]\r\n".encode()
                response = b"OK [READ-ONLY] examined"
        elif command.startswith(b"UID SEARCH UID 1:"):
            assert int(command.split(b":")[-1]) == max(messages[folder])
            uids = b" ".join(str(uid).encode() for uid in messages[folder])
            untagged, response = b"* SEARCH " + uids + b"\r\n", b"OK search"
        elif command.startswith(b"UID FETCH "):
            _, _, uid, spec = command.split(b" ", 3)
            assert spec == b"(UID INTERNALDATE BODY.PEEK[])"
            uid = int(uid)
            received_at, raw = messages[folder][uid]
            date = datetime.fromtimestamp(received_at, UTC).strftime("%d-%b-%Y %H:%M:%S +0000")
            header = f'* 999 FETCH (UID {uid + wrong_uid} INTERNALDATE "{date}" BODY[] {{{len(raw)}}}\r\n'
            untagged, response = header.encode() + raw + b")\r\n", b"OK fetched"
        else:
            assert command == b"LOGOUT"
            untagged, response = b"* BYE logout\r\n", b"OK logout"
        try:
            wire.sendall(untagged + tag + b" " + response + b"\r\n")
        except (BrokenPipeError, ConnectionResetError):
            break
        if command == b"LOGOUT":
            break
    return commands


def capture(store, provider, **kwargs):
    ca, endpoint, start = provider
    server = start(lambda wire, reader: imap_provider(wire, reader, **kwargs))
    inspected = reconcile.inspect(store, account=SENDER, fixture_socket=endpoint, fixture_ca=ca)
    return inspected, server.result(timeout=5)


def keys(raw):
    return dict(approved_sha256=digest(raw), expected_revision=decode(raw)["inspection"]["base_revision"])


def approval(store, raw):
    return reconcile.approve(store, raw, decision="Reviewed this pinned fixture", **keys(raw))


def apply(store, raw, grant):
    return reconcile.apply(store, raw, approval=grant, **keys(raw))


def test_inspection_review_binding_and_idempotence(authorized, provider, tmp_path):
    store, _ = authorized
    before = store.status()
    inspected, commands = capture(store, provider)
    assert len([cmd for cmd in commands if cmd.startswith(b"EXAMINE")]) == 10
    assert store.status() == before
    review = reconcile.review(store, inspected)
    assert review == reconcile.review(store, inspected)
    assert store.status() == before
    assert all(decode(review)["coverage"].values())
    with pytest.raises(Denied, match="No matching"):
        apply(store, review, before["revision"] + 1)
    assert store.status() == before
    grant = approval(store, review)
    assert grant == before["revision"] + 1
    with pytest.raises(Denied, match="digest"):
        reconcile.apply(store, review + b"\n", approval=grant, **keys(review))
    changed = decode(review)
    changed["effects"]["sequence_blocks"].append(["pilot", "business1", RECIPIENT, "forged"])
    changed = encode(changed)
    with pytest.raises(Denied, match="No matching"):
        apply(store, changed, grant)
    assert store.status()["revision"] == grant
    assert apply(store, review, grant) == "clean"
    assert store.status()["revision"] == grant + 2
    assert rows(store.path, "SELECT start_revision,snapshot_bytes FROM reconciliations WHERE id=?",
                (store.status()["current_reconciliation"],)) == [(grant + 1, review)]
    assert apply(store, review, grant) == "clean"
    assert store.status()["revision"] == grant + 2
    with pytest.raises(Denied, match="Reconciliation changed"):
        send(store, provider)
    with pytest.raises(FileExistsError):
        from leadforge.operational.synthetic import write_artifact
        immutable = tmp_path / "inspection.json"
        write_artifact(immutable, inspected)
        write_artifact(immutable, b"replace")


def test_cli_mixed_flags_and_legacy_containment(authorized):
    store, _ = authorized
    before = store.status()
    for args in (
        ["inspect", "--account", SENDER, "--fixture-socket", "unopened", "--fixture-ca", "unopened", "--approval", "1"],
        ["dry-run", "--account", SENDER, "--fixture-socket", "unopened", "--fixture-ca", "unopened", "--triage-attempt", "x"],
        ["apply", "--review", "unopened", "--digest", DIGEST, "--revision", "1", "--approval", "2", "--mailbox", "x"],
        ["dispatch", "--launch", "launch", "--live"],
    ):
        with pytest.raises(SystemExit) as error:
            phase2.main(["--db", str(store.path), *args])
        assert error.value.code == 2
    from leadforge.outreach.deliverer import SMTPEmailDeliverer, SendGateRefused
    from scripts import e1_day, e1_reconcile, e1_seed_dnc, e1_send

    for run, args in ((e1_day.main, ["--cohort", "E1"]), (e1_reconcile.main, []), (e1_send.main, ["--cohort", "E1", "--live"])):
        assert run(args) == 2
    assert e1_seed_dnc.main(["--own", SENDER]) == 2
    with pytest.raises(SendGateRefused, match="quarantined"):
        SMTPEmailDeliverer()._connect_and_send(None, RECIPIENT, _boundary_verified=True)
    assert store.status() == before


@pytest.mark.parametrize("failure", ["no-folder", "wrong-uid", "uid-rollover", "total-timeout"])
def test_incomplete_imap_is_blocking(authorized, provider, monkeypatch, failure):
    store, clock = authorized
    sent = imap.FOLDERS["sent"]
    params = dict(messages={sent: {41: (clock[0], serialized()[1])}})
    if failure == "no-folder":
        params["refuse"] = imap.FOLDERS["all_mail"]
    elif failure == "wrong-uid":
        params["wrong_uid"] = True
    elif failure == "uid-rollover":
        params["rollover"] = True
    else:
        params["delay"] = 0.025
        monkeypatch.setattr(reconcile, "SCAN_TIMEOUT", 0.17)
    original = store.status()
    start = time.monotonic()
    inspected, commands = capture(store, provider, **params)
    assert time.monotonic() - start < 0.75
    assert store.status() == original
    assert b"UID FETCH 41 (UID INTERNALDATE BODY.PEEK[])" in commands
    reviewed = reconcile.review(store, inspected)
    assert not all(decode(reviewed)["coverage"].values())
    assert apply(store, reviewed, approval(store, reviewed)) == "blocked"
    with pytest.raises(Denied, match="Reconciliation missing, blocked or stale"):
        send(store, provider)


def dsn(mid, *, recipient=RECIPIENT, event="dsn@example.test", status="5.7.1"):
    named = f"Final-Recipient: rfc822; {recipient}\r\n" if recipient else ""
    return (
        f"From: mailer-daemon@example.test\r\nMessage-ID: <{event}>\r\n"
        "MIME-Version: 1.0\r\nContent-Type: multipart/report; report-type=delivery-status; boundary=d\r\n\r\n"
        "--d\r\nContent-Type: text/plain\r\n\r\nDelivery report\r\n"
        "--d\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; mx.example.test\r\n\r\n"
        f"{named}Action: failed\r\nStatus: {status}\r\n\r\n"
        f"--d\r\nContent-Type: text/rfc822-headers\r\n\r\nMessage-ID: <{mid}>\r\n\r\n--d--\r\n"
    ).encode()


@pytest.mark.parametrize("conflict", [None, "recipient", "body", "subject", "mid", "duplicate", "case",
                                     "unnamed-dsn", "wrong-dsn-recipient", "conflicting-dsn", "reserved"])
def test_exact_sent_and_named_dsn_against_dispatch(authorized, provider, conflict):
    store, clock = authorized
    message, raw = serialized()
    attempt = store.reserve("launch", message)
    if conflict != "reserved":
        store.arm(attempt)
    sent = {41: (clock[0], raw)}
    if conflict in {"body", "subject", "recipient", "mid", "case"}:
        old, new = {
            "body": (b".body", b".other"), "subject": (b"Approved subject", b"Wrong subject"),
            "recipient": (RECIPIENT.encode(), OTHER.encode()), "mid": (message.id.encode(), b"another@example.test"),
            "case": (message.id.encode(), message.id.upper().encode()),
        }[conflict]
        sent[41] = clock[0], raw.replace(old, new)
    if conflict == "duplicate":
        sent[42] = clock[0], raw
    else:
        assert len(sent) == 1
    recipient = {"unnamed-dsn": None, "wrong-dsn-recipient": OTHER}.get(conflict, RECIPIENT)
    inbox = {61: (clock[0], dsn(message.id, recipient=recipient))}
    spam = {17: (clock[0], dsn(message.id, status="5.1.1"))} if conflict == "conflicting-dsn" else {}
    captured, commands = capture(store, provider, messages={
        imap.FOLDERS["sent"]: sent, imap.FOLDERS["inbox"]: inbox, imap.FOLDERS["spam"]: spam,
    })
    assert b"UID FETCH 41 (UID INTERNALDATE BODY.PEEK[])" in commands
    assert not any(cmd.startswith((b"SELECT", b"STORE", b"EXPUNGE", b"FETCH")) for cmd in commands)
    proposed = reconcile.review(store, captured)
    effects = decode(proposed)["effects"]
    if conflict is None:
        assert len(effects["resolutions"]) == len(effects["suppressions"]) == 1
        assert decode(effects["suppressions"][0][-1].encode())["status"] == "5.7.1"
        assert apply(store, proposed, approval(store, proposed)) == "clean"
        proof = rows(store.path, "SELECT evidence FROM acceptances")[0][0]
        assert decode(proof.encode())["uid"] == 41
        assert rows(store.path, "SELECT value,classification FROM permanent_suppressions") == [(RECIPIENT, "HARD_BOUNCE_5XX")]
        clock[0] += 10
        store.authorize(launch(key="fresh", step=2))
        with pytest.raises(Denied, match="Permanent suppression"):
            send(store, provider, serialized(step=2, parent=message.id), launch_id="fresh")
    else:
        assert not effects["suppressions"]
        assert apply(store, proposed, approval(store, proposed)) == "blocked"
        accepted = conflict in {"unnamed-dsn", "wrong-dsn-recipient", "conflicting-dsn"}
        assert bool(rows(store.path, "SELECT * FROM acceptances")) == accepted
        assert rows(store.path, "SELECT * FROM permanent_suppressions") == []
        assert rows(store.path, "SELECT id FROM quarantine WHERE resolution IS NULL")


def test_stale_approval_and_stop_revocation(authorized, provider):
    store, clock = authorized
    inspection, _ = capture(store, provider)
    proposal = reconcile.review(store, inspection)
    grant = approval(store, proposal)
    store.set_stop(True, decision="STOP between review and apply")
    state = store.status()
    with pytest.raises(Denied, match="Stale"):
        apply(store, proposal, grant)
    assert store.status() == state
    store.set_stop(False, decision="sandbox test")
    with pytest.raises(Denied, match="invalidated"):
        send(store, provider)
    clock[0] += 1
    store.authorize(launch(key="fresh"))


def test_crashed_apply_remains_blocking_and_new_apply_supersedes(authorized, provider, tmp_path):
    store, clock = authorized
    inspection, _ = capture(store, provider)
    proposal = reconcile.review(store, inspection)
    path, marker = tmp_path / "review.json", tmp_path / "applying"
    path.write_bytes(proposal)
    grant = approval(store, proposal)
    worker = """
import sys, time
from pathlib import Path
from leadforge.operational import reconcile
from leadforge.operational.store import OperationalStore
db, raw, digest, base, grant, marker = sys.argv[1:]
store = OperationalStore(db)
def interrupted(*args, **kwargs):
    Path(marker).touch()
    time.sleep(30)
store.finish_reconciliation = interrupted
reconcile.apply(store, Path(raw).read_bytes(), approved_sha256=digest, expected_revision=int(base), approval=int(grant))
"""
    args = [sys.executable, "-c", worker, str(store.path), str(path), digest(proposal),
            str(keys(proposal)["expected_revision"]), str(grant), str(marker)]
    with subprocess.Popen(args) as child:
        try:
            until = time.monotonic() + 4
            while not marker.exists() and time.monotonic() < until and child.poll() is None:
                time.sleep(0.02)
            assert marker.exists()
            assert rows(store.path, "SELECT status FROM reconciliations WHERE id=?",
                        (store.status()["current_reconciliation"],)) == [("scanning",)]
        finally:
            child.kill()
        assert child.wait(3) == -9
    # Continue the fixture clock from the scan marker committed by the subprocess.
    clock[0] = max(clock[0], rows(store.path, "SELECT MAX(ts) FROM operational_events")[0][0])
    with pytest.raises(Denied, match="Reconciliation missing, blocked or stale"):
        send(store, provider)
    with pytest.raises(Denied, match="Interrupted"):
        apply(store, proposal, grant)
    inspection, _ = capture(store, provider)
    new = reconcile.review(store, inspection)
    assert apply(store, new, approval(store, new)) == "clean"
    assert rows(store.path, "SELECT status FROM reconciliations WHERE id=?", (f"phase2-{digest(proposal)}",)) == [
        ("superseded",),
    ]


def test_same_store_unknown_smtp_resolved_then_reply_blocks_followup(authorized, provider):
    store, clock = authorized
    approved, raw = serialized()
    server = provider[2](lambda wire, reader: smtp(wire, reader, final=None))
    assert send(store, provider).state == "ambiguous"
    assert server.result(timeout=5)[1] == raw
    with pytest.raises(Denied, match="unresolved transmission"):
        send(store, provider, serialized(2))
    reply = EmailMessage(policy=SMTP)
    reply["From"], reply["To"] = RECIPIENT, SENDER
    reply["Subject"], reply["Message-ID"] = "Re: Approved subject", "<reply@example.test>"
    reply["In-Reply-To"] = f"<{approved.id}>"
    reply.set_content("Thank you, can you tell me more?")
    inspection, _ = capture(store, provider, messages={
        imap.FOLDERS["sent"]: {10: (clock[0], raw)},
        imap.FOLDERS["all_mail"]: {20: (clock[0], reply.as_bytes())},
    })
    proposed = reconcile.review(store, inspection)
    assert apply(store, proposed, approval(store, proposed)) == "clean"
    assert rows(store.path, "SELECT state FROM attempts") == [("accepted",)]
    assert rows(store.path, "SELECT message_id FROM acceptances") == [(approved.id,)]
    assert rows(store.path, "SELECT value FROM permanent_suppressions") == []
    assert rows(store.path, "SELECT recipient FROM sequence_blocks") == [(RECIPIENT,)]
    clock[0] += 10
    store.authorize(launch(key="step2", step=2))
    with pytest.raises(Denied, match="Sequence blocked"):
        send(store, provider, serialized(step=2, parent=approved.id), launch_id="step2")
    store.authorize(launch(key="repeat"))
    with pytest.raises(Denied, match="Conflicting attempt|Prior contact"):
        send(store, provider, serialized(), launch_id="repeat")


def test_cmp34_stays_open_and_confirmed_acceptance_stays_preserved(authorized, provider):
    store, _ = authorized
    server = provider[2](smtp)
    assert send(store, provider).state == "accepted"
    server.result(timeout=5)
    original = rows(store.path, "SELECT * FROM acceptances")
    scan, rev = store.begin_reconciliation()
    from leadforge.operational.store import REQUIRED_FOLDERS

    raw = b"historical incident marker fixture"
    assert store.finish_reconciliation(
        scan, rev, snapshot=raw, snapshot_sha256=digest(raw), coverage=dict.fromkeys(REQUIRED_FOLDERS, False),
        review="Simulate imported unresolved evidence",
        quarantines=[("CMP-34", "Unknown historical batch transmission", "Pinned founder incident fixture")],
    ) == "blocked"
    inspection, _ = capture(store, provider)
    reviewed = reconcile.review(store, inspection)
    assert apply(store, reviewed, approval(store, reviewed)) == "blocked"
    assert rows(store.path, "SELECT resolution FROM quarantine WHERE id='CMP-34'") == [(None,)]
    assert rows(store.path, "SELECT * FROM acceptances") == original


def test_payload_timeout_bounds_writer_lock(authorized, provider, monkeypatch):
    store, _ = authorized
    original = transport._SMTP.__enter__

    def constrain_send_buffer(self):
        result = original(self)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        return result

    monkeypatch.setattr(transport._SMTP, "__enter__", constrain_send_buffer)
    peer_at_data = Event()
    read_payload = Event()

    def pause(stage):
        if stage == b"DATA":
            peer_at_data.set()

    def stalled(wire, reader):
        class PausedReader:
            def readline(self):
                if peer_at_data.is_set():
                    assert read_payload.wait(3)
                return reader.readline()
        return smtp(wire, PausedReader(), hook=pause, final=None)

    server = provider[2](stalled)
    message = serialized(body="\n".join(["A" * 72] * 3000))
    try:
        start = time.monotonic()
        assert send(store, provider, message).state == "ambiguous"
        assert peer_at_data.is_set()
        assert time.monotonic() - start < 1.8
        assert rows(store.path, "SELECT * FROM acceptances") == []
        store.set_stop(True, decision="writer released after bounded payload timeout")
    finally:
        read_payload.set()
    _, seen = server.result(timeout=5)
    assert seen != message[1]


def test_no_lock_during_final_smtp_acceptance_wait(authorized, provider):
    store, _ = authorized
    committed = []

    def stop_after_payload(stage):
        if stage == b"payload":
            OperationalStore(store.path).set_stop(True, decision="STOP after irreversible transmission")
            committed.append(True)

    server = provider[2](lambda wire, reader: smtp(wire, reader, hook=stop_after_payload))
    assert send(store, provider).state == "accepted"
    assert server.result(timeout=5)[1] == serialized()[1]
    assert committed and store.status()["stopped"]
    assert rows(store.path, "SELECT kind FROM operational_events ORDER BY revision DESC LIMIT 3") == [
        ("TRANSMISSION_RESULT",), ("STOP",), ("PAYLOAD_HANDOFF",),
    ]


def test_apply_effects_rollback_under_real_sqlite_error(authorized, provider):
    store, clock = authorized
    approved, raw = serialized()
    attempt = store.reserve("launch", approved)
    store.arm(attempt)
    inspection, _ = capture(store, provider, messages={
        imap.FOLDERS["sent"]: {40: (clock[0], raw)},
        imap.FOLDERS["inbox"]: {5: (clock[0], dsn(approved.id))},
    })
    reviewed = reconcile.review(store, inspection)
    grant = approval(store, reviewed)
    with sqlite3.connect(store.path) as db:
        db.execute("""
            CREATE TRIGGER force_phase2_rollback BEFORE INSERT ON permanent_suppressions
            BEGIN SELECT RAISE(ABORT, 'fixture rollback'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="fixture rollback"):
        apply(store, reviewed, grant)
    assert store.status()["revision"] == grant + 1
    assert rows(store.path, "SELECT state FROM attempts") == [("armed",)]
    for table in ("reconciliation_observations", "acceptances", "permanent_suppressions", "sequence_blocks"):
        assert rows(store.path, f"SELECT * FROM {table}") == []
    assert rows(store.path, "SELECT status FROM reconciliations WHERE id=?",
                (store.status()["current_reconciliation"],)) == [("scanning",)]


def test_malformed_tagged_imap_reply_stays_incomplete(authorized, provider):
    store, _ = authorized
    ca, endpoint, start = provider

    def malformed(wire, incoming):
        wire.sendall(b"* OK leadforge-synthetic IMAP\r\n")
        tag = incoming.readline().split(b" ", 1)[0]
        wire.sendall(tag + b" \r\n")

    status = store.status()
    server = start(malformed)
    captured = decode(reconcile.inspect(store, account=SENDER, fixture_socket=endpoint, fixture_ca=ca))
    server.result(timeout=5)
    assert not any(captured["coverage"].values())
    assert "Missing IMAP tagged status" in captured["mailbox"]["unavailable"][-1]
    assert store.status() == status


def test_same_batch_preallocated_id_pacing_and_caps_survive_restart(authorized, provider):
    store, clock = authorized
    store.authorize(launch(key="limited", cap=2))
    first = serialized()
    observed = []

    def confirm_preallocated(stage):
        if stage == b"AUTH":
            observed.extend(rows(store.path, "SELECT message_id,state FROM attempts"))

    server = provider[2](lambda wire, reader: smtp(wire, reader, hook=confirm_preallocated))
    assert send(store, provider, first, launch_id="limited").state == "accepted"
    assert server.result(timeout=5)[1] == first[1]
    assert observed == [(first[0].id, "reserved")]
    reopened = OperationalStore(store.path)
    second = serialized(2)
    with pytest.raises(Denied, match="Persistent pacing"):
        send(reopened, provider, second, launch_id="limited")
    clock[0] += 3
    server = provider[2](lambda wire, reader: smtp(wire, reader, reject_at=b"RCPT TO:"))
    assert send(reopened, provider, second, launch_id="limited").state == "rejected"
    assert not server.result(timeout=5)[1]
    clock[0] += 3
    retry = replace(second[0], id="retry@example.test")
    other_bytes = second[1].replace(second[0].id.encode(), retry.id.encode())
    retry = replace(retry, payload_sha256=digest(other_bytes))
    with pytest.raises(Denied, match="Sending cap"):
        send(OperationalStore(store.path), provider, (retry, other_bytes), launch_id="limited")
    assert len(rows(store.path, "SELECT * FROM reservations")) == 2


def test_pause_blocks_followup_and_retry_through_dispatch_after_restart(authorized, provider):
    store, clock = authorized
    first, refused = serialized(), serialized(2)
    server = provider[2](smtp)
    assert send(store, provider, first).state == "accepted"
    assert server.result(timeout=5)[1] == first[1]
    clock[0] += 3
    server = provider[2](lambda wire, reader: smtp(wire, reader, reject_at=b"RCPT TO:"))
    assert send(store, provider, refused).state == "rejected"
    assert not server.result(timeout=5)[1]
    clock[0] += 5
    store.authorize(launch(key="followup", step=2))
    store.set_stop(True, decision="Fixture delivery review")
    reopened = OperationalStore(store.path)
    followup = serialized(step=2, parent=first[0].id)
    retry = replace(refused[0], id="retry@example.test")
    retry_bytes = refused[1].replace(refused[0].id.encode(), retry.id.encode())
    retry = replace(retry, payload_sha256=digest(retry_bytes))
    for launch_id, message in (("followup", followup), ("launch", (retry, retry_bytes))):
        with pytest.raises(Denied, match="STOP"):
            send(reopened, provider, message, launch_id=launch_id)
    assert rows(store.path, "SELECT state FROM attempts ORDER BY started_at") == [("accepted",), ("rejected",)]


@pytest.mark.parametrize(("reply", "suppressed"), [
    (b"554-5.7.1 Policy refused\r\n554 5.7.1 Contact recipient administrator\r\n", True),
    (b"451 4.7.1 Try again later\r\n", False),
])
def test_smtp_refusal_retains_diagnostic_and_blocks_only_permanent_failure(authorized, provider, reply, suppressed):
    store, clock = authorized
    approved, raw = serialized()
    server = provider[2](lambda wire, reader: smtp(wire, reader, final=reply))
    result = send(store, provider, (approved, raw))
    assert result.state == "rejected"
    assert reply.decode().rstrip().replace("\r\n", "\n") in result.evidence
    assert server.result(timeout=5)[1] == raw
    assert rows(store.path, "SELECT COUNT(*) FROM acceptances") == [(0,)]
    clock[0] += 3
    if suppressed:
        assert rows(store.path, "SELECT classification,raw_reason FROM permanent_suppressions") == [
            ("HARD_BOUNCE_5XX", reply.decode().rstrip().replace("\r\n", "\n"))]
        with pytest.raises(Denied, match="Permanent suppression"):
            send(OperationalStore(store.path), provider, serialized(body="Different copy"))
    else:
        assert rows(store.path, "SELECT * FROM permanent_suppressions") == []


def test_phase2_rejects_store_fixture_scan_and_wrong_mailbox(tmp_path, provider):
    store = make_store(tmp_path / "store.db")
    store.authorize(launch())
    with pytest.raises(Denied, match="approved Phase 2 reconciliation"):
        send(store, provider)
    ca, socket_path, start = provider

    def other_mailbox(wire, incoming):
        wire.sendall(b"* OK other fixture mailbox\r\n")
        login = incoming.readline()
        tag, _, account, _ = login.split()
        assert account == b'"elsewhere@example.test"'
        wire.sendall(tag + b" OK login\r\n")
        for line in iter(lambda: line_or_eof(incoming), b""):
            tag, cmd = line.split(maxsplit=1)
            if cmd == b"LOGOUT\r\n":
                wire.sendall(b"* BYE closing\r\n" + tag + b" OK logout\r\n")
                return
            assert cmd.startswith(b"EXAMINE")
            wire.sendall(b"* OK [UIDVALIDITY 1]\r\n* OK [UIDNEXT 1]\r\n" + tag + b" OK [READ-ONLY] examined\r\n")

    server = start(other_mailbox)
    inspected = reconcile.inspect(store, fixture_socket=socket_path, fixture_ca=ca, account="elsewhere@example.test")
    server.result(timeout=5)
    proposed = reconcile.review(store, inspected)
    assert apply(store, proposed, approval(store, proposed)) == "clean"
    with pytest.raises(Denied, match="mailbox differs"):
        store.authorize(launch(key="new"))
    assert rows(store.path, "SELECT * FROM reservations") == []


def test_uid_conflict_keeps_previously_recorded_evidence(authorized, provider):
    store, clock = authorized
    approved, raw = serialized()
    attempt = store.reserve("launch", approved)
    store.arm(attempt)
    sent = imap.FOLDERS["sent"]
    all_mail = imap.FOLDERS["all_mail"]
    first, _ = capture(store, provider, messages={sent: {99: (clock[0], raw)}, all_mail: {101: (clock[0], raw)}})
    reviewed = reconcile.review(store, first)
    assert apply(store, reviewed, approval(store, reviewed)) == "clean"
    accepted = rows(store.path, "SELECT * FROM acceptances")
    before = rows(store.path, "SELECT evidence FROM reconciliation_observations ORDER BY id")
    assert len(before) == 2
    changed, _ = capture(store, provider, messages={sent: {99: (clock[0], raw.replace(b".body", b".other"))}})
    reviewed = reconcile.review(store, changed)
    assert apply(store, reviewed, approval(store, reviewed)) == "blocked"
    assert rows(store.path, "SELECT * FROM acceptances") == accepted
    assert rows(store.path, "SELECT evidence FROM reconciliation_observations ORDER BY id") == before
    assert any("conflicting immutable evidence" in detail for detail, in rows(store.path, "SELECT detail FROM quarantine"))


def test_cli_read_only_dry_run_and_review_then_apply(authorized, provider, tmp_path, capsys):
    store, _ = authorized
    before = store.status()
    path, proposed = tmp_path / "inspection.json", tmp_path / "review.json"
    commands = ["--db", str(store.path)]
    server = provider[2](imap_provider)
    assert phase2.main([*commands, "dry-run", "--account", SENDER, "--fixture-socket", str(provider[1]),
                        "--fixture-ca", str(provider[0]), "--output", str(path)]) == 0
    server.result(timeout=5)
    assert decode(capsys.readouterr().out.encode())["inspection_sha256"] == digest(path.read_bytes())
    assert phase2.main([*commands, "review", "--inspection", str(path), "--output", str(proposed)]) == 0
    assert store.status() == before
    binding = decode(capsys.readouterr().out.encode())
    args = ["--review", str(proposed), "--revision", str(binding["base_revision"]), "--digest", binding["review_sha256"]]
    assert phase2.main([*commands, "approve", *args, "--decision", "Fixture operator reviewed exact bytes"]) == 0
    grant = decode(capsys.readouterr().out.encode())["approval"]
    assert phase2.main([*commands, "apply", *args, "--approval", str(grant)]) == 0
    assert decode(capsys.readouterr().out.encode())["status"] == "clean"
