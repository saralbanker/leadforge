"""Owner submission on an isolated clock with real SQLite, SMTP and local TLS."""
from base64 import b64decode
from datetime import datetime
import sqlite3
from types import SimpleNamespace

import pytest

from leadforge.operational import dispatch, owner, scheduler, store as persistence
from leadforge.operational.database import copy_snapshot
from leadforge.operational.phase2 import main
from leadforge.operational.store import Denied, OperationalStore
from leadforge.operational.synthetic import decode, digest, encode
from leadforge.pipeline.monitor import process_raw_message
from leadforge.pipeline.workspace import WorkspaceStore
from test_operational_phase2 import rows, tls  # noqa: F401
from test_operational_sqlite import historical  # noqa: F401
from test_operational_provider import ACCOUNT, SECRET, loopback, smtp_session  # noqa: F401

BASIS = "Fixture provider permits the reviewed business contacts"


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    clock = [int(datetime(2026, 12, 21, 9, 59, tzinfo=persistence.IST).timestamp())]
    monkeypatch.setattr(persistence, "_now", lambda: clock[0])
    monkeypatch.setattr(owner, "time", SimpleNamespace(sleep=lambda n: clock.__setitem__(0, clock[0] + n)))
    workspace = tmp_path / "workspace.db"
    WorkspaceStore(workspace).initialize()
    with sqlite3.connect(workspace) as db:
        for i in range(24):
            key = f"{i:02d}"
            email = f"user@firm{key}.example"
            db.execute("""INSERT INTO prospects(id,business_id,name,normalized_name,contact_email,review_status,
                          created_at_utc,updated_at_utc) VALUES (?,?,'Firm','firm',?,'APPROVED_FOR_DRAFT','','')""",
                       (key, key, email))
            db.execute("INSERT INTO opportunities(id,business_id) VALUES (?,?)", (key, key))
            db.execute("""INSERT INTO email_drafts(id,opportunity_id,recipient_email,subject,body,status,
                          validation_valid,created_at_utc,updated_at_utc)
                          VALUES (?,?,?,'An offer','Reviewed café copy','APPROVED',1,'','')""", (key, key, email))
        db.execute("UPDATE prospects SET response_status='OPT_OUT' WHERE id='02'")
        db.execute("UPDATE email_drafts SET status='REJECTED' WHERE id='03'")
    history = scheduler.create_sandbox(tmp_path / "history.db", daily_cap=5)
    history.suppress("domain", "firm00.example", "UNSUBSCRIBE", evidence="opt out")
    history.exclude_prior_contact("user@firm01.example", evidence="prior send")
    before = history.status()
    store = OperationalStore(tmp_path / "owner.db")
    args = ["--db", str(store.path)]
    assert main(args + ["init-owner", "--sender", ACCOUNT, "--draft-db", str(workspace),
                        "--smtp-host", "smtp.provider.example",
                        "--exclusions-from", str(history.path)]) == 0
    assert history.status() == before and history.status()["stopped"]
    assert store.status()["stopped"]
    assert main(args + ["resume", "--decision", "fixture"]) == 0
    output = tmp_path / "review.json"
    config = tmp_path / "smtp.json"
    secret = tmp_path / "credential"
    secret.write_bytes(SECRET)
    secret.chmod(0o600)
    config.write_bytes(encode(dict(account=ACCOUNT, hostname="smtp.provider.example", address="8.8.8.8",
                                   port=465, tls="implicit", auth="password", secret_file=str(secret))))
    return SimpleNamespace(args=args, store=store, output=output, config=config, clock=clock, workspace=workspace)


def prepare(c, count=10):
    assert main(c.args + ["prepare-owner", "--count", str(count), "--output", str(c.output),
                          "--provider-basis", BASIS]) == 0
    c.raw = c.output.read_bytes()
    c.grant = c.args + ["authorize-batch", "--batch", str(c.output), "--digest", digest(c.raw),
                        "--revision", str(c.store.status()["revision"]), "--decision", "Approve exact bytes",
                        "--provider-basis", BASIS]
    c.run = c.args + ["run-batch", "--provider-config", str(c.config), "--digest", digest(c.raw), "--live"]


def approve(c):
    assert main(c.grant + ["--history-review", "Reviewed prior contacts and opt-outs"]) == 0


