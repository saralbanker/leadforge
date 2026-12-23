"""Local owner window with a private scratch workspace."""

import pytest
from fastapi.testclient import TestClient

from leadforge.owner_ui import create_app
from leadforge.operational.store import OperationalStore
from test_owner_outreach import BASIS, campaign, local_smtp, reviewed  # noqa: F401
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


def setup(window):
    response = window.post("/api/owner/setup", json=dict(sender=ACCOUNT, host="smtp.provider.example",
                                                       password=SECRET.decode(), port=465))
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


def test_owner_window_basis_is_optional_for_non_gmail(window):
    response = window.post("/api/owner/setup", json=dict(sender=ACCOUNT, host="smtp.provider.example",
                                                       password=SECRET.decode(), port=465))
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


def test_gmail_window_five_with_one_review(window, local_smtp, monkeypatch):  # noqa: F811
    import socket
    import time

    servers = local_smtp(hostname="smtp.gmail.com")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("8.8.8.8", 0))])
    result = window.post("/api/owner/setup", json=dict(sender=ACCOUNT, host="smtp.gmail.com",
                                                      password=SECRET.decode(), port=465))
    assert result.status_code == 200
    reviewed(window.store)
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
