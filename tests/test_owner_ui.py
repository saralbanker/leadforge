"""Local owner window with a private scratch workspace."""

from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from leadforge.owner_ui import create_app
from leadforge.operational.store import OperationalStore
from test_owner_outreach import BASIS, campaign, diagnostic, local_smtp, reviewed  # noqa: F401
from test_operational_provider import ACCOUNT, SECRET, loopback  # noqa: F401
from test_operational_phase2 import tls  # noqa: F401


@pytest.fixture
def window(tmp_path, campaign):  # noqa: F811
    state = tmp_path / "private"
    app = create_app(state, campaign.workspace, tmp_path / "history.db", "fixture")
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 34567)) as client:
        client.headers["x-leadforge-window"] = "fixture"
        client.store = OperationalStore(state / "owner.db")
        yield client


def test_owner_window_local_and_private(window):
    assert window.get("/api/owner/status", headers={"x-leadforge-window": "other"}).status_code == 403
    assert window.get("/api/owner/status", headers={"origin": "https://other.example"}).status_code == 403
    assert window.get("/api/owner/status").json()["configured"] is False
    assert window.post("/api/owner/start", json={"digest": "bad", "history": "test", "send_live": True}).status_code == 409


def test_owner_window_routes_each_sender_to_its_own_profile(window, tmp_path, campaign):  # noqa: F811
    setup(window)
    gmail = tmp_path / "gmail"
    email = "second@gmail.com"
    with TestClient(create_app(gmail, campaign.workspace, tmp_path / "history.db", "fixture"),
                    base_url="http://127.0.0.1", client=("127.0.0.1", 34567),
                    headers={"x-leadforge-window": "fixture"}) as client:
        response = client.post("/api/owner/setup", json=dict(sender=email, host="smtp.gmail.com",
                               password=SECRET.decode(), port=587, daily_cap=5))
        assert response.status_code == 200

    app = create_app(tmp_path / "private", campaign.workspace, tmp_path / "history.db", "fixture",
                     gmail_state=gmail)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 34567)) as client:
        path = "/senders/gmail/api/owner"
        assert client.get(f"{path}/status").status_code == 403
        client.headers.update({"x-leadforge-window": "fixture", "origin": "http://127.0.0.1"})
        assert client.get(f"{path}/status", headers={"origin": "https://other.example"}).status_code == 403
        assert client.get(f"{path}/status").json()["login"] == email
        assert client.post(f"{path}/daily-limit", json={"daily_cap": 7}).status_code == 200
        default = client.get("/api/owner/status").json()
        assert default["login"] == ACCOUNT
        assert default["senders"] == {"default": ACCOUNT, "gmail": email}
        assert default["status"]["daily_cap"] == 20
        assert client.get(f"{path}/status").json()["status"]["daily_cap"] == 7


def setup(window):
    response = window.post("/api/owner/setup", json=dict(sender=ACCOUNT, host="smtp.provider.example",
                                                       password=SECRET.decode(), port=465, daily_cap=20))
    assert response.status_code == 200 and SECRET not in response.content
    reviewed(window.store)
    status = window.get("/api/owner/status")
    assert "password" not in status.text and status.json()["status"]["stopped"]
    assert len(status.json()["drafts"]) == 20
    preview = window.post("/api/owner/preview", json={"ids": ["07", "04"], "basis": BASIS})
    assert preview.status_code == 200, preview.text
    assert [m["draft_ref"] for m in preview.json()["messages"]] == ["07", "04"]
    return dict(digest=preview.json()["reviewed_sha256"], history="fixture history", send_live=True)