@pytest.fixture
def local_smtp(monkeypatch, loopback, tls):  # noqa: F811
    # Redirect only the connection endpoint and trust store. All dispatch and TLS code runs.
    servers = []
    original = dispatch._SMTP.__enter__

    def redirect(converse=smtp_session, *, hostname="smtp.provider.example"):
        def enter(wire):
            assert wire.hostname == hostname and wire.endpoint == ("8.8.8.8", 465)
            fake, future = loopback("smtp", converse)
            servers.append(future)
            wire.endpoint = (fake.address, fake.port)
            wire.hostname = fake.hostname
            wire.context.load_verify_locations(cafile=str(tls[0]))
            return original(wire)

        monkeypatch.setattr(dispatch._SMTP, "__enter__", enter)
        monkeypatch.delenv("LEADFORGE_STRICT_OFFLINE", raising=False)
        return servers

    return redirect


@pytest.mark.parametrize("count", [10, 20])
def test_owner_run_paced_exact_and_restart_safe(campaign, local_smtp, count):
    c = campaign
    prepare(c, count)
    approve(c)
    servers = local_smtp()
    start = c.clock[0]
    assert main(c.run) == 0
    messages = decode(c.raw)["messages"]
    assert [item["draft_ref"] for item in messages] == [f"{i:02d}" for i in range(4, 4 + count)]
    assert [f.result(timeout=3)[1] for f in servers] == [b64decode(m["payload_b64"]) for m in messages]
    assert c.clock[0] == start + 60 + (count - 1) * 120
    assert main(c.run) == 0 and len(servers) == count
    assert scheduler.status(c.store)["daily_used"] == count
    assert rows(c.store.path, "SELECT count(*) FROM reconciliations") == [(0,)]
    if count == 20:
        with pytest.raises(Denied, match="daily cap"):
            owner.prepare(c.store, count=1, output=c.output, provider_basis=BASIS)


def test_owner_explicit_authority_and_offline(campaign, monkeypatch):
    c = campaign
    with pytest.raises(Denied, match="Only 0 eligible"):
        owner.prepare(c.store, count=10, output=c.output, provider_basis="")
    prepare(c)
    with pytest.raises(SystemExit):
        main(c.grant)
    assert scheduler.status(c.store)["launch"] is None
    approve(c)
    with pytest.raises(SystemExit):
        main(c.run[:-1])
    monkeypatch.setenv("LEADFORGE_STRICT_OFFLINE", "1")
    with pytest.raises(SystemExit):
        main(c.run)
    assert scheduler.status(c.store)["daily_used"] == 0


@pytest.mark.parametrize("change", ["digest", "stop", "optout", "edit", "snapshot", "other-launch"])
def test_owner_rechecks_before_smtp(campaign, local_smtp, change):
    c = campaign
    prepare(c)
    approve(c)
    servers = local_smtp()
    if change == "digest":
        c.run[-2] = "0" * 64
    elif change == "snapshot":
        c.run[1] += ".copy"
        copy_snapshot(c.store.path, c.run[1])
    elif change == "other-launch":
        old_run = c.run
        c.output = c.output.with_suffix(".next")
        prepare(c)
        approve(c)
        c.run = old_run
    elif change == "stop":
        c.store.set_stop(True, decision="STOP")
        assert main(c.run) == 1
        c.store.set_stop(False, decision="resume")
        assert main(c.run) == 1 and not servers
        return
    else:
        with sqlite3.connect(c.workspace) as db:
            if change == "edit":
                db.execute("UPDATE email_drafts SET body='changed' WHERE id='04'")
            else:
                db.execute("UPDATE prospects SET exclusion_status='suppressed' WHERE id='04'")
    with pytest.raises(SystemExit):
        main(c.run)
    assert not servers and scheduler.status(c.store)["daily_used"] == 0


