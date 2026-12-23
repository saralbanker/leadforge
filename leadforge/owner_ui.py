"""Local owner window. Start explicitly with python -m leadforge.owner_ui."""

from contextlib import closing
from datetime import datetime
import os
import re
import time
from pathlib import Path
import secrets
import socket
import sys
import sqlite3
from threading import Lock, Thread, Timer
import webbrowser

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr, StrictBool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .operational import owner, scheduler, store as persistence
from .operational.database import connect
from .operational.provider import google_submission, spacemail_submission
from .operational.store import Denied, OperationalStore, require
from .operational.synthetic import decode, encode, read_fixture, write_artifact


class Setup(BaseModel):
    sender: str
    login: str = ""
    host: str
    port: int
    password: SecretStr


class Selection(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=20)
    basis: str = Field(default="", max_length=1024)
    batch_permission: StrictBool = False


class Confirm(BaseModel):
    digest: str
    history: str = Field(min_length=1, max_length=1024)
    send_live: StrictBool
    batch_permission: StrictBool = False


def create_app(state, workspace, exclusions, token):
    from .control_room_server import app as dashboard

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    store = OperationalStore(state / "owner.db")
    profile = state / "smtp.json"
    lock = Lock()
    pending = None
    worker = None
    last_error = ""

    @app.middleware("http")
    async def local_window(request: Request, call_next):
        if request.url.path.startswith("/api/owner/"):
            origin = request.headers.get("origin")
            key = request.headers.get("x-leadforge-window", "")
            if (request.client.host not in ("127.0.0.1", "::1")
                    or origin and origin != str(request.base_url).rstrip("/")
                    or not key.isascii() or not secrets.compare_digest(key, token)):
                return JSONResponse({"detail": "Open LeadForge from the local launcher."}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.exception_handler(Denied)
    async def error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(OSError)
    @app.exception_handler(ValueError)
    async def storage_error(request, exc):
        return JSONResponse({"detail": "Check the workspace, owner files and sender settings."}, status_code=409)

    def running():
        return worker is not None and worker.is_alive()

    def profile_data():
        if not profile.exists():
            return {}
        return decode(read_fixture(profile, limit=16384, deadline=time.monotonic() + 2))

    @app.get("/api/owner/status")
    def status():
        configured = store.path.is_file()
        settings = owner._settings(store) if configured else {}
        if configured:
            require(settings["workspace"] == str(workspace.resolve()), "Open the workspace used for sender setup.")
        gmail = configured and google_submission(settings["smtp_host"])
        drafts = []
        if workspace.exists():
            for row in owner.candidates(workspace, store if configured else None):
                held = row["eligibility_status"] == "held_provider_policy"
                drafts.append(dict(id=row["id"], name=row["name"], email=row["recipient_email"],
                                   subject=row["subject"], body=row["body"],
                                   eligible=bool(configured and owner._eligible(row, "", settings)),
                                   needs_basis=held and not gmail, batch_permission=held and gmail,
                                   available=not configured or owner._eligible(
                                       row, "review", settings, batch_permission=gmail)))
        attempts = []
        snapshot = None
        if configured:
            with closing(connect(store.path, readonly=True)) as db:
                db.execute("BEGIN")
                snapshot = scheduler.status(store, connection=db)
                snapshot["eligible"] = sum(d["eligible"] for d in drafts)
                failures = snapshot["delivery"]["failures"]
                attempts = [dict(row, failure=failures.get(row["message_id"])) for row in db.execute(
                    "SELECT message_id,recipient,state,updated_at FROM attempts ORDER BY updated_at DESC LIMIT 100")]
        now = datetime.fromtimestamp(persistence._now(), persistence.IST)
        return dict(configured=configured, profile=profile.is_file(), running=running(), error=last_error,
                    port=profile_data().get("port"), closed=now.weekday() >= 5 or now.hour >= 17,
                    offline=os.getenv("LEADFORGE_STRICT_OFFLINE") == "1",
                    sender=settings.get("visible_from"), reply_to=settings.get("sender"),
                    host=settings.get("smtp_host"), login=settings.get("login"),
                    drafts=drafts, status=snapshot, attempts=attempts)

    @app.post("/api/owner/setup")
    def setup(data: Setup):
        nonlocal pending
        with lock:
            require(not running(), "Stop the active batch first.")
            require(data.port in (465, 587), "Select port 465 or 587.")
            previous = profile_data()
            require(not previous or store.path.exists(), "A profile already exists without an owner database.")
            host = data.host.strip().lower()
            sender = data.sender.strip().lower()
            login = data.login.strip().lower() or sender
            password = data.password.get_secret_value()
            require(0 < len(password) <= 4096 and password.isascii() and password.isprintable(),
                    "Enter the SMTP password from your provider.")
            require(not google_submission(host) or host == "smtp.gmail.com", "Use smtp.gmail.com for Gmail.")
            require(not spacemail_submission(host) or data.port == 465, "Spacemail requires port 465 with implicit TLS.")
            state.mkdir(parents=True, exist_ok=True, mode=0o700)
            require(state.stat().st_uid == os.geteuid() and not state.stat().st_mode & 0o077,
                    "Use a private owner directory with permissions 0700.")
            if not store.path.exists():
                require(exclusions.is_file(), "The historical exclusions database is missing.")
                owner.create(store.path, draft_db=workspace, sender=sender, login=login, smtp_host=host,
                             daily_cap=20, exclusions_from=exclusions)
            settings = owner._settings(store)
            require((sender, login, host) == (settings["sender"], settings["login"], settings["smtp_host"]),
                    "Use the account registered in this owner database.")
            secret = state / f"smtp-{secrets.token_hex(8)}.secret"
            write_artifact(secret, password.encode("ascii"))
            staged = secret.with_suffix(".json")
            try:
                write_artifact(staged, encode(dict(account=sender, login=login, hostname=host, port=data.port,
                    tls="implicit" if data.port == 465 else "starttls", secret_file=str(secret),
                    auth="app_password" if google_submission(host) else "password",
                    deadlines=dict(connect=10, command=20, total=90))))
                os.replace(staged, profile)
            except Exception:
                secret.unlink(missing_ok=True)
                staged.unlink(missing_ok=True)
                raise
            pending = None
            old = Path(previous.get("secret_file", ""))
            if old.parent == state and re.fullmatch(r"smtp-[a-f0-9]{16}\.secret", old.name):
                old.unlink(missing_ok=True)
            return {"saved": True}

    @app.post("/api/owner/preview")
    def preview(data: Selection):
        nonlocal pending, last_error
        with lock:
            require(store.path.is_file() and profile.is_file(), "Set up the sender first.")
            require(not running(), "A batch is running.")
            info = owner._settings(store)
            require(info["workspace"] == str(workspace.resolve()), "The configured workspace changed.")
            dest = state / f"batch-{secrets.token_hex(12)}.json"
            require(not data.batch_permission or google_submission(info["smtp_host"]),
                    "This account uses the provider approval reference.")
            result = owner.prepare(store, count=len(data.ids), draft_ids=data.ids, output=dest,
                                   provider_basis=data.basis, batch_permission=data.batch_permission)
            pending = (result, dest)
            last_error = ""
            return result

    def submit(digest):
        nonlocal last_error
        try:
            outcome = owner.run(store, profile, reviewed_sha256=digest)
            if outcome.get("evidence"):
                last_error = outcome["evidence"]
        except Denied as exc:
            last_error = str(exc)
        except Exception:
            last_error = "Delivery interrupted. Check the attempt history before continuing."

    @app.post("/api/owner/start")
    def start(data: Confirm):
        nonlocal pending, worker, last_error
        with lock:
            require(data.send_live and data.history.strip(), "Confirm the review before sending.")
            if store.path.is_file():
                require(not persistence.owner_paused(store.status()), "Campaign sending is paused.")
            require(os.getenv("LEADFORGE_STRICT_OFFLINE") != "1", "Offline mode blocks live email.")
            require(not running() and pending is not None, "Review the batch again.")
            result, dest = pending
            require(data.digest == result["reviewed_sha256"], "The selection changed. Review the batch again.")
            require(data.batch_permission == result["batch_permission"], "Confirm the reviewed batch scope.")
            revision = result["revision"]
            owner.authorize(store, dest.read_bytes(), reviewed_sha256=data.digest, expected_revision=revision,
                            decision="Owner confirmed exact messages in local window", history_review=data.history,
                            provider_basis=result["provider_basis"], resume_owner=True,
                            permission_note=("Owner confirmed permission for these selected messages in the local window"
                                             if data.batch_permission else ""))
            pending = None
            last_error = ""
            worker = Thread(target=submit, args=(data.digest,), daemon=True)
            worker.start()
            return {"started": True}

    @app.post("/api/owner/stop")
    def stop():
        nonlocal pending
        with lock:
            require(store.path.is_file(), "No owner account configured.")
            store.set_stop(True, decision="Owner stopped outreach in local window")
            pending = None
            return {"stopped": True}

    @app.post("/api/owner/resume")
    def resume():
        nonlocal pending
        with lock:
            require(store.path.is_file(), "No owner account configured.")
            require(not running(), "Wait for the current delivery attempt to finish.")
            require(persistence.owner_paused(store.status()), "Campaign sending is already available.")
            store.set_stop(False, decision="Owner manually resumed campaign sending in local window")
            pending = None
            return {"stopped": False}

    app.mount("/", dashboard)
    return app


def main():
    import uvicorn

    root = Path("/mnt/data/leadforge_data")
    state = Path(os.getenv("LEADFORGE_OWNER_DIR", "~/.local/share/leadforge/spacemail")).expanduser().resolve()
    workspace = Path(os.environ.setdefault("LEADFORGE_WORKSPACE_DB", str(root / "live_portfolio/workspace.db")))
    exclusions = Path(os.getenv("LEADFORGE_EXCLUSIONS_DB", root / "candidates/sqlite_phase1_0ef8e35/operational_candidate.db"))
    os.environ["LEADFORGE_OPERATIONAL_DB"] = str(state / "owner.db")
    key = secrets.token_urlsafe(32)
    app = create_app(state, workspace, exclusions, key)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/#window={key}"
        server = uvicorn.Server(uvicorn.Config(app, access_log=False))

        def open_window():
            # The fragment grants owner access. Keep it out of redirected logs.
            if sys.stdout.isatty():
                print(f"If the browser does not open, use this private link on this computer\n{url}", flush=True)
            webbrowser.open(url)

        opener = Timer(0.8, open_window)
        opener.start()
        try:
            server.run(sockets=[listener])
        finally:
            opener.cancel()


if __name__ == "__main__":
    main()
