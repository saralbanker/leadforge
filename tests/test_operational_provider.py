"""Production-shaped SMTP and IMAP conversations using loopback-only TLS endpoints."""

from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime
from email.message import EmailMessage
from email.policy import SMTP
import os
import re
import socket
import ssl
import subprocess
import sys
from threading import Event
import time

import pytest

from leadforge.operational import dispatch, reconcile
from leadforge.operational.phase2 import main
from leadforge.operational.provider import Deadlines, Provider
from leadforge.operational.store import Campaign, Denied, Message, OperationalStore
from leadforge.operational.synthetic import decode, digest, encode
from test_operational_phase2 import apply, approval, dsn, line_or_eof, rows, serialized
from test_operational_phase2 import authorized, provider, tls  # noqa: F401
from test_operational_sqlite import DIGEST, launch

ACCOUNT = "campaign@sender.example"
RECIPIENT = "contact@recipient.example"
SECRET = b'fake offline "credential" \\ only'
FOLDERS = dict(sent="Archive/Sent Items", inbox="INBOX", spam="Junk", all_mail="Archive", trash="Deleted")
TRACE = (b"Received: from fixture.sender.example by mx.leadforge.test\r\n"
         b"\twith ESMTPS id 42\r\n"
         b"DKIM-Signature: v=1; d=sender.example; s=fixture; b=opaque\r\n"
         b"Return-Path: <campaign@sender.example>\r\n")