def test_owner_window_preview_is_not_authorization(window, tmp_path, monkeypatch):
    monkeypatch.setenv("LEADFORGE_STRICT_OFFLINE", "1")
    grant = setup(window)
    assert window.post("/api/owner/start", json=grant).status_code == 409
    monkeypatch.delenv("LEADFORGE_STRICT_OFFLINE")
    assert window.post("/api/owner/start", json=grant | dict(send_live=False)).status_code == 409
    assert window.post("/api/owner/start", json=grant | dict(digest="invalid")).status_code == 409
    assert window.post("/api/owner/stop").status_code == 200
    assert window.post("/api/owner/start", json=grant).status_code == 409
    assert window.get("/api/owner/status").json()["attempts"] == []
    assert OperationalStore(tmp_path / "private/owner.db").status()["stopped"]


def test_gmail_sender_review_requires_matching_recipient_evidence(window, campaign):  # noqa: F811
    from base64 import b64encode
    import json
    import sqlite3

    from leadforge.pipeline.monitor import ensure_monitor_tables
    from leadforge.pipeline.workspace import WorkspaceStore

    email = "second@gmail.com"
    host = "smtp.gmail.com"
    response = window.post("/api/owner/setup", json=dict(sender=email, host=host,
                           password=SECRET.decode(), port=587, daily_cap=5))
    assert response.status_code == 200
    raw = diagnostic().replace(ACCOUNT.encode(), email.encode()).replace(b"sender.example", b"gmail.com")
    raw = raw.replace(b"09:55:00 +0530", b"09:59:01 +0530")
    proof = dict(receiver="mx.test", confirmed=True, original=b64encode(raw).decode())
    path = "/api/owner/review-auth"
    assert window.post(path, json=proof).status_code == 409

    with window.store._write("TRANSMISSION_RESULT", {"failure_class": "authentication_rejection"}):
        pass
    campaign.clock[0] += 2
    delivery = window.get("/api/owner/status").json()["status"]["delivery"]
    assert delivery["authentication"] == "rejected" and not delivery["authentication_ready"]

    ensure_monitor_tables(WorkspaceStore(campaign.workspace))
    with sqlite3.connect(campaign.workspace) as db:
        db.execute("""INSERT INTO diagnostic_messages
            (id, message_id, recipient_email, sender_email, reply_to, subject, authorization_ref,
             smtp_code, sent_at_utc, sent_folder_confirmed, reply_received_at_utc)
            VALUES ('gmail-proof','proof@gmail.com','test@receiver.example',?,?,'test','fixture',250,'t',0,'t')""",
                   (email, email))
        db.execute("""INSERT INTO activity_log(ts_utc,category,message,details_json)
            VALUES ('t','diagnostic_send','fixture',?)""",
                   (json.dumps(dict(smtp_host=host, message_id="proof@gmail.com")),))
    assert window.get("/api/owner/status").json()["diagnostic"]["reply_received"]
    assert window.post(path, json=proof).status_code == 409
    with sqlite3.connect(campaign.workspace) as db:
        db.execute("UPDATE diagnostic_messages SET sent_folder_confirmed=1 WHERE id='gmail-proof'")
    response = window.post(path, json=proof)
    assert response.status_code == 200, response.text
    status = window.get("/api/owner/status").json()
    assert status["status"]["delivery"]["authentication"] == "reviewed"
    assert status["status"]["stopped"] and not status["attempts"]