@pytest.mark.parametrize("failure", ["ambiguous", "stop", "reject"])
def test_owner_does_not_retry_failure(campaign, local_smtp, failure):
    c = campaign
    prepare(c)
    approve(c)

    def hook(stage, wire):
        if failure == "stop" and stage == b"DATA":
            c.store.set_stop(True, decision="STOP before handoff")

    servers = local_smtp(lambda wire: smtp_session(wire, hook=hook, final=b"" if failure == "ambiguous"
                                                    else b"550 refused\r\n"))
    assert main(c.run) == 1
    assert main(c.run) == 1 and len(servers) == 1
    assert bool(servers[0].result(timeout=3)[1]) == (failure != "stop")
    states = scheduler.status(c.store)["batch"]["states"]
    assert states["pending"] == 9 and states["ambiguous" if failure == "ambiguous" else "rejected"] == 1


@pytest.mark.parametrize(("part", "action", "enhanced", "diagnostic"), [
    ("global-delivery-status", "failed", "5.7.9", "550 5.7.9 DKIM required"),
    ("delivery-status", "failed", "5.7.1", "554 5.7.1 Mailbox delivery failure policy error"),
    ("delivery-status", "failed", "5.1.1", "550 5.1.1 User doesn't exist"),
    ("delivery-status", "delayed", "4.7.1", "451 4.7.1 Try again later"),
])
def test_inbox_matches_dsn_to_owner_acceptance(campaign, local_smtp, part, action, enhanced, diagnostic):
    c = campaign
    prepare(c, 1)
    approve(c)
    servers = local_smtp()
    assert main(c.run) == 0 and servers[0].result(timeout=3)[1]
    original = decode(c.raw)["messages"][0]["identity"]
    target = original["recipient"]
    raw = (
        'From: Mailer-Daemon <mailer-daemon@sender.example>\r\n'
        'Date: Mon, 21 Dec 2026 05:00:00 +0000\r\n'
        'Message-ID: <dsn@sender.example>\r\n'
        'MIME-Version: 1.0\r\n'
        'Content-Type: multipart/report; report-type=delivery-status; boundary="d"\r\n\r\n'
        '--d\r\nContent-Type: text/plain\r\n\r\nStatus notification\r\n'
        f'--d\r\nContent-Type: message/{part}\r\n\r\n'
        'Reporting-MTA: dns; sender.example\r\n\r\n'
        f'Final-Recipient: rfc822; {target}\r\nAction: {action}\r\nStatus: {enhanced}\r\n'
        f'Diagnostic-Code: smtp; {diagnostic}\r\n'
        '--d\r\nContent-Type: text/rfc822-headers\r\n\r\n'
        f'Message-ID: <{original["id"]}>\r\nTo: {target}\r\nFrom: {ACCOUNT}\r\n--d--\r\n'
    ).encode()
    ws = WorkspaceStore(c.workspace)
    wrong = raw.replace(original["id"].encode(), b"unknown@sender.example")
    wrong = wrong.replace(b"<dsn@sender.example>", b"<unmatched@sender.example>")
    assert process_raw_message(ws, wrong, uid="1", owner_store=c.store)["status"] == "unmatched"
    assert process_raw_message(ws, raw, uid="2", owner_store=c.store)["status"] == "processed_dsn"
    assert process_raw_message(ws, raw, uid="2", owner_store=c.store)["status"] == "duplicate"
    assert rows(c.store.path, "SELECT matched_message_id,dsn_status FROM mailbox_events") == [
        (original["id"], enhanced)]
    assert rows(c.store.path, "SELECT state FROM attempts") == [("accepted",)]
    assert rows(c.store.path, "SELECT raw_reason FROM permanent_suppressions WHERE value=?", (target,)) == (
        [("smtp; " + diagnostic,)] if enhanced.startswith("5.") else [])


def test_gmail_does_not_release_provider_holds(campaign, tmp_path):
    c = campaign
    target = tmp_path / "gmail.db"
    owner.create(target, draft_db=c.workspace, sender=ACCOUNT, login=None, daily_cap=20,
                 exclusions_from=tmp_path / "history.db", smtp_host="smtp.gmail.com")
    store = OperationalStore(target)
    with pytest.raises(Denied, match="documented permission"):
        owner.prepare(store, count=10, output=c.output, provider_basis=BASIS)
    with pytest.raises(Denied, match="Only 0 eligible"):
        owner.prepare(store, count=10, output=c.output, provider_basis="")