@pytest.fixture
def loopback(tls, tmp_path):  # noqa: F811
    ca, context = tls
    secret = tmp_path / "secret"
    with os.fdopen(os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(SECRET + b"\n")

    with ThreadPoolExecutor(max_workers=2) as pool:
        def start(protocol, converse, *, address="127.0.0.1", mode="implicit", **changes):
            family = socket.AF_INET6 if address == "::1" else socket.AF_INET
            listener = socket.socket(family, socket.SOCK_STREAM)
            try:
                listener.bind((address, 0))
                listener.settimeout(3)
                listener.listen()
                fields = dict(protocol=protocol, account=ACCOUNT, hostname=f"{protocol}.leadforge.test",
                              address=address, port=listener.getsockname()[1], tls=mode, ca_file=ca,
                              secret_file=secret, deadlines=Deadlines(1, 1, 4), uid_page_size=3,
                              folders=tuple(FOLDERS.items()) if protocol == "imap" else ())
                provider = Provider(**(fields | changes))
            except BaseException:
                listener.close()
                raise

            def serve():
                with listener:
                    connection, _ = listener.accept()
                    with connection:
                        connection.settimeout(2)
                        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        try:
                            if mode == "starttls":
                                return converse(connection, context)
                            with context.wrap_socket(connection, server_side=True) as wire:
                                return converse(wire)
                        except (ssl.SSLError, BrokenPipeError, ConnectionResetError):
                            return None

            return provider, pool.submit(serve)

        yield start


def profile_file(profile, path):
    fields = asdict(profile)
    fields.pop("protocol")
    folders = dict(fields.pop("folders"))
    if folders:
        fields["folders"] = folders
    for key in ("secret_file", "ca_file"):
        fields[key] = str(fields[key])
    path.write_bytes(encode(fields))
    return path


def message(body="Offline evidence\n.dot-stuffed body", *, sequence=1):
    mail = EmailMessage(policy=SMTP)
    mid = f"provider-{sequence}@sender.example"
    subject = "Approved Phase 3 subject"
    mail["From"], mail["To"], mail["Subject"], mail["Message-ID"] = ACCOUNT, RECIPIENT, subject, f"<{mid}>"
    mail.set_content(body)
    raw = mail.as_bytes()
    return Message(mid, "business", RECIPIENT, ACCOUNT, DIGEST, digest(raw), subject,
                   digest(raw.split(b"\r\n\r\n", 1)[1])), raw


def smtp_session(wire, *, greeting=True, hook=lambda stage, wire: None, final=b"250 2.0.0 queued\r\n",
                 auth_ok=True, oauth_login=None):
    if greeting:
        wire.sendall(b"220-mx.leadforge.test ESMTP\r\n220 Service ready\r\n")
    with wire.makefile("rb") as reader:
        transcript = []
        mechanism = b"AUTH XOAUTH2 " if oauth_login else b"AUTH PLAIN "
        for stage, response in (
            (b"EHLO", b"250-mx.leadforge.test\r\n250-SIZE 10485760\r\n250 AUTH PLAIN LOGIN XOAUTH2\r\n"),
            (mechanism, b"235 2.7.0 authenticated\r\n" if auth_ok else b"535 " + SECRET + b"\r\n"),
            (b"MAIL FROM:", b"250\r\n"),
            (b"RCPT TO:", b"251 2.1.5 will forward\r\n"),
            (b"DATA", b"354 End data with <CR><LF>.<CR><LF>\r\n"),
        ):
            line = line_or_eof(reader)
            if not line:
                return transcript, b""
            assert line.startswith(stage)
            transcript.append(stage)
            if stage == mechanism:
                expected = (b"user=" + oauth_login.encode() + b"\x01auth=Bearer " + SECRET + b"\x01\x01"
                            if oauth_login else b"\0" + ACCOUNT.encode() + b"\0" + SECRET)
                assert b64decode(line.split()[2]) == expected
            elif stage == b"MAIL FROM:":
                assert line == b"MAIL FROM:<" + ACCOUNT.encode() + b">\r\n"
            hook(stage, wire)
            wire.sendall(response)
            if stage == mechanism and not auth_ok:
                return transcript, b""
        lines = []
        for line in iter(lambda: line_or_eof(reader), b""):
            if line == b".\r\n":
                hook(b"payload", wire)
                if final:
                    wire.sendall(final)
                break
            lines.append(line[1:] if line.startswith(b"..") else line)
    return transcript, b"".join(lines)


def starttls_session(connection, context, *, offer=True):
    connection.sendall(b"220 submit.leadforge.test ESMTP\r\n")
    with connection.makefile("rb", buffering=0) as plain:
        assert plain.readline().startswith(b"EHLO ")
        if not offer:
            connection.sendall(b"250-mx.leadforge.test\r\n250 AUTH PLAIN\r\n")
            assert plain.readline() == b""
            return
        connection.sendall(b"250-mx.leadforge.test\r\n250 STARTTLS\r\n")
        assert plain.readline() == b"STARTTLS\r\n"
        connection.sendall(b"220 2.0.0 Ready to start TLS\r\n")
    with context.wrap_socket(connection, server_side=True) as wire:
        return smtp_session(wire, greeting=False)


def imap_session(wire, *, messages=None, validity=77, failure=None, pause=0, oauth_login=None, date_filter=None):
    wire.sendall(b"* OK [CAPABILITY IMAP4rev1 UIDPLUS] Ready\r\n")
    messages = messages or {}
    transcript = []
    seen = {}
    selected = None
    with wire.makefile("rb") as reader:
        for line in iter(lambda: line_or_eof(reader), b""):
            tag, command = line.rstrip(b"\r\n").split(b" ", 1)
            transcript.append(b"LOGIN" if command.startswith(b"LOGIN ") else command)
            if pause:
                time.sleep(pause)
            status = b"OK done"
            untagged = b""
            if command == b"AUTHENTICATE XOAUTH2":
                assert oauth_login
                wire.sendall(b"+ \r\n")
                assert b64decode(reader.readline().strip()) == (
                    b"user=" + oauth_login.encode() + b"\x01auth=Bearer " + SECRET + b"\x01\x01")
            elif command.startswith(b"LOGIN "):
                quoted = b'"fake offline \\"credential\\" \\\\ only"'
                assert command == b'LOGIN "' + ACCOUNT.encode() + b'" ' + quoted
                if failure == "auth":
                    status = b"NO " + SECRET
            elif command.startswith(b"EXAMINE "):
                selected = command.split(b'"')[1].decode()
                assert selected in FOLDERS.values()
                seen[selected] = seen.get(selected, 0) + 1
                if selected == FOLDERS["spam"] and failure == "unavailable":
                    status = b"NO [NONEXISTENT] no such folder"
                else:
                    stored = messages.get(selected, {})
                    uidnext = max(stored, default=0) + 1
                    epoch, count = validity, len(stored)
                    if selected == FOLDERS["sent"]:
                        if seen[selected] == 3:
                            uidnext += int(failure == "growth")
                            epoch += int(failure == "rollover")
                            count -= int(failure == "expunge")
                        uidnext += int(failure == "page-budget") * 10000
                    untagged = (f"* {count} EXISTS\r\n* 0 RECENT\r\n* OK [UIDVALIDITY {epoch}] cached\r\n"
                                f"* OK [UIDNEXT {uidnext}] next\r\n").encode()
                    status = b"OK [READ-ONLY] mailbox selected"
            elif match := re.fullmatch(rb"UID SEARCH UID ([0-9]+):([0-9]+)(.*)", command):
                lo, hi = map(int, match.groups()[:2])
                assert match[3] == (date_filter or b"")
                uids = [str(uid).encode() for uid in messages.get(selected, {}) if lo <= uid <= hi]
                if failure == "search-omission":
                    uids = []
                untagged = b"* SEARCH" + (b" " + b" ".join(uids) if uids else b"") + b"\r\n"
            elif match := re.fullmatch(rb"UID FETCH ([0-9]+) \(UID INTERNALDATE BODY\.PEEK\[\]\)", command):
                uid = int(match[1])
                stamp, raw = messages[selected][uid]
                date = datetime.fromtimestamp(stamp, UTC).strftime("%d-%b-%Y %H:%M:%S +0000")
                # A server may return attributes in a different order, even after the literal.
                untagged = (f'* 1 FETCH (FLAGS (\\Seen) BODY[] {{{len(raw)}}}\r\n'.encode() + raw
                            + f' INTERNALDATE "{date}" UID {uid})\r\n'.encode())
                if failure == "literal-abort":
                    wire.sendall(untagged[:len(untagged) // 2])
                    return transcript
            else:
                assert command == b"LOGOUT"
                untagged = b"* BYE Closing\r\n"
            try:
                wire.sendall(untagged + tag + b" " + status + b"\r\n")
            except (BrokenPipeError, ConnectionResetError):
                break
            if command == b"LOGOUT":
                break
    return transcript


def capture(store, loopback, **kwargs):
    profile, server = loopback("imap", lambda wire: imap_session(wire, **kwargs))
    raw = reconcile.inspect(store, provider=profile)
    return raw, server.result(timeout=4)


@pytest.fixture
def ready(tmp_path, loopback):
    store = OperationalStore.create_sandbox(tmp_path / "store.db", daily_cap=3, pacing_seconds=2)
    store.register_campaign(Campaign("pilot", ACCOUNT, DIGEST, 3, 3, 0, 1440, 127, 2, 3600),
                            steps=[(1, DIGEST, 0)], members=[("business", RECIPIENT)])
    raw, commands = capture(store, loopback)
    assert commands[0] == b"LOGIN" and commands[-1] == b"LOGOUT"
    assert len([cmd for cmd in commands if cmd.startswith(b"EXAMINE ")]) == 15
    reviewed = reconcile.review(store, raw)
    assert apply(store, reviewed, approval(store, reviewed)) == "clean"
    store.set_stop(False, decision="Offline sandbox only")
    store.authorize(launch())
    return store


@pytest.mark.parametrize(("mode", "address"), [("implicit", "127.0.0.1"), ("starttls", "::1")])
def test_tcp_submission_and_verified_tls(ready, loopback, mode, address):
    converse = smtp_session if mode == "implicit" else starttls_session
    profile, server = loopback("smtp", converse, mode=mode, address=address)
    approved, raw = message()
    result = dispatch.dispatch(ready, "launch", approved, raw, provider=profile)
    assert result.state == "accepted"
    assert server.result(timeout=4)[1] == raw
    assert rows(ready.path, "SELECT message_id FROM acceptances") == [(approved.id,)]
    assert rows(ready.path, "SELECT payload_sha256 FROM messages") == [(digest(raw),)]


@pytest.mark.parametrize(("protocol", "failure"), [
    ("smtp", "bad-host"), ("smtp", "untrusted-ca"), ("smtp", "no-starttls"), ("smtp", "auth"),
    ("imap", "bad-host"), ("imap", "untrusted-ca"), ("imap", "auth"),
])
def test_tls_failures_and_auth_error_omit_provider_text(ready, loopback, protocol, failure):
    mode, changes = "implicit", {}
    if failure == "no-starttls":
        mode, converse = "starttls", lambda conn, ctx: starttls_session(conn, ctx, offer=False)
    elif protocol == "imap":
        def converse(wire):
            return imap_session(wire, failure=failure)
    else:
        def converse(wire):
            return smtp_session(wire, auth_ok=failure != "auth")
    if failure == "bad-host":
        changes["hostname"] = "wrong.leadforge.test"
    if failure == "untrusted-ca":
        changes["ca_file"] = None
    profile, server = loopback(protocol, converse, mode=mode, **changes)
    if protocol == "smtp":
        result = dispatch.dispatch(ready, "launch", *message(), provider=profile)
        assert result.state == "rejected"
        assert SECRET not in result.evidence.encode()
        assert rows(ready.path, "SELECT consumed_at FROM reservations") == [(None,)]
        assert SECRET.decode() not in str(rows(ready.path, "SELECT details FROM operational_events"))
    else:
        inspected = reconcile.inspect(ready, provider=profile)
        assert not any(decode(inspected)["coverage"].values()) and SECRET not in inspected
    observed = server.result(timeout=4)
    if failure in {"bad-host", "untrusted-ca"}:
        assert observed is None
    if failure == "auth" and protocol == "imap":
        assert observed == [b"LOGIN"]
    if failure == "auth" and protocol == "smtp":
        assert observed[0] == [b"EHLO", b"AUTH PLAIN "]


@pytest.mark.parametrize("stage", [b"RCPT TO:", b"DATA"])
def test_tcp_stop_before_payload(ready, loopback, stage):
    def stop(command, _wire):
        if command == stage:
            OperationalStore(ready.path).set_stop(True, decision="Commit STOP on TCP fixture")

    profile, server = loopback("smtp", lambda wire: smtp_session(wire, hook=stop))
    assert dispatch.dispatch(ready, "launch", *message(), provider=profile).state == "rejected"
    commands, payload = server.result(timeout=4)
    assert b"RCPT TO:" in commands and (b"DATA" in commands) == (stage == b"DATA")
    assert not payload
    assert rows(ready.path, "SELECT kind FROM operational_events WHERE kind='PAYLOAD_HANDOFF'") == []
    assert rows(ready.path, "SELECT launch_epoch FROM control")[0][0] > 0


def test_tcp_payload_backpressure_releases_fence(ready, loopback, monkeypatch):
    enter = dispatch._SMTP.__enter__
    released, at_payload = Event(), Event()

    def restrict(wire):
        enter(wire)
        wire.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        return wire

    def stall(wire):
        wire.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        with wire.makefile("rb") as reader:
            wire.sendall(b"220 mx.leadforge.test\r\n")
            for reply in (b"250-mx.leadforge.test\r\n250 AUTH PLAIN\r\n", b"235 ok\r\n",
                          b"250 ok\r\n", b"250 ok\r\n", b"354 continue\r\n"):
                assert line_or_eof(reader)
                wire.sendall(reply)
            at_payload.set()
            assert released.wait(3)

    monkeypatch.setattr(dispatch._SMTP, "__enter__", restrict)
    profile, server = loopback("smtp", stall)
    try:
        start = time.monotonic()
        result = dispatch.dispatch(ready, "launch", *message(body="A" * 72 + ("\n" + "A" * 72) * 3000),
                                   provider=profile)
        assert result.state == "ambiguous"
        assert at_payload.is_set() and time.monotonic() - start < 1.5
        ready.set_stop(True, decision="Bounded writer lock released")
        assert rows(ready.path, "SELECT state FROM attempts") == [("ambiguous",)]
    finally:
        released.set()
    server.result(timeout=4)


@pytest.mark.parametrize(("stage", "expected"), [(b"AUTH PLAIN ", "reserved"), (b"DATA", "armed"), (b"payload", "armed")])
def test_tcp_dispatch_crash_and_restart(ready, loopback, tmp_path, stage, expected):
    reached, released = Event(), Event()

    def pause(command, _wire):
        if command == stage:
            reached.set()
            assert released.wait(4)

    profile, server = loopback("smtp", lambda wire: smtp_session(wire, hook=pause, final=None))
    approved, raw = message()
    identity, payload = tmp_path / "identity.json", tmp_path / "payload.eml"
    identity.write_bytes(encode(asdict(approved)))
    payload.write_bytes(raw)
    config = profile_file(profile, tmp_path / "smtp.json")
    args = [sys.executable, "-m", "leadforge.operational.phase2", "--db", str(ready.path), "dispatch",
            "--launch", "launch", "--message", str(identity), "--payload", str(payload), "--provider-config", str(config)]
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            assert reached.wait(4)
            child.kill()
            assert child.wait(2) == -9
        finally:
            released.set()
    response = server.result(timeout=4)
    if response is not None:
        assert response[1] == (raw if stage == b"payload" else b"")
    assert rows(ready.path, "SELECT state FROM attempts") == [(expected,)]
    assert rows(ready.path, "SELECT message_id FROM acceptances") == []
    with pytest.raises(Denied, match="Conflicting attempt or unresolved transmission"):
        dispatch.dispatch(OperationalStore(ready.path), "launch", approved, raw, provider=profile)
    if stage == b"payload":
        stamped = int(time.time())
        inspected, _ = capture(ready, loopback, messages={FOLDERS["sent"]: {1: (stamped, TRACE + raw)}})
        reviewed = reconcile.review(ready, inspected)
        assert apply(ready, reviewed, approval(ready, reviewed)) == "clean"
        assert rows(ready.path, "SELECT state FROM attempts") == [("accepted",)]


@pytest.mark.parametrize("representation", ["exact", "prefixed-trace", "uniform-lf", "prefixed-trace+uniform-lf"])
def test_tcp_sent_evidence_applies_exact_review_and_pins_both_representations(ready, loopback, representation):
    profile, server = loopback("smtp", lambda wire: smtp_session(wire, final=None))
    approved, raw = message()
    assert dispatch.dispatch(ready, "launch", approved, raw, provider=profile).state == "ambiguous"
    assert server.result(timeout=4)[1] == raw
    stamp = int(time.time())
    sent = TRACE + raw if "prefixed-trace" in representation else raw
    if "uniform-lf" in representation:
        sent = sent.replace(b"\r\n", b"\n")
    inspected, commands = capture(ready, loopback, messages={
        FOLDERS["sent"]: {2: (stamp, sent)}, FOLDERS["all_mail"]: {5: (stamp, raw)},
    })
    assert b"UID SEARCH UID 4:5" in commands
    reviewed = reconcile.review(ready, inspected)
    value = decode(reviewed)
    assert all(value["coverage"].values())
    captured_sent = value["inspection"]["mailbox"]["folders"]["sent"]["messages"][0]
    assert b64decode(captured_sent["raw_b64"]) == sent
    grant = approval(ready, reviewed)
    tampered = encode(value | {"effects": dict(value["effects"], resolutions=[])})
    with pytest.raises(Denied, match="No matching reconciliation approval"):
        reconcile.apply(ready, tampered, approved_sha256=digest(tampered),
                        expected_revision=value["inspection"]["base_revision"], approval=grant)
    assert apply(ready, reviewed, grant) == "clean"
    assert apply(ready, reviewed, grant) == "clean"
    proof = decode(rows(ready.path, "SELECT evidence FROM acceptances")[0][0].encode())
    assert proof["raw_sha256"] == digest(sent) and proof["submitted_sha256"] == digest(raw)
    assert {item["representation"] for item in proof["matching_copies"]} == {representation, "exact"}


@pytest.mark.parametrize("conflict", [
    "sender", "recipient", "subject", "body", "message-id", "missing-sent", "duplicate-sent", "mixed-line-ending",
    "unknown-header", "return-path", "other-folder",
])
def test_tcp_sent_conflicts_do_not_resolve_ambiguity(ready, loopback, conflict):
    profile, server = loopback("smtp", lambda wire: smtp_session(wire, final=None))
    approved, raw = message()
    assert dispatch.dispatch(ready, "launch", approved, raw, provider=profile).state == "ambiguous"
    assert server.result(timeout=4)[1] == raw
    stamp = int(time.time())
    changes = {
        "sender": raw.replace(ACCOUNT.encode(), b"wrong@sender.example"),
        "recipient": raw.replace(RECIPIENT.encode(), b"wrong@recipient.example"),
        "subject": raw.replace(b"Approved Phase 3 subject", b"Incorrect subject"),
        "body": raw.replace(b"Offline evidence", b"Changed evidence"),
        "message-id": raw.replace(approved.id.encode(), b"wrong@sender.example"),
        "mixed-line-ending": raw.replace(b"\r\n", b"\n", 1),
        "unknown-header": b"Reply-To: someone@sender.example\r\n" + raw,
        "return-path": b"Return-Path: <wrong@sender.example>\r\n" + raw,
    }
    boxes = {FOLDERS["sent"]: {1: (stamp, changes.get(conflict, raw))}}
    if conflict == "missing-sent":
        boxes[FOLDERS["all_mail"]] = boxes.pop(FOLDERS["sent"])
    if conflict == "duplicate-sent":
        boxes[FOLDERS["sent"]][2] = stamp, raw
    if conflict == "other-folder":
        boxes[FOLDERS["all_mail"]] = {1: (stamp, changes["subject"])}
    inspected, _ = capture(ready, loopback, messages=boxes)
    reviewed = reconcile.review(ready, inspected)
    assert apply(ready, reviewed, approval(ready, reviewed)) == "blocked"
    assert rows(ready.path, "SELECT * FROM acceptances") == []
    assert rows(ready.path, "SELECT state FROM attempts") == [("ambiguous",)]
    assert rows(ready.path, "SELECT COUNT(*) FROM quarantine WHERE resolution IS NULL")[0][0] >= 1


@pytest.mark.parametrize("failure", ["growth", "rollover", "expunge", "search-omission", "unavailable", "literal-abort",
                                    "page-budget", "slow-progress"])
def test_tcp_mailbox_incomplete_scan_cannot_apply_effects(ready, loopback, failure, monkeypatch):
    smtp_profile, smtp_server = loopback("smtp", lambda wire: smtp_session(wire, final=None))
    approved, raw = message()
    assert dispatch.dispatch(ready, "launch", approved, raw, provider=smtp_profile).state == "ambiguous"
    assert smtp_server.result(timeout=4)[1] == raw
    messages = {FOLDERS["sent"]: {8: (int(time.time()), raw)}}
    if failure == "page-budget":
        monkeypatch.setattr(reconcile.imap, "MAX_PAGES", 2)
    profile, server = loopback(
        "imap", lambda wire: imap_session(wire, messages=messages, failure=failure,
                                         pause=0.04 if failure == "slow-progress" else 0),
        deadlines=Deadlines(0.5, 0.4, 0.21 if failure == "slow-progress" else 4))
    start = time.monotonic()
    inspected = reconcile.inspect(ready, provider=profile)
    if failure == "slow-progress":
        assert time.monotonic() - start < 0.7
    commands = server.result(timeout=4)
    inspected = decode(inspected)
    role = "spam" if failure == "unavailable" else "sent"
    evidence = inspected["mailbox"]["folders"][role]
    assert not evidence["complete"] and evidence["unavailable"]
    if failure == "page-budget":
        assert evidence["uid_scanned_through"] == 6
    if failure in {"growth", "rollover", "expunge"}:
        assert commands.count(b'EXAMINE "Archive/Sent Items"') == 3 and evidence["uid_scanned_through"] == 8
    reviewed = reconcile.review(ready, encode(inspected))
    assert apply(ready, reviewed, approval(ready, reviewed)) == "blocked"
    assert rows(ready.path, "SELECT state FROM attempts") == [("ambiguous",)]
    assert rows(ready.path, "SELECT * FROM acceptances") == []
    with pytest.raises(Denied, match="Reconciliation missing, blocked or stale"):
        ready.authorize(launch(key="blocked"))


def test_tcp_mailbox_epoch_change_across_captures_stays_blocked(ready, loopback):
    for _ in range(2):
        inspected, _ = capture(ready, loopback, validity=78)
        value = decode(inspected)
        assert not any(value["coverage"].values())
        assert all("UID epoch changed" in f["unavailable"] for f in value["mailbox"]["folders"].values())
        reviewed = reconcile.review(ready, inspected)
        assert apply(ready, reviewed, approval(ready, reviewed)) == "blocked"


def test_tcp_profile_restrictions_and_cli_inspect(ready, loopback, tmp_path, capsys):
    profile, server = loopback("imap", imap_session, address="::1")
    with pytest.raises(Denied, match="Live provider connectivity is disabled"):
        replace(profile, address="192.0.2.1")
    with pytest.raises(Denied, match="Live provider connectivity is disabled"):
        replace(profile, address="2001:db8::1")
    with pytest.raises(Denied, match="numeric loopback"):
        replace(profile, address="localhost")
    with pytest.raises(Denied, match="Distinct names"):
        replace(profile, folders=tuple((FOLDERS | {"sent": "inbox"}).items()))
    with pytest.raises(Denied, match="Invalid provider deadlines"):
        Deadlines(total=float("inf"))
    supplied = profile_file(profile, tmp_path / "imap.json")
    previous = ready.status()
    out = tmp_path / "inspection.json"
    assert main(["--db", str(ready.path), "dry-run", "--provider-config", str(supplied), "--output", str(out)]) == 0
    assert server.result(timeout=4)[-1] == b"LOGOUT"
    assert ready.status() == previous
    assert SECRET not in out.read_bytes() and SECRET.decode() not in capsys.readouterr().out
    config = decode(supplied.read_bytes())
    supplied.write_bytes(encode(config | {"password": SECRET.decode()}))
    with pytest.raises(Denied, match="Invalid or restricted provider configuration") as error:
        Provider.load(supplied, protocol="imap")
    assert SECRET.decode() not in str(error.value)


def test_tcp_private_credentials_and_sandbox_account_binding(ready, loopback):
    profile, server = loopback("smtp", smtp_session)
    profile.secret_file.chmod(0o644)
    with pytest.raises(Denied, match="differs from approved sender"):
        dispatch.dispatch(ready, "launch", *message(), provider=replace(profile, account="wrong@sender.example"))
    assert rows(ready.path, "SELECT * FROM attempts") == []
    result = dispatch.dispatch(ready, "launch", *message(), provider=profile)
    assert result.state == "rejected" and "credential unavailable" in result.evidence
    assert server.result(timeout=4) == ([b"EHLO"], b"")


def test_tcp_submission_requires_tcp_review(authorized, tls, tmp_path):  # noqa: F811
    store, _ = authorized
    approved, raw = serialized()
    profile = Provider("smtp", approved.sender, "smtp.leadforge.test", "127.0.0.1", 2465, "implicit",
                       tmp_path / "unused", ca_file=tls[0])
    with pytest.raises(Denied, match="Reconciliation transport differs"):
        dispatch.dispatch(store, "launch", approved, raw, provider=profile)
    assert rows(store.path, "SELECT * FROM reservations") == []


@pytest.mark.parametrize("recipient", [RECIPIENT, "%20" + RECIPIENT, None])
def test_tcp_named_dsn_requires_exact_recipient_after_transformed_sent(ready, loopback, recipient):
    profile, server = loopback("smtp", lambda wire: smtp_session(wire, final=None))
    approved, raw = message()
    assert dispatch.dispatch(ready, "launch", approved, raw, provider=profile).state == "ambiguous"
    assert server.result(timeout=4)[1] == raw
    stamp = int(time.time())
    inspected, _ = capture(ready, loopback, messages={
        FOLDERS["sent"]: {1: (stamp, TRACE + raw)},
        FOLDERS["inbox"]: {2: (stamp, dsn(approved.id, recipient=recipient, event="bounce@mailer.example"))},
    })
    reviewed = reconcile.review(ready, inspected)
    result = apply(ready, reviewed, approval(ready, reviewed))
    assert rows(ready.path, "SELECT message_id FROM acceptances") == [(approved.id,)]
    if recipient == RECIPIENT:
        assert result == "clean"
        assert rows(ready.path, "SELECT value, classification FROM permanent_suppressions") == [
            (RECIPIENT, "HARD_BOUNCE_5XX")]
    else:
        assert result == "blocked"
        assert rows(ready.path, "SELECT value FROM permanent_suppressions") == []


def test_tcp_tls_handshake_has_connect_deadline(ready, loopback):
    # The fixture accepts raw TCP and leaves its TLS handshake pending until released.
    release = Event()
    profile, server = loopback("smtp", lambda *_: release.wait(3), mode="starttls",
                               deadlines=Deadlines(0.13, 1, 2))
    profile = replace(profile, tls="implicit")
    try:
        start = time.monotonic()
        result = dispatch.dispatch(ready, "launch", *message(), provider=profile)
        assert result.state == "rejected" and "timed out" in result.evidence
        assert time.monotonic() - start < 0.7
        assert rows(ready.path, "SELECT consumed_at FROM reservations") == [(None,)]
    finally:
        release.set()
    server.result(timeout=4)


def test_oauth_alias_binding_and_gmail_trace(ready, loopback):
    login = "primary@sender.example"
    profile, server = loopback("imap", lambda wire: imap_session(wire, oauth_login=login),
                               login=login, auth="xoauth2")
    raw = reconcile.inspect(ready, provider=profile)
    assert server.result(timeout=4)[0] == b"AUTHENTICATE XOAUTH2"
    assert not any(decode(raw)["coverage"].values())  # A different login is a different mailbox history.

    # Bind a fresh mailbox record for the alias and its distinct authenticated account.
    alias_store = OperationalStore.create_sandbox(ready.path.with_name("alias.db"), daily_cap=3, pacing_seconds=2)
    alias_store.register_campaign(Campaign("pilot", ACCOUNT, DIGEST, 3, 3, 0, 1440, 127, 2, 3600),
                                  steps=[(1, DIGEST, 0)], members=[("business", RECIPIENT)])
    profile, server = loopback("imap", lambda wire: imap_session(wire, oauth_login=login),
                               login=login, auth="xoauth2")
    raw = reconcile.inspect(alias_store, provider=profile)
    server.result(timeout=4)
    reviewed = reconcile.review(alias_store, raw)
    assert apply(alias_store, reviewed, approval(alias_store, reviewed)) == "clean"
    alias_store.set_stop(False, decision="synthetic alias")
    alias_store.authorize(launch())
    smtp, server = loopback("smtp", lambda wire: smtp_session(wire, oauth_login=login, final=b""),
                            login=login, auth="xoauth2")
    approved, raw = message()
    with pytest.raises(Denied, match="Reconciliation login differs"):
        dispatch.dispatch(alias_store, "launch", approved, raw, provider=replace(smtp, login=None))
    assert dispatch.dispatch(alias_store, "launch", approved, raw, provider=smtp).state == "ambiguous"
    assert server.result(timeout=4)[1] == raw
    trace = b"X-Google-Smtp-Source: provider evidence\r\nX-Gm-Message-State: provider state\r\n"
    profile, server = loopback("imap", lambda wire: imap_session(wire, oauth_login=login, messages={
        FOLDERS["sent"]: {1: (int(time.time()), trace + raw)}
    }), login=login, auth="xoauth2")
    captured = reconcile.inspect(alias_store, provider=profile)
    server.result(timeout=4)
    review = reconcile.review(alias_store, captured)
    assert apply(alias_store, review, approval(alias_store, review)) == "clean"
    assert rows(alias_store.path, "SELECT state FROM attempts") == [("accepted",)]


def test_historical_read_only_capture_is_ineligible_for_dispatch(ready, loopback, tmp_path):
    ready.set_stop(True, decision="historical fixture")
    before = ready.status()
    profile, server = loopback("imap", lambda wire: imap_session(
        wire, messages={FOLDERS["sent"]: {9: (1793400000, message()[1])}},
        date_filter=b" SINCE 26-Oct-2026 BEFORE 1-Nov-2026"))
    output = tmp_path / "history.json"
    assert main(["--db", str(ready.path), "inspect-history", "--provider-config",
                 str(profile_file(profile, tmp_path / "profile.json")), "--authorization", "fixture authorization",
                 "--since", "2026-10-26", "--before", "2026-11-01", "--output", str(output)]) == 0
    commands = server.result(timeout=4)
    assert b"UID SEARCH UID 1:9 SINCE 26-Oct-2026 BEFORE 1-Nov-2026" in commands
    assert b"UID FETCH 9 (UID INTERNALDATE BODY.PEEK[])" in commands
    assert all(cmd.split()[0] in {b"LOGIN", b"EXAMINE", b"UID", b"LOGOUT"} for cmd in commands)
    with pytest.raises(Denied, match="Invalid inspection artifact"):
        reconcile.review(ready, output.read_bytes())
    assert ready.status() == before


def test_gmail_profiles_pin_tls_and_keep_dispatch_on_hold(ready, loopback):
    profile, server = loopback("smtp", smtp_session)
    gmail = replace(profile, address="8.8.8.8", hostname="smtp.gmail.com", port=465, auth="xoauth2", ca_file=None)
    with pytest.raises(Denied, match="Live provider connectivity is disabled"):
        dispatch.dispatch(ready, "launch", *message(), provider=gmail)
    with pytest.raises(Denied, match="Live provider connectivity is disabled"):
        replace(gmail, tls="starttls")
    assert rows(ready.path, "SELECT COUNT(*) FROM attempts") == [(0,)]
    dispatch.dispatch(ready, "launch", *message(), provider=profile)
    server.result(timeout=4)


def test_gmail_app_password_is_restricted_to_historical_imap(ready, loopback):
    profile, _ = loopback("imap", imap_session)
    gmail = replace(profile, address="8.8.8.8", hostname="imap.gmail.com", port=993,
                    auth="app_password", ca_file=None)
    with pytest.raises(Denied, match="Live provider connectivity is disabled"):
        reconcile.inspect(ready, provider=gmail)
    with pytest.raises(Denied, match="Live provider connectivity is disabled"):
        replace(gmail, auth="password")
    smtp, _ = loopback("smtp", smtp_session)
    with pytest.raises(Denied, match="Unsupported provider authentication"):
        replace(smtp, auth="app_password")