def test_owner_template_matches_preview_and_wire(window, campaign, tmp_path):  # noqa: F811
    from base64 import b64decode
    import sqlite3

    from fastapi import FastAPI

    from leadforge.control_room_api import create_control_room_router
    from leadforge.operational.synthetic import decode, parse_mail

    with sqlite3.connect(campaign.workspace) as db:
        db.execute("CREATE TABLE contacts (business_id TEXT, email TEXT, first_name TEXT)")
        db.executemany("INSERT INTO contacts VALUES (?, ?, ?)", [
            ("07", "USER@firm07.example", " Priya "),
            ("04", "other@firm04.example", "Wrong"),
            ("05", "user@firm05.example", " "),
            ("06", "user@firm06.example", "Anya"),
            ("06", "user@firm06.example", "Isha"),
        ])
    setup(window)
    drafts = {draft["id"]: draft for draft in window.get("/api/owner/status").json()["drafts"]}
    ids = ["07", "04", "05", "06"]
    before = set((tmp_path / "private").glob("batch-*.json"))
    preview = window.post("/api/owner/preview", json={"ids": ids, "basis": BASIS})
    assert preview.status_code == 200, preview.text
    artifact, = set((tmp_path / "private").glob("batch-*.json")) - before
    frozen = decode(artifact.read_bytes())

    studio = FastAPI()
    studio.include_router(create_control_room_router(workspace_db=campaign.workspace))
    client = TestClient(studio)
    templates = client.get("/api/control-room/templates").json()
    outreach = templates["outreach_template"]
    assert outreach["name"] == "First-touch outreach"
    assert outreach["body_template"].startswith("Hi [First Name],\n")
    assert any(item["id"] == "orvion-website-t1" for item in templates["items"])
    original_drafts = client.get("/api/control-room/drafts").json()

    for draft_id, message, item in zip(ids, preview.json()["messages"], frozen["messages"], strict=True):
        body = message["body"]
        assert body == drafts[draft_id]["body"]
        assert body.splitlines()[0] == ("Hi Priya," if draft_id == "07" else "Hi,")
        assert "I'll build a solution for you free of charge." in body
        assert body.endswith("Thanks,\nSaral Banker")
        wire_body = parse_mail(b64decode(item["payload_b64"])).get_content()
        assert "\n".join(wire_body.splitlines()) == body
        personalized = client.get("/api/control-room/templates/first-touch/preview", params={"prospect_id": draft_id})
        assert personalized.status_code == 200, personalized.text
        assert personalized.json()["body"] == body
    assert client.get("/api/control-room/drafts").json() == original_drafts


def test_first_touch_subject_edit_reaches_batch_and_invalidates_old_preview(window, campaign, tmp_path, monkeypatch):  # noqa: F811
    from base64 import b64decode

    from fastapi import FastAPI

    from leadforge.control_room_api import create_control_room_router
    from leadforge.operational.synthetic import decode, parse_mail

    monkeypatch.delenv("LEADFORGE_STRICT_OFFLINE", raising=False)
    old_grant = setup(window)
    studio = FastAPI()
    studio.include_router(create_control_room_router(workspace_db=campaign.workspace))
    client = TestClient(studio)
    base = "/api/control-room/templates"
    edit = f"{base}/first-touch/subject"
    assert client.put(edit, json={"subject": "Hello\r\nBcc: extra@example.test"}).status_code == 400
    subject = "A question about your workflow"
    saved = client.put(edit, json={"subject": f" {subject} "})
    assert saved.json() == {"subject": subject, "authorizes_sending": False}
    assert client.get(base).json()["outreach_template"]["subject_template"] == subject
    personal = client.get(f"{base}/first-touch/preview", params={"prospect_id": "07"}).json()
    assert personal["subject"] == subject

    stale = window.post("/api/owner/start", json=old_grant)
    assert stale.status_code == 409 and "Draft" in stale.json()["detail"]
    assert window.store.status()["stopped"]
    drafts = window.get("/api/owner/status").json()["drafts"]
    assert next(draft for draft in drafts if draft["id"] == "07")["subject"] == subject
    before = set((tmp_path / "private").glob("batch-*.json"))
    fresh = window.post("/api/owner/preview", json={"ids": ["07"], "basis": BASIS})
    assert fresh.json()["messages"][0]["subject"] == subject
    artifact, = set((tmp_path / "private").glob("batch-*.json")) - before
    item, = decode(artifact.read_bytes())["messages"]
    assert item["identity"]["subject"] == str(parse_mail(b64decode(item["payload_b64"]))["Subject"]) == subject

    assert client.put(edit, json={"subject": ""}).status_code == 200
    drafts = window.get("/api/owner/status").json()["drafts"]
    assert next(draft for draft in drafts if draft["id"] == "07")["subject"] == "An offer"