def test_workspace_optout_during_data(campaign, local_smtp):
    c = campaign
    prepare(c)
    approve(c)

    def hook(stage, wire):
        if stage == b"DATA":
            with sqlite3.connect(c.workspace) as db:
                db.execute("UPDATE prospects SET response_status='OPT_OUT' WHERE id='04'")

    servers = local_smtp(lambda wire: smtp_session(wire, hook=hook))
    assert main(c.run) == 1
    assert servers[0].result(timeout=3)[1] == b""
    assert scheduler.status(c.store)["batch"]["states"]["rejected"] == 1


def test_owner_endpoint_and_login_are_pinned(campaign, local_smtp):
    c = campaign
    prepare(c)
    approve(c)
    servers = local_smtp()
    profile = decode(c.config.read_bytes())
    for change in (dict(hostname="other.example"), dict(login="other@sender.example"),
                   dict(address="127.0.0.1"), dict(port=25)):
        c.config.write_bytes(encode(profile | change))
        with pytest.raises(SystemExit):
            main(c.run)
    assert not servers and scheduler.status(c.store)["daily_used"] == 0


def test_owner_status_and_profile_dns(campaign, monkeypatch, local_smtp):
    import socket
    from leadforge.control_room_api import _read_operational_snapshot

    c = campaign
    prepare(c, 1)
    approve(c)
    profile = decode(c.config.read_bytes())
    del profile["address"]
    c.config.write_bytes(encode(profile))
    servers = local_smtp()

    def resolve(host, *args, **kwargs):
        assert host == "smtp.provider.example"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    assert main(c.run) == 0 and servers[0].result(timeout=3)[1]
    state = _read_operational_snapshot(c.store.path)
    assert state["error"] is None and state["status"]["state"] == "complete"
    assert state["history"][0]["reconciliation"] is None
    assert all(not r["details"] for r in state["recent_events"])


def test_owner_import_preserves_held_candidate(campaign, historical, tmp_path):  # noqa: F811
    from leadforge.operational.migrate import migrate
    from test_operational_sqlite import dump

    candidate = tmp_path / "candidate.db"
    migrate(historical, "fixture", candidate)
    before = dump(candidate)
    target = tmp_path / "separate.db"
    owner.create(target, draft_db=campaign.workspace, sender=ACCOUNT, login=None, daily_cap=10,
                 exclusions_from=candidate, smtp_host="smtp.provider.example")
    assert dump(candidate) == before
    assert rows(candidate, "SELECT mode,stopped FROM control") == [("candidate", 1)]
    assert rows(target, "SELECT mode,stopped FROM control") == [("owner", 1)]
    assert rows(target, "SELECT value FROM permanent_suppressions ORDER BY value") == rows(
        candidate, "SELECT value FROM permanent_suppressions ORDER BY value")
    assert rows(target, "SELECT 1 FROM prior_contacts WHERE business_id='unknown'")
    assert rows(target, "SELECT count(*) FROM launch_authorizations") == [(0,)]


def test_owner_permission_only_covers_selected_drafts(campaign, tmp_path, local_smtp):
    c = campaign
    chosen = ["04", "05", "06", "07", "08"]
    with pytest.raises(Denied, match="specific selection"):
        owner.prepare(c.store, count=5, output=c.output, provider_basis="", batch_permission=True)
    batch = owner.prepare(c.store, count=5, draft_ids=chosen, output=c.output, provider_basis="", batch_permission=True)
    review = dict(reviewed_sha256=batch["reviewed_sha256"], expected_revision=batch["revision"],
                  decision="Only five", history_review="Checked prior sends", provider_basis="")
    with pytest.raises(Denied, match="eligibility"):
        owner.authorize(c.store, c.output.read_bytes(), **review)
    owner.authorize(c.store, c.output.read_bytes(), permission_note="Owner confirmed these five", **review)
    servers = local_smtp()
    result = owner.run(c.store, c.config, reviewed_sha256=batch["reviewed_sha256"])
    assert result["state"] == "complete" and len(servers) == 5
    assert all(f.result(timeout=3)[1] for f in servers)
    with sqlite3.connect(c.workspace) as db:
        assert db.execute("SELECT DISTINCT eligibility_status FROM prospects").fetchall() == [("held_provider_policy",)]
    with pytest.raises(Denied, match="Only 0 eligible"):
        owner.prepare(c.store, count=1, output=tmp_path / "later.json", provider_basis="")