@pytest.mark.parametrize("campaign", [36], indirect=True)
def test_daily_limit_updates_an_existing_owner_database(window, campaign, monkeypatch):  # noqa: F811
    from pathlib import Path
    from threading import Event

    from leadforge.operational import database, owner
    from leadforge.operational.database import connect, transaction

    setup_data = dict(sender=ACCOUNT, host="smtp.provider.example", password=SECRET.decode(), port=465)
    assert window.post("/api/owner/setup", json=setup_data).status_code == 409
    assert window.post("/api/owner/setup", json=setup_data | {"daily_cap": 20}).status_code == 200
    reviewed(window.store)

    # Recreate the control table as it exists in a pre-update owner database.
    schema = Path(database.__file__).with_name("owner_control.sql").read_text()
    with closing(connect(window.store.path)) as db, transaction(db):
        db.execute("ALTER TABLE control RENAME TO control_new")
        db.execute(schema.replace("daily_cap > 0", "daily_cap BETWEEN 1 AND 20"))
        db.execute("INSERT INTO control SELECT * FROM control_new")
        db.execute("DROP TABLE control_new")
        db.execute(f"PRAGMA user_version = {database.LEGACY_OWNER_VERSION}")

    status = window.get("/api/owner/status").json()
    ids = [draft["id"] for draft in status["drafts"]]
    assert len(ids) == 32
    preview_url = "/api/owner/preview"
    limit_url = "/api/owner/daily-limit"
    assert window.post(preview_url, json={"ids": ids, "basis": BASIS}).status_code == 409
    for invalid in (0, -1, True, "32", 1.5):
        assert window.post(limit_url, json={"daily_cap": invalid}).status_code == 422
    assert window.post(limit_url, json={"daily_cap": 32}).status_code == 200
    assert window.store.status()["daily_cap"] == 32
    assert window.store.status()["stopped"]
    first = window.post(preview_url, json={"ids": ids, "basis": BASIS})
    assert first.status_code == 200, first.text

    assert window.post(limit_url, json={"daily_cap": 31}).status_code == 200
    stale = dict(digest=first.json()["reviewed_sha256"], history="Reviewed", send_live=True)
    monkeypatch.delenv("LEADFORGE_STRICT_OFFLINE", raising=False)
    assert window.post("/api/owner/start", json=stale).status_code == 409
    assert window.post(preview_url, json={"ids": ids, "basis": BASIS}).status_code == 409

    fresh = window.post(preview_url, json={"ids": ids[:31], "basis": BASIS})
    assert fresh.status_code == 200, fresh.text
    approved = Event()

    def fake_run(*args, **kwargs):
        approved.set()
        return {}

    monkeypatch.setattr(owner, "run", fake_run)
    start = window.post("/api/owner/start", json=stale | {"digest": fresh.json()["reviewed_sha256"]})
    assert start.status_code == 200, start.text
    assert approved.wait(2)
    assert window.get("/api/owner/status").json()["status"]["daily_cap"] == 31


def test_owner_window_basis_is_optional_for_non_gmail(window):
    response = window.post("/api/owner/setup", json=dict(sender=ACCOUNT, host="smtp.provider.example",
                                                       password=SECRET.decode(), port=465, daily_cap=20))
    assert response.status_code == 200
    preview = window.post("/api/owner/preview", json={"ids": ["07"], "basis": ""})
    assert preview.status_code == 200, preview.text
    assert preview.json()["provider_basis"] == ""
    assert len(preview.json()["messages"]) == 1


def test_stop_invalidates_old_batch_without_pause_resume_step(window, tmp_path, campaign, local_smtp):  # noqa: F811
    import socket
    import time

    grant = setup(window)
    servers = local_smtp()
    monkeypatch_getaddr = socket.getaddrinfo
    socket.getaddrinfo = lambda *a, **kw: [(2, 1, 6, "", ("8.8.8.8", 0))]
    try:
        assert window.post("/api/owner/stop").status_code == 200
        assert window.post("/api/owner/resume").status_code == 404
        campaign.clock[0] += 1
        state = tmp_path / "private"
        app = create_app(state, campaign.workspace, tmp_path / "history.db", "restarted")
        with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 34567),
                        headers={"x-leadforge-window": "restarted"}) as restarted:
            # Stale grant before stop is rejected
            assert restarted.post("/api/owner/start", json=grant).status_code == 409
            assert not servers
            # A freshly reviewed batch can be sent immediately without a manual resume step
            preview = restarted.post("/api/owner/preview", json={"ids": ["07", "04"], "basis": BASIS}).json()
            fresh = grant | {"digest": preview["reviewed_sha256"]}
            assert restarted.post("/api/owner/start", json=fresh).status_code == 200
            for _ in range(100):
                current = restarted.get("/api/owner/status").json()
                if not current["running"]:
                    break
                time.sleep(.03)
            assert current["status"]["state"] == "complete", current["error"]
            assert len(servers) == 2 and all(f.result(timeout=2)[1] for f in servers)
    finally:
        socket.getaddrinfo = monkeypatch_getaddr


def test_owner_window_run(window, monkeypatch, local_smtp):  # noqa: F811
    import socket
    import time

    grant = setup(window)
    servers = local_smtp()
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("8.8.8.8", 0))])
    assert window.post("/api/owner/start", json=grant).status_code == 200
    assert window.post("/api/owner/start", json=grant).status_code == 409
    for _ in range(100):
        current = window.get("/api/owner/status").json()
        if not current["running"]:
            break
        time.sleep(.03)
    assert current["status"]["state"] == "complete", current["error"]
    assert len(servers) == 2 and all(f.result(timeout=2)[1] for f in servers)


def test_profile_rotation_invalidates_review(window, tmp_path, local_smtp):  # noqa: F811
    grant = setup(window)
    servers = local_smtp()
    response = window.post("/api/owner/setup", json=dict(sender=ACCOUNT, host="smtp.provider.example",
                                                        password="another-secret", port=587))
    assert response.status_code == 200
    assert len(list((tmp_path / "private").glob("*.secret"))) == 1
    assert window.get("/api/owner/status").json()["port"] == 587
    assert window.post("/api/owner/start", json=grant).status_code == 409
    assert not servers


def test_stale_draft_keeps_stop_active(window, campaign, local_smtp):  # noqa: F811
    import sqlite3
    grant = setup(window)
    servers = local_smtp()
    with sqlite3.connect(campaign.workspace) as db:
        db.execute("UPDATE email_drafts SET status='REJECTED' WHERE id='07'")
    assert window.post("/api/owner/start", json=grant).status_code == 409
    assert window.get("/api/owner/status").json()["status"]["stopped"]
    assert not servers


@pytest.mark.parametrize("sender", [ACCOUNT, "second@gmail.com"])
def test_gmail_window_five_with_one_review(window, local_smtp, monkeypatch, sender):  # noqa: F811
    import socket
    import time

    import test_operational_provider

    monkeypatch.setattr(test_operational_provider, "ACCOUNT", sender)
    servers = local_smtp(hostname="smtp.gmail.com")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("8.8.8.8", 0))])
    result = window.post("/api/owner/setup", json=dict(sender=sender, host="smtp.gmail.com",
                                                      password=SECRET.decode(), port=465, daily_cap=20))
    assert result.status_code == 200
    if sender == ACCOUNT:
        reviewed(window.store)
    else:
        status = window.get("/api/owner/status").json()["status"]
        assert status["stopped"] and status["delivery"]["authentication"] == "smtp_login"
    drafts = window.get("/api/owner/status").json()["drafts"]
    assert len(drafts) == 20
    assert all(d["batch_permission"] and d["available"] and not d["needs_basis"] for d in drafts)
    ids = [d["id"] for d in drafts[:5]]
    assert window.post("/api/owner/preview", json={"ids": ids}).status_code == 409
    preview = window.post("/api/owner/preview", json={"ids": ids, "batch_permission": True}).json()
    assert preview["batch_permission"] and len(preview["messages"]) == 5
    grant = dict(digest=preview["reviewed_sha256"], history="Fixture history reviewed", send_live=True)
    assert window.post("/api/owner/start", json=grant).status_code == 409
    assert not servers
    assert window.post("/api/owner/start", json=grant | {"batch_permission": True}).status_code == 200
    for _ in range(120):
        status = window.get("/api/owner/status").json()
        if not status["running"]:
            break
        time.sleep(.03)
    assert status["status"]["state"] == "complete", status["error"]
    assert len(servers) == 5 and all(f.result(timeout=3)[1] for f in servers)
    assert len(status["drafts"]) == 15 and all(d["id"] not in ids for d in status["drafts"])


def test_spacemail_window_sends_full_batch(window, local_smtp, monkeypatch, campaign, tmp_path):  # noqa: F811
    from base64 import b64encode
    import json
    import sqlite3
    import socket
    import time

    from leadforge.operational.provider import SPACEMAIL_HOST

    servers = local_smtp(hostname=SPACEMAIL_HOST)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("8.8.8.8", 0))])
    response = window.post("/api/owner/setup", json=dict(sender=ACCOUNT, host=SPACEMAIL_HOST,
                                                       password=SECRET.decode(), port=465, daily_cap=20))
    assert response.status_code == 200, response.text
    # Use the same private .env profile as the local launcher.
    profile = tmp_path / "private" / "smtp.json"
    env = tmp_path / ".env"
    env.write_bytes(b"SPACEMAIL_PASSWORD=" + SECRET + b"\n")
    env.chmod(0o600)
    profile.write_text(json.dumps(dict(json.loads(profile.read_text()), secret_file=str(env),
                                       secret_env_key="SPACEMAIL_PASSWORD")))
    proof = dict(receiver="mx.test", confirmed=True, original=b64encode(diagnostic()).decode())
    review = "/api/owner/review-auth"
    # Matching From addresses alone cannot transfer a prior provider's review.
    assert window.post(review, json=proof).status_code == 409
    with sqlite3.connect(campaign.workspace) as ws:
        ws.execute("UPDATE diagnostic_messages SET sent_folder_confirmed=0, sent_at_utc='2026-12-21T04:25:00Z'")
        ws.execute("""INSERT INTO activity_log(ts_utc,category,message,details_json)
                      VALUES ('t','diagnostic_send','fixture',?)""",
                   (json.dumps(dict(smtp_host=SPACEMAIL_HOST, message_id="proof@sender.example")),))
    initial = window.get("/api/owner/status").json()
    assert initial["status"]["delivery"]["authentication"] == "unverified"
    assert window.post("/api/owner/preview", json={"ids": ["07"]}).status_code == 409
    frozen = window.post("/api/owner/preview", json={"ids": ["07"], "batch_permission": True}).json()
    grant = dict(digest=frozen["reviewed_sha256"], history="Checked", send_live=True, batch_permission=True)
    assert window.post("/api/owner/start", json=grant).status_code == 409
    assert initial["diagnostic"]["reply_received"] and not initial["diagnostic"]["sent_confirmed"]
    assert window.post(review, json=proof).status_code == 409
    with sqlite3.connect(campaign.workspace) as ws:
        ws.execute("UPDATE diagnostic_messages SET sent_folder_confirmed=1")
    assert window.post(review, json=proof | dict(confirmed=False)).status_code == 409
    bad = diagnostic().replace(b"dkim=pass", b"dkim=fail")
    assert window.post(review, json=proof | dict(original=b64encode(bad).decode())).status_code == 409
    assert window.post(review, json=proof).status_code == 200
    assert window.store.status()["stopped"] and not servers
    assert window.post("/api/owner/start", json=grant).status_code == 409
    drafts = window.get("/api/owner/status").json()["drafts"]
    ids = [draft["id"] for draft in drafts if draft["available"]]
    assert len(ids) == 20
    assert all(d["batch_permission"] and not d["needs_basis"] for d in drafts)
    preview = window.post("/api/owner/preview", json={"ids": ids, "batch_permission": True})
    assert preview.status_code == 200, preview.text
    grant = dict(digest=preview.json()["reviewed_sha256"], history="Fixture history reviewed", send_live=True)
    assert window.post("/api/owner/start", json=grant).status_code == 409
    response = window.post("/api/owner/start", json=grant | {"batch_permission": True})
    assert response.status_code == 200, response.text
    for _ in range(200):
        status = window.get("/api/owner/status").json()
        if not status["running"]:
            break
        time.sleep(.03)
    assert status["status"]["batch"]["states"]["accepted"] == 20, status["error"]
    assert status["status"]["state"] == "complete"
    assert len(servers) == 20 and all(f.result(timeout=3)[1] for f in servers)


def test_spacemail_recipient_trace_matches_recorded_submission(window, campaign):  # noqa: F811
    from base64 import b64encode
    import json
    import sqlite3
    from leadforge.operational.provider import SPACEMAIL_HOST

    setup_result = window.post("/api/owner/setup", json=dict(sender=ACCOUNT, host=SPACEMAIL_HOST,
                                                             password=SECRET.decode(), port=465, daily_cap=20))
    assert setup_result.status_code == 200
    queue = "4jvExample12345"
    response = f"2.0.0 Ok: queued as {queue}"
    activity = dict(smtp_host=SPACEMAIL_HOST, message_id="proof@sender.example", smtp_response=response,
                    smtp_code=250, sender_email=ACCOUNT, to="test@receiver.example")
    with sqlite3.connect(campaign.workspace) as ws:
        ws.execute("""UPDATE diagnostic_messages SET sent_folder_confirmed=0, smtp_response=?,
                      sent_at_utc='2026-12-21T04:25:03Z'""", (response,))
        ws.execute("""INSERT INTO activity_log(ts_utc,category,message,details_json)
                      VALUES ('t','diagnostic_send','fixture',?)""", (json.dumps(activity),))

    trace = (f"Received: from sender.example (unknown [192.0.2.1])\r\n"
             f" by {SPACEMAIL_HOST} (Postfix) with ESMTPSA id {queue}\r\n"
             " for <test@receiver.example>; Mon, 21 Dec 2026 04:25:01 +0000 (UTC)\r\n").encode()

    def review(raw):
        return window.post("/api/owner/review-auth", json=dict(receiver="mx.test", confirmed=True,
                                                               original=b64encode(raw).decode()))

    raw = trace + diagnostic()
    for invalid in (diagnostic(), trace + raw, raw.replace(queue.encode(), queue.lower().encode()),
                    raw.replace(b"mail.spacemail.com", b"other.example"),
                    raw.replace(b"ESMTPSA", b"ESMTP"), raw.replace(b"04:25:01", b"03:25:01"),
                    raw.replace(b"for <test@", b"for <other@"), raw.replace(b"spf=pass", b"spf=fail")):
        assert review(invalid).status_code == 409
    result = review(raw)
    assert result.status_code == 200, result.text
    assert review(raw).status_code == 409
    with sqlite3.connect(campaign.workspace) as ws:
        assert ws.execute("SELECT sent_folder_confirmed FROM diagnostic_messages").fetchone() == (0,)
    with sqlite3.connect(window.store.path) as db:
        event = db.execute("SELECT details FROM operational_events WHERE kind='OWNER_AUTH_REVIEW'").fetchone()
        assert json.loads(event[0])["submission_evidence"] == "spacemail_queue_trace"
    campaign.clock[0] += 86400
    status = window.get("/api/owner/status").json()["status"]
    assert status["stopped"] and status["delivery"]["authentication"] == "reviewed"
