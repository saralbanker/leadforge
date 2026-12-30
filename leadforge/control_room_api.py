"""Control Room FastAPI router backed by WorkspaceStore + Loop 1 OperationalStore.

Design invariants:
- Never exposes credentials, tokens, passwords, or secret settings.
- Template edits, prospect approvals, and draft approvals NEVER authorize sending.
- Operational actions (STOP, resume, suppress, exclude-prior-contact, prepare-batch)
  delegate directly to Loop 1's SQLite authority (`leadforge.operational`).
- Held candidate databases (`mode='candidate'`) are read-only from the UI.
- Never sends email or activates production scheduling.
"""

from __future__ import annotations

from contextlib import AsyncExitStack, closing
import json
import os
from pathlib import Path
import sqlite3
from typing import Annotated, Any, Dict, List, Literal, Optional
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from leadforge.config import BASE_DIR
from leadforge.operational import scheduler
from leadforge.operational.database import connect as op_connect, require_schema as op_require_schema
from leadforge.operational.provider import SPACEMAIL_HOST, SPACEMAIL_QUOTAS, provider_label, spacemail_submission
from leadforge.operational.store import Denied, OperationalStore
from leadforge.operational.synthetic import decode as op_decode, digest as op_digest
from leadforge.operational.validation import PERMANENT
from leadforge.pipeline.discovery import (
    enrich_official_website,
    load_exclusions,
    run_discovery_pipeline,
    run_official_site_pipeline,
)
from leadforge.pipeline.drafting import (
    ALLOWED_PLACEHOLDERS,
    LocalLMAdapter,
    extract_business_evidence,
    generate_draft,
    validate_draft,
    validate_template,
)
from leadforge.pipeline.first_touch import FIRST_TOUCH_SUBJECT_KEY, FIRST_TOUCH_TEMPLATE_ID, render_first_touch
from leadforge.pipeline.owner_phone_lookup import find_industry_owner_phones
from leadforge.pipeline.prospect_export import ExportUnavailable, ProspectExports
from leadforge.pipeline.responses import apply_response_event
from leadforge.pipeline.workspace import WorkspaceStore, is_secret_setting_key


class ProspectReviewRequest(BaseModel):
    review_status: str
    note: str = ""


class ProspectEligibilityRequest(BaseModel):
    eligibility_status: str
    basis: str = ""
    evidence: str = ""


class ProspectProjectRequest(BaseModel):
    project_status: Optional[str] = None
    scope_note: Optional[str] = None
    domain_hosting_agreed: Optional[bool] = None
    testimonial_status: Optional[str] = None
    case_study_status: Optional[str] = None
    portfolio_approved: Optional[bool] = None


class OfficialCandidatesRequest(BaseModel):
    candidates: List[Dict[str, Any]]
    enrich_websites: bool = True
    check_mx: bool = False


class ClassifyResponseRequest(BaseModel):
    sender_email: str
    subject: str = ""
    body: str = ""
    is_dsn: bool = False
    evidence_ref: str = ""


class ManualQueueRequest(BaseModel):
    count: int = 5
    exclude_draft_ids: List[str] = []


class ImportExistingRequest(BaseModel):
    source_db: Optional[str] = None
    limit: int = 500


class DiscoverRequest(BaseModel):
    city: str = "Ahmedabad"
    category: str = "Industrial Boilers"
    limit: int = 15
    enrich_websites: bool = True
    check_mx: bool = False


class OwnerPhoneLookupRequest(BaseModel):
    industry: str = Field(min_length=1, max_length=120)
    count: int = Field(default=20, ge=1, le=1000)


class TemplateUpdateRequest(BaseModel):
    name: str
    category: str = "website_design"
    subject_template: str
    body_template: str
    description: str = ""


class FirstTouchSubjectRequest(BaseModel):
    subject: str


class GenerateDraftRequest(BaseModel):
    prospect_id: str
    template_id: str = "orvion-website-t1"
    use_lm: bool = True


class UpdateDraftRequest(BaseModel):
    recipient_email: Optional[str] = None
    subject: str
    body: str
    opening_line: Optional[str] = None
    product_focus: Optional[str] = None


class DraftReviewRequest(BaseModel):
    status: str
    note: str = ""


class SettingUpdateRequest(BaseModel):
    value: str


class StopResumeRequest(BaseModel):
    decision: str


class PrepareBatchRequest(BaseModel):
    campaign: str
    launch: Optional[str] = None
    draft_ids: List[str]
    daily_cap: int = 5
    send_date: Optional[str] = None
    require_eligible: bool = False


class SuppressRequest(BaseModel):
    kind: str
    value: str
    classification: str
    evidence: str


class PriorContactRequest(BaseModel):
    recipient: str
    business: Optional[str] = None
    evidence: str


class LMTestRequest(BaseModel):
    provider: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    prospect_id: Optional[str] = None


class ProspectExportRequest(BaseModel):
    quantity: Annotated[int, Field(strict=True, gt=0)] | Literal["all"]
    exclude_previous: bool = True


def _export_response(filename: str, content: bytes) -> Response:
    return Response(content, media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })


def _default_workspace_path() -> Path:
    env = os.getenv("LEADFORGE_WORKSPACE_DB", "").strip()
    if env:
        return Path(env)
    return BASE_DIR / "output" / "leadforge_workspace.db"


def _default_operational_path() -> Optional[Path]:
    env = os.getenv("LEADFORGE_OPERATIONAL_DB", "").strip()
    return Path(env) if env else None


def _default_source_path() -> Optional[Path]:
    env = os.getenv("LEADFORGE_SOURCE_DB", "").strip()
    return Path(env) if env else None


def _read_operational_snapshot(op_path: Optional[Path]) -> Dict[str, Any]:
    """Read Loop 1 operational SQLite state safely in read-only mode."""
    if not op_path:
        return {
            "configured": False,
            "error": "No operational SQLite database configured (set LEADFORGE_OPERATIONAL_DB).",
            "status": None,
            "campaigns": [],
            "history": [],
            "attempts": [],
            "quarantines": [],
            "reconciliations": [],
            "mailbox_events": [],
            "suppressions": [],
            "prior_contacts": [],
            "recent_events": [],
        }
    if not op_path.exists():
        return {
            "configured": False,
            "error": f"Operational SQLite database not found: {op_path.name}",
            "status": None,
            "campaigns": [],
            "history": [],
            "attempts": [],
            "quarantines": [],
            "reconciliations": [],
            "mailbox_events": [],
            "suppressions": [],
            "prior_contacts": [],
            "recent_events": [],
        }

    store = OperationalStore(op_path)
    try:
        with closing(op_connect(op_path, readonly=True)) as db:
            op_require_schema(db)
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

            db.execute("BEGIN")
            sched = scheduler.status(store, connection=db)
            counts = dict(db.execute("""
                SELECT 'attempts', COUNT(*) FROM attempts
                UNION ALL SELECT 'acceptances', COUNT(*) FROM acceptances
                UNION ALL SELECT 'bounces', COUNT(DISTINCT matched_message_id) FROM mailbox_events
                    WHERE event_type='DSN_FAILED' AND matched_message_id<>''
                       AND NOT EXISTS (SELECT 1 FROM quarantine
                                       WHERE id='event:' || mailbox_events.event_id AND resolution IS NULL)
                UNION ALL SELECT 'replies', COUNT(*) FROM mailbox_events
                    WHERE event_type IN ('REPLY','HUMAN_REPLY','NEGATIVE_REPLY','UNSUBSCRIBE')
                       AND matched_message_id<>''
            """).fetchall())
            campaigns = [
                dict(r)
                for r in db.execute(
                    """SELECT c.id, c.sender, c.daily_cap, c.t1_cap, c.start_minute, c.end_minute,
                              c.weekdays, c.pacing_seconds, c.max_reconcile_age,
                              (SELECT COUNT(*) FROM campaign_members cm WHERE cm.campaign=c.id) AS member_count
                       FROM campaigns c ORDER BY c.id"""
                ).fetchall()
            ]
            reconciliation = "NULL AS reconciliation" if sched["mode"] == "owner" else "reconciliation"
            launches = [
                dict(r)
                for r in db.execute(
                    f"""SELECT id, campaign, step, batch, batch_cap, daily_cap, issued_at, expires_at,
                              launch_epoch, {reconciliation}, approval, revision
                       FROM launch_authorizations ORDER BY revision DESC LIMIT 20"""
                ).fetchall()
            ]
            attempts = [
                dict(r)
                for r in db.execute(
                    """SELECT id, message_id, cohort, business, recipient, step, state, started_at, updated_at, historical
                       FROM attempts ORDER BY updated_at DESC LIMIT 50"""
                ).fetchall()
            ]
            quarantines = [
                dict(r)
                for r in db.execute(
                    "SELECT id, detail, source, resolution, resolved_revision FROM quarantine ORDER BY resolved_revision IS NOT NULL, id"
                ).fetchall()
            ]
            reconciliations = [
                dict(r)
                for r in db.execute(
                    """SELECT id, start_revision, started_at, completed_at, status, snapshot_sha256
                       FROM reconciliations ORDER BY start_revision DESC LIMIT 10"""
                ).fetchall()
            ]
            suppressions = [
                dict(r)
                for r in db.execute(
                    """SELECT id, kind, value, classification, raw_reason, source, added_utc, detail
                       FROM permanent_suppressions ORDER BY id DESC LIMIT 200"""
                ).fetchall()
            ]
            prior_contacts = [
                dict(r)
                for r in db.execute(
                    """SELECT id, business_id, recipient, domain, cohort, last_step, last_ts_utc, source
                       FROM prior_contacts ORDER BY id DESC LIMIT 200"""
                ).fetchall()
            ]
            mailbox_events = []
            if "mailbox_events" in tables:
                mailbox_events = [
                    dict(r)
                    for r in db.execute(
                        """SELECT event_id, ts_utc, event_type, business_id, recipient, matched_message_id,
                                  dsn_action, dsn_status, from_addr, subject, note
                           FROM mailbox_events ORDER BY ts_utc DESC LIMIT 200"""
                    ).fetchall()
                ]
            recent_events = [
                {
                    "revision": r["revision"],
                    "kind": r["kind"],
                    "ts": r["ts"],
                    "details": json.loads(r["details"]) if r["details"] and sched["mode"] != "owner" else {},
                }
                for r in db.execute(
                    "SELECT revision, kind, ts, details FROM operational_events ORDER BY revision DESC LIMIT 30"
                ).fetchall()
            ]
        return {
            "configured": True,
            "error": None,
            "status": sched,
            "counts": counts,
            "campaigns": campaigns,
            "history": launches,
            "attempts": attempts,
            "quarantines": quarantines,
            "reconciliations": reconciliations,
            "mailbox_events": mailbox_events,
            "suppressions": suppressions,
            "prior_contacts": prior_contacts,
            "recent_events": recent_events,
        }
    except (ValueError, sqlite3.Error, OSError) as exc:
        return {
            "configured": True,
            "error": f"Failed to read operational SQLite store: {exc}",
            "status": None,
            "campaigns": [],
            "history": [],
            "attempts": [],
            "quarantines": [],
            "reconciliations": [],
            "mailbox_events": [],
            "suppressions": [],
            "prior_contacts": [],
            "recent_events": [],
        }


def _active_mail_provider(ws: WorkspaceStore, op_path: Optional[Path]) -> Dict[str, Any]:
    """Build non-secret active provider and sender identity summary for Control Room."""
    settings = ws.get_settings()

    def _sv(key: str, default: str = "") -> str:
        item = settings.get(key)
        return str(item["value"]) if item and item.get("value") is not None else default

    smtp_host = _sv("outreach.smtp_host", "")
    imap_host = _sv("outreach.imap_host", smtp_host)
    sender_name = _sv("outreach.sender_name", "Saral Banker")
    company_name = _sv("outreach.footer_company_name", "OrvionTech")
    display_name = _sv("outreach.display_name", f"{sender_name} | {company_name}".strip(" |"))
    sender_address = _sv("outreach.sender_address", "")
    reply_to = _sv("outreach.reply_to", sender_address)
    envelope_sender = _sv("outreach.envelope_sender", sender_address)
    login = _sv("outreach.login", sender_address)

    if op_path and op_path.exists():
        try:
            with closing(op_connect(op_path, readonly=True)) as db:
                row = db.execute(
                    "SELECT details FROM operational_events WHERE revision=1 AND kind='OWNER_INITIALIZED'"
                ).fetchone()
                if row and row[0]:
                    info = json.loads(row[0])
                    if not smtp_host:
                        smtp_host = info.get("smtp_host", "")
                    if not sender_address:
                        sender_address = info.get("sender", "")
                    if not login:
                        login = info.get("login", sender_address)
        except (ValueError, sqlite3.Error, OSError):
            pass

    if not imap_host:
        imap_host = SPACEMAIL_HOST if spacemail_submission(smtp_host) else "imap.gmail.com"
    is_spacemail = spacemail_submission(smtp_host)
    cred_configured = False
    secret_env_key = "SPACEMAIL_PASSWORD" if is_spacemail else "GMAIL_APP_PASSWORD"
    env_file = BASE_DIR / ".env"
    if env_file.is_file():
        try:
            for raw_line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw_line.strip()
                if line.startswith(f"{secret_env_key}="):
                    cred_configured = bool(line.split("=", 1)[1].strip())
                    break
        except OSError:
            pass
    owner_dir = Path(os.getenv("LEADFORGE_OWNER_DIR", "~/.local/share/leadforge/spacemail")).expanduser()
    if is_spacemail and not cred_configured:
        cred_configured = (owner_dir / "smtp.secret").is_file()
        if not cred_configured:
            cred_configured = any(p.is_file() for p in owner_dir.glob("smtp-*.secret")) if owner_dir.is_dir() else False

    try:
        folder_map = json.loads(_sv("inbox.last_folder_map_json", "{}") or "{}")
    except ValueError:
        folder_map = {}

    return {
        "provider": provider_label(smtp_host),
        "smtp_host": smtp_host or "unconfigured",
        "smtp_port": int(_sv("outreach.smtp_port", "465") or 465),
        "imap_host": imap_host or "unconfigured",
        "imap_port": int(_sv("outreach.imap_port", "993") or 993),
        "security": _sv("outreach.security", "implicit_tls"),
        "sender_name": display_name,
        "sender_address": sender_address,
        "from_display": f"{display_name} <{sender_address}>" if sender_address and display_name else sender_address,
        "reply_to": reply_to,
        "envelope_sender": envelope_sender,
        "login": login,
        "credentials_configured": cred_configured,
        "auto_fallback": False,
        "quota": (
            {**SPACEMAIL_QUOTAS, "plan": _sv("outreach.provider_plan", "trial"),
             "hourly_cap": SPACEMAIL_QUOTAS["trial_hourly_cap"]
             if _sv("outreach.provider_plan", "trial") == "trial"
             else SPACEMAIL_QUOTAS["paid_hourly_cap"]}
            if is_spacemail else None
        ),
        "imap_folders": folder_map,
        "last_monitor_provider": _sv("inbox.active_provider", ""),
        "last_monitor_login": _sv("inbox.active_login", ""),
    }


def create_control_room_router(
    *,
    workspace_db: Optional[str | Path] = None,
    operational_db: Optional[str | Path] = None,
    source_db: Optional[str | Path] = None,
    lm_adapter_factory=None,
    http_client_factory=None,
) -> APIRouter:
    """Create the Control Room router with explicit injectable SQLite stores."""
    router = APIRouter(prefix="/api/control-room", tags=["control-room"])

    def _ws() -> WorkspaceStore:
        return WorkspaceStore(workspace_db or _default_workspace_path())

    def _op_path() -> Optional[Path]:
        return Path(operational_db).resolve() if operational_db else _default_operational_path()

    def _src_path() -> Optional[Path]:
        return Path(source_db).resolve() if source_db else _default_source_path()

    def _lm(ws: WorkspaceStore) -> LocalLMAdapter:
        if lm_adapter_factory is not None:
            return lm_adapter_factory(ws.get_settings())
        return LocalLMAdapter.from_settings(ws.get_settings())

    # ── 1. Overview & Health ───────────────────────────────────────────────────

    @router.get("/health")
    async def health() -> Dict[str, Any]:
        ws = _ws()
        settings = ws.get_settings()
        def _sv(k: str, d: str = "") -> str:
            return settings[k]["value"] if k in settings else d
        op = _read_operational_snapshot(_op_path())
        sched = op["status"] or {}
        return {
            "ok": True,
            "production_enabled": bool((op["status"] or {}).get("production_enabled")),
            "campaign": ws.campaign_capacity_status(),
            "discovery": {
                "last_run_utc": _sv("discovery.last_run_utc"),
                "last_status": _sv("discovery.last_status", "idle"),
                "query_cursor": int(_sv("discovery.query_cursor", "0") or 0),
                "daily_acquisition_target": int(_sv("target.daily_acquisition_target", "30") or 30),
            },
            "inbox_monitor": {
                "last_poll_utc": _sv("inbox.last_poll_utc"),
                "last_status": _sv("inbox.last_status", "idle"),
                "poll_since_date": _sv("inbox.poll_since_date"),
                "last_summary": json.loads(_sv("inbox.last_summary_json", "{}") or "{}"),
            },
            "operational": {
                "mode": sched.get("mode"),
                "stopped": sched.get("stopped", True),
                "state": sched.get("state", "unconfigured"),
                "open_quarantines": [q["id"] for q in op["quarantines"] if not q.get("resolution")],
            },
            "mail_provider": _active_mail_provider(ws, _op_path()),
        }

    @router.get("/overview")
    async def overview() -> Dict[str, Any]:
        ws = _ws()
        op = _read_operational_snapshot(_op_path())
        lm_status = _lm(ws).check_status()
        counts = ws.summary_counts()
        recent = ws.list_activity(limit=15)
        errors = ws.list_activity(limit=10, level="warning")
        sched = op["status"] or {}
        open_q = [q["id"] for q in op["quarantines"] if not q.get("resolution")]
        settings = ws.get_settings()
        def _sv(k: str, d: str = "") -> str:
            return settings[k]["value"] if k in settings else d
        return {
            "production_enabled": bool((op["status"] or {}).get("production_enabled")),
            "campaign": ws.campaign_capacity_status(),
            "mail_provider": _active_mail_provider(ws, _op_path()),
            "discovery": {
                "last_run_utc": _sv("discovery.last_run_utc"),
                "last_status": _sv("discovery.last_status", "idle"),
                "query_cursor": int(_sv("discovery.query_cursor", "0") or 0),
                "daily_acquisition_target": int(_sv("target.daily_acquisition_target", "30") or 30),
            },
            "inbox_monitor": {
                "last_poll_utc": _sv("inbox.last_poll_utc"),
                "last_status": _sv("inbox.last_status", "idle"),
                "poll_since_date": _sv("inbox.poll_since_date"),
            },
            "founder_alerts": ws.list_founder_alerts(limit=10),
            "workspace": counts,
            "operational": {
                "configured": op["configured"],
                "error": op["error"],
                "mode": sched.get("mode"),
                "state": sched.get("state", "unconfigured"),
                "reason": sched.get("reason") or op["error"],
                "stopped": sched.get("stopped", True),
                "revision": sched.get("revision"),
                "launch_epoch": sched.get("launch_epoch"),
                "daily_cap": sched.get("daily_cap"),
                "daily_used": sched.get("daily_used", 0),
                "max_daily_cap": sched.get("max_daily_cap", 30),
                "pacing_seconds": sched.get("pacing_seconds", 120),
                "window_ist": sched.get("window_ist", ["10:00", "17:00"]),
                "days": sched.get("days", ["Mon", "Tue", "Wed", "Thu", "Fri"]),
                "date_ist": sched.get("date_ist"),
                "reconciliation": sched.get("reconciliation"),
                "open_quarantines": open_q,
                "cmp34_blocking": any("CMP-34" in q.upper() for q in open_q),
                "unresolved_attempts": sched.get("unresolved_attempts", 0),
                "next_eligible_at": sched.get("next_eligible_at"),
                "batch": sched.get("batch"),
            },
            "lm": lm_status,
            "recent_activity": recent,
            "recent_errors": errors,
        }

    # ── 2. Prospects (Discovery, Evidence, Review) ─────────────────────────────

    def _exports() -> ProspectExports:
        path = _op_path()
        if not path or not path.is_file():
            raise HTTPException(status_code=409, detail="Operational SQLite store is unavailable.")
        return ProspectExports(Path(workspace_db or _default_workspace_path()), path, _src_path())

    def _run_export(operation, *args):
        try:
            return operation(*args)
        except ExportUnavailable as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (sqlite3.Error, ValueError) as exc:
            raise HTTPException(status_code=503, detail="Export storage is unavailable. Try again shortly.") from exc

    @router.get("/prospect-exports")
    def prospect_export_summary(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return _run_export(_exports().summary)

    @router.post("/prospect-exports")
    def create_prospect_export(req: ProspectExportRequest, request: Request):
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            raise HTTPException(status_code=403, detail="Open the Control Room to export prospects.")
        return _export_response(*_run_export(_exports().create, req.quantity, req.exclude_previous))

    @router.get("/prospect-exports/{batch_id}")
    def redownload_prospect_export(batch_id: str):
        result = _run_export(_exports().redownload, batch_id)
        if result is None:
            raise HTTPException(status_code=404, detail="Export batch was not found.")
        return _export_response(*result)

    @router.get("/prospects")
    async def list_prospects(
        search: str = Query(default=""),
        review_status: str = Query(default=""),
        email_category: str = Query(default=""),
        geo_status: str = Query(default=""),
        exclusion_status: str = Query(default=""),
        eligibility_status: str = Query(default=""),
        response_status: str = Query(default=""),
        project_status: str = Query(default=""),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> Dict[str, Any]:
        ws = _ws()
        items = ws.list_prospects(
            search=search,
            review_status=review_status,
            email_category=email_category,
            geo_status=geo_status,
            exclusion_status=exclusion_status,
            eligibility_status=eligibility_status,
            response_status=response_status,
            project_status=project_status,
            limit=limit,
        )
        return {"items": items, "counts": ws.summary_counts(), "campaign": ws.campaign_capacity_status()}

    @router.get("/prospects/{prospect_id}")
    async def get_prospect(prospect_id: str) -> Dict[str, Any]:
        ws = _ws()
        item = ws.get_prospect(prospect_id)
        if not item:
            raise HTTPException(status_code=404, detail="Prospect not found")
        item["compact_evidence"] = extract_business_evidence(item)
        return item

    @router.post("/prospects/{prospect_id}/review")
    async def review_prospect(prospect_id: str, req: ProspectReviewRequest) -> Dict[str, Any]:
        ws = _ws()
        try:
            updated = ws.set_prospect_review(prospect_id, req.review_status, req.note)
            return {"prospect": updated, "authorizes_sending": False}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/prospects/{prospect_id}/eligibility")
    async def update_prospect_eligibility(prospect_id: str, req: ProspectEligibilityRequest) -> Dict[str, Any]:
        ws = _ws()
        try:
            updated = ws.set_prospect_eligibility(
                prospect_id,
                req.eligibility_status,
                basis=req.basis,
                evidence=req.evidence,
            )
            return {"prospect": updated, "authorizes_sending": False}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/prospects/{prospect_id}/project")
    async def update_prospect_project(prospect_id: str, req: ProspectProjectRequest) -> Dict[str, Any]:
        ws = _ws()
        try:
            updated = ws.set_prospect_project(
                prospect_id,
                project_status=req.project_status,
                scope_note=req.scope_note,
                domain_hosting_agreed=req.domain_hosting_agreed,
                testimonial_status=req.testimonial_status,
                case_study_status=req.case_study_status,
                portfolio_approved=req.portfolio_approved,
            )
            return {"prospect": updated, "campaign": ws.campaign_capacity_status(), "authorizes_sending": False}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/prospects/qualify-official")
    async def qualify_official_prospects(req: OfficialCandidatesRequest) -> Dict[str, Any]:
        ws = _ws()
        client = http_client_factory() if http_client_factory is not None else None
        result = await run_official_site_pipeline(
            ws,
            req.candidates,
            enrich_websites=req.enrich_websites,
            check_mx=req.check_mx,
            operational_db=_op_path(),
            source_db=_src_path(),
            http_client=client,
        )
        return {**result, "authorizes_sending": False}

    @router.post("/prospects/import-existing")
    async def import_existing(req: ImportExistingRequest) -> Dict[str, Any]:
        ws = _ws()
        target_src = Path(req.source_db).resolve() if req.source_db else _src_path()
        if not target_src or not target_src.exists():
            raise HTTPException(
                status_code=400,
                detail="No existing discovery SQLite DB configured or found.",
            )
        try:
            result = ws.import_from_existing_db(
                target_src,
                operational_db=_op_path(),
                limit=max(1, min(req.limit, 1000)),
            )
            return {**result, "authorizes_sending": False}
        except (ValueError, sqlite3.Error, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/prospects/discover")
    async def discover_prospects(req: DiscoverRequest) -> Dict[str, Any]:
        ws = _ws()
        client = http_client_factory() if http_client_factory is not None else None
        result = await run_discovery_pipeline(
            ws,
            city=req.city,
            category=req.category,
            limit=max(1, min(req.limit, 50)),
            enrich_websites=req.enrich_websites,
            check_mx=req.check_mx,
            operational_db=_op_path(),
            source_db=_src_path(),
            http_client=client,
        )
        return {**result, "authorizes_sending": False}

    @router.post("/prospects/find-owner-phones")
    async def find_owner_phones(req: OwnerPhoneLookupRequest) -> Dict[str, Any]:
        industry = " ".join(req.industry.split())
        if not any(char.isalnum() for char in industry):
            raise HTTPException(status_code=422, detail="Enter an industry name.")
        async with AsyncExitStack() as stack:
            client = await stack.enter_async_context(http_client_factory()) if http_client_factory else None
            return await find_industry_owner_phones(
                _ws(), industry, req.count, operational_db=_op_path(), source_db=_src_path(), client=client,
            )

    @router.post("/prospects/{prospect_id}/enrich")
    async def enrich_prospect(prospect_id: str, check_mx: bool = Query(default=False)) -> Dict[str, Any]:
        ws = _ws()
        item = ws.get_prospect(prospect_id)
        if not item:
            raise HTTPException(status_code=404, detail="Prospect not found")
        if not item.get("website_url"):
            raise HTTPException(status_code=400, detail="Prospect has no standalone website URL to enrich")
        client = http_client_factory() if http_client_factory is not None else None
        enr = await enrich_official_website(item["website_url"], check_mx=check_mx, client=client)
        from leadforge.pipeline.discovery import qualify_and_stage_prospect
        exclusions = load_exclusions(operational_db=_op_path(), source_db=_src_path())
        existing_keys = ws.find_existing_keys()
        # Allow enriching this exact existing record without marking it a duplicate
        existing_keys["business_ids"].discard(item["business_id"])
        existing_keys["normalized_names"].discard(item["normalized_name"])
        existing_keys["domains"].discard(item["website_domain"])
        if item["canonical_phone"]:
            existing_keys["phones"].discard(item["canonical_phone"])
        if item["contact_email"]:
            existing_keys["emails"].discard(item["contact_email"])
        raw = {
            **item,
            "evidence_snippet": "",
        }
        updated, _ = qualify_and_stage_prospect(
            ws, raw, exclusions=exclusions, existing_keys=existing_keys, enrichment=enr
        )
        ws.log_activity("enrichment", f"Enriched website for {item['name']}: {enr['status']}")
        return {"enrichment": enr, "prospect": updated, "authorizes_sending": False}

    # ── 3. Email Studio (Templates, LM Adapter, Drafts) ────────────────────────

    @router.get("/templates")
    async def list_templates() -> Dict[str, Any]:
        ws = _ws()
        items = ws.list_templates()
        for t in items:
            t["validation"] = validate_template(t["subject_template"], t["body_template"])
        return {
            "items": items,
            "allowed_placeholders": sorted(ALLOWED_PLACEHOLDERS),
            "outreach_template": {
                "id": FIRST_TOUCH_TEMPLATE_ID,
                "name": "First-touch outreach",
                "subject_template": ws.get_setting(FIRST_TOUCH_SUBJECT_KEY),
                "body_template": render_first_touch("[First Name]"),
            },
        }

    @router.get("/templates/first-touch/preview")
    async def preview_first_touch(prospect_id: str = Query(min_length=1)) -> Dict[str, Any]:
        ws = _ws()
        prospect = ws.get_prospect(prospect_id)
        if not prospect:
            raise HTTPException(status_code=404, detail="Prospect not found")
        recipient = prospect["contact_email"]
        if not recipient:
            raise HTTPException(status_code=409, detail="This prospect has no recipient email")
        first_name = ws.get_contact_first_name(prospect["business_id"], recipient)
        return {"subject": ws.get_setting(FIRST_TOUCH_SUBJECT_KEY), "body": render_first_touch(first_name)}

    @router.put("/templates/first-touch/subject")
    async def save_first_touch_subject(req: FirstTouchSubjectRequest) -> Dict[str, Any]:
        try:
            saved = _ws().set_setting(FIRST_TOUCH_SUBJECT_KEY, req.subject)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"subject": saved["value"], "authorizes_sending": False}

    @router.put("/templates/{template_id}")
    async def save_template(template_id: str, req: TemplateUpdateRequest) -> Dict[str, Any]:
        if template_id.strip() == FIRST_TOUCH_TEMPLATE_ID:
            raise HTTPException(status_code=409, detail="First-touch outreach is a built-in template")
        ws = _ws()
        check = validate_template(req.subject_template, req.body_template)
        if not check["valid"]:
            raise HTTPException(status_code=400, detail="; ".join(check["errors"]))
        try:
            saved = ws.upsert_template(
                template_id=template_id,
                name=req.name,
                category=req.category,
                subject_template=req.subject_template,
                body_template=req.body_template,
                description=req.description,
            )
            saved["validation"] = check
            return {"template": saved, "authorizes_sending": False}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.get("/lm/status")
    async def lm_status() -> Dict[str, Any]:
        ws = _ws()
        return _lm(ws).check_status()

    @router.post("/lm/test")
    async def lm_test(req: LMTestRequest) -> Dict[str, Any]:
        ws = _ws()
        settings = ws.get_settings()
        if lm_adapter_factory is not None:
            adapter = lm_adapter_factory(settings)
        else:
            adapter = LocalLMAdapter(
                provider=req.provider or (settings.get("lm.provider") or {}).get("value", "ollama"),
                base_url=req.base_url or (settings.get("lm.base_url") or {}).get("value", "http://127.0.0.1:11434"),
                model=req.model or (settings.get("lm.model") or {}).get("value", "qwen2.5:3b"),
            )
        prospect = ws.get_prospect(req.prospect_id) if req.prospect_id else {
            "name": "Apex Engineering Works",
            "city": "Ahmedabad",
            "area": "Vatva GIDC",
            "category": "Industrial Valves",
            "has_website": True,
            "website_domain": "apexvalves.example",
            "products": ["Ball valves", "Gate valves"],
            "evidence": [
                {
                    "kind": "website_observation",
                    "source_url": "https://apexvalves.example",
                    "snippet": "Manufacturer of industrial ball valves and gate valves in Vatva GIDC, Ahmedabad.",
                    "evidence_ref": "fixture:sample",
                }
            ],
        }
        if not prospect:
            raise HTTPException(status_code=404, detail="Prospect not found")
        evidence = extract_business_evidence(prospect)
        return {"evidence": evidence, "result": adapter.generate_observation(evidence)}

    @router.get("/drafts")
    async def list_drafts(status: str = Query(default="")) -> Dict[str, Any]:
        ws = _ws()
        return {"items": ws.list_drafts(status=status), "counts": ws.summary_counts()}

    @router.post("/drafts/generate")
    async def generate_draft_route(req: GenerateDraftRequest) -> Dict[str, Any]:
        ws = _ws()
        prospect = ws.get_prospect(req.prospect_id)
        if not prospect:
            raise HTTPException(status_code=404, detail="Prospect not found")
        if prospect["review_status"] != "APPROVED_FOR_DRAFT" or prospect["exclusion_status"] != "clear":
            raise HTTPException(status_code=409, detail="Approve an eligible prospect before drafting")
        template = ws.get_template(req.template_id)
        if not template:
            raise HTTPException(status_code=404, detail=f"Template '{req.template_id}' not found")
        exclusions = load_exclusions(operational_db=_op_path(), source_db=_src_path())
        draft_data = generate_draft(
            prospect=prospect,
            template=template,
            settings=ws.get_settings(),
            lm_adapter=_lm(ws),
            use_lm=req.use_lm,
            exclusions=exclusions,
        )
        saved = ws.save_draft(
            business_id=draft_data["business_id"],
            recipient_email=draft_data["recipient_email"],
            subject=draft_data["subject"],
            body=draft_data["body"],
            template_id=draft_data["template_id"],
            opening_line=draft_data["opening_line"],
            product_focus=draft_data["product_focus"],
            generation_mode=draft_data["generation_mode"],
            lm_status=draft_data["lm_status"],
            lm_error=draft_data["lm_error"],
            manual_edited=False,
            validation=draft_data["validation"],
            evidence=draft_data["evidence"],
        )
        ws.log_activity(
            "draft",
            f"Generated draft {saved['id']} ({saved['generation_mode']}, valid={saved['validation_valid']})",
            level="warning" if draft_data["lm_error"] else "info",
            details={"lm_status": draft_data["lm_status"], "lm_error": draft_data["lm_error"]},
        )
        return {"draft": saved, "authorizes_sending": False}

    @router.put("/drafts/{draft_id}")
    async def edit_draft(draft_id: str, req: UpdateDraftRequest) -> Dict[str, Any]:
        ws = _ws()
        existing = ws.get_draft(draft_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Draft not found")
        exclusions = load_exclusions(operational_db=_op_path(), source_db=_src_path())
        recipient = req.recipient_email if req.recipient_email is not None else existing["recipient_email"]
        opening = req.opening_line if req.opening_line is not None else existing["opening_line"]
        focus = req.product_focus if req.product_focus is not None else existing["product_focus"]
        validation = validate_draft(
            recipient_email=recipient,
            subject=req.subject,
            body=req.body,
            evidence=existing["evidence"],
            opening_line=opening,
            exclusions=exclusions,
            business_id=existing["business_id"],
        )
        try:
            saved = ws.save_draft(
                draft_id=draft_id,
                business_id=existing["business_id"],
                recipient_email=recipient,
                subject=req.subject.strip(),
                body=req.body.strip(),
                template_id=existing["template_id"],
                opening_line=opening,
                product_focus=focus,
                generation_mode="manual",
                lm_status=existing["lm_status"],
                lm_error=existing["lm_error"],
                manual_edited=True,
                validation=validation,
                evidence=existing["evidence"],
            )
            ws.log_activity("draft_edit", f"Manually edited draft {draft_id} (valid={validation['valid']})")
            return {"draft": saved, "authorizes_sending": False}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/drafts/{draft_id}/review")
    async def review_draft(draft_id: str, req: DraftReviewRequest) -> Dict[str, Any]:
        ws = _ws()
        existing = ws.get_draft(draft_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Draft not found")
        # Re-validate against latest operational suppressions/prior-contacts before approval
        if req.status == "APPROVED":
            exclusions = load_exclusions(operational_db=_op_path(), source_db=_src_path())
            val = validate_draft(
                recipient_email=existing["recipient_email"],
                subject=existing["subject"],
                body=existing["body"],
                evidence=existing["evidence"],
                opening_line=existing["opening_line"],
                exclusions=exclusions,
                business_id=existing["business_id"],
            )
            if not val["valid"]:
                ws.save_draft(
                    draft_id=draft_id,
                    business_id=existing["business_id"],
                    recipient_email=existing["recipient_email"],
                    subject=existing["subject"],
                    body=existing["body"],
                    template_id=existing["template_id"],
                    opening_line=existing["opening_line"],
                    product_focus=existing["product_focus"],
                    generation_mode=existing["generation_mode"],
                    lm_status=existing["lm_status"],
                    lm_error=existing["lm_error"],
                    manual_edited=existing["manual_edited"],
                    validation=val,
                    evidence=existing["evidence"],
                )
                raise HTTPException(status_code=400, detail="; ".join(val["errors"]))
        try:
            updated = ws.set_draft_status(draft_id, req.status, req.note)
            return {"draft": updated, "authorizes_sending": False}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # ── 4. Outreach (Loop 1 Operational SQLite Integration) ────────────────────

    @router.get("/outreach/status")
    async def outreach_status() -> Dict[str, Any]:
        op = _read_operational_snapshot(_op_path())
        ws = _ws()
        prospect_map = {p["business_id"]: p for p in ws.list_prospects(limit=500)}
        approved_drafts = [
            {
                "id": d["id"],
                "business_id": d["business_id"],
                "recipient_email": d["recipient_email"],
                "subject": d["subject"],
                "generation_mode": d["generation_mode"],
                "eligibility_status": prospect_map.get(d["business_id"], {}).get("eligibility_status", "held_provider_policy"),
                "eligibility_basis": prospect_map.get(d["business_id"], {}).get("eligibility_basis", ""),
                "updated_at_utc": d["updated_at_utc"],
            }
            for d in ws.list_drafts(status="APPROVED")
            if d.get("sent_at") is None
        ]
        return {
            **op,
            "production_enabled": bool((op["status"] or {}).get("production_enabled")),
            "campaign": ws.campaign_capacity_status(),
            "approved_drafts": approved_drafts,
        }

    @router.post("/outreach/prepare-batch")
    async def prepare_batch(req: PrepareBatchRequest) -> Dict[str, Any]:
        op_path = _op_path()
        if not op_path or not op_path.exists():
            raise HTTPException(status_code=400, detail="Operational SQLite store is not configured")
        ws = _ws()
        capacity = ws.campaign_capacity_status()
        if capacity["intake_paused"]:
            raise HTTPException(
                status_code=409,
                detail=f"Campaign intake paused: {capacity['occupied_slots']}/{capacity['capacity_max']} free project slots filled.",
            )
        if req.require_eligible:
            prospect_map = {p["business_id"]: p for p in ws.list_prospects(limit=500)}
            for draft_id in req.draft_ids:
                draft = ws.get_draft(draft_id)
                if not draft:
                    raise HTTPException(status_code=404, detail=f"Draft '{draft_id}' not found")
                prospect = prospect_map.get(draft["business_id"], {})
                if prospect.get("eligibility_status") not in {"eligible_permission", "eligible_self_test"} or not prospect.get("eligibility_evidence"):
                    raise HTTPException(
                        status_code=409,
                        detail=f"Draft '{draft_id}' ({draft['recipient_email']}) is held under provider policy and lacks documented recipient permission.",
                    )
        store = OperationalStore(op_path)
        launch_id = (req.launch or f"review-{uuid4().hex[:8]}").strip()
        try:
            raw_artifact = scheduler.prepare(
                store,
                draft_db=ws.path,
                draft_ids=req.draft_ids,
                campaign=req.campaign,
                launch=launch_id,
                daily_cap=req.daily_cap,
                send_date=req.send_date,
            )
            artifact_sha = op_digest(raw_artifact)
            parsed = op_decode(raw_artifact)
            ws.log_activity(
                "batch_prepare",
                f"Prepared reviewed batch '{launch_id}' ({len(parsed['messages'])} messages, sha256={artifact_sha[:12]}…) — NOT authorized to send",
            )
            return {
                "launch": launch_id,
                "campaign": req.campaign,
                "reviewed_sha256": artifact_sha,
                "message_count": len(parsed["messages"]),
                "artifact": raw_artifact.decode("utf-8"),
                "messages": [
                    {
                        "draft_ref": m["draft_ref"],
                        "message_id": m["identity"]["id"],
                        "business": m["identity"]["business"],
                        "recipient": m["identity"]["recipient"],
                        "subject": m["identity"]["subject"],
                    }
                    for m in parsed["messages"]
                ],
                "authorizes_sending": False,
                "production_enabled": False,
            }
        except (Denied, ValueError, sqlite3.Error, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/outreach/stop")
    async def outreach_stop(req: StopResumeRequest) -> Dict[str, Any]:
        op_path = _op_path()
        if not op_path or not op_path.exists():
            raise HTTPException(status_code=400, detail="Operational SQLite store is not configured")
        store = OperationalStore(op_path)
        try:
            store.set_stop(True, decision=req.decision)
            _ws().log_activity("stop", f"STOP engaged: {req.decision}", level="warning")
            return {"status": scheduler.status(store), "production_enabled": False}
        except (Denied, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.post("/outreach/resume")
    async def outreach_resume(req: StopResumeRequest) -> Dict[str, Any]:
        op_path = _op_path()
        if not op_path or not op_path.exists():
            raise HTTPException(status_code=400, detail="Operational SQLite store is not configured")
        store = OperationalStore(op_path)
        try:
            if store.status()["mode"] == "owner":
                raise Denied("Resume owner outreach from the local CLI")
            store.set_stop(False, decision=req.decision)
            _ws().log_activity("resume", f"Sandbox resumed (still requires fresh reviewed launch): {req.decision}")
            return {"status": scheduler.status(store), "production_enabled": False}
        except (Denied, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    # ── 5. Inbox (Replies, Bounces, Opt-outs, Opportunities) ───────────────────

    @router.get("/inbox")
    async def inbox() -> Dict[str, Any]:
        op = _read_operational_snapshot(_op_path())
        events = op["mailbox_events"]
        replies = [e for e in events if e["event_type"] in {"REPLY", "HUMAN_REPLY", "NEGATIVE_REPLY", "UNSUBSCRIBE"}]
        bounces = [e for e in events if e["event_type"] == "DSN_FAILED"]
        opt_outs = [e for e in events if "UNSUB" in str(e.get("event_type") or "").upper() or "OPT" in str(e.get("event_type") or "").upper()]
        opportunities = [
            e for e in events
            if "POSITIVE" in str(e.get("event_type") or "").upper() or "OPPORTUNITY" in str(e.get("event_type") or "").upper()
        ]
        ws = _ws()
        return {
            "configured": op["configured"],
            "error": op["error"],
            "mode": (op["status"] or {}).get("mode"),
            "counts": op.get("counts"),
            "campaign": ws.campaign_capacity_status(),
            "founder_alerts": ws.list_founder_alerts(limit=20),
            "replies": replies,
            "bounces": bounces,
            "opt_outs": opt_outs,
            "opportunities": opportunities,
            "all_events": events,
            "suppressions": op["suppressions"],
            "prior_contacts": op["prior_contacts"],
            "quarantines": op["quarantines"],
            "reconciliations": op["reconciliations"],
            "draft_opportunities": ws.list_drafts(status="APPROVED", limit=50),
            "suppression_classifications": sorted(PERMANENT),
        }

    @router.post("/inbox/classify-response")
    async def classify_response(req: ClassifyResponseRequest) -> Dict[str, Any]:
        ws = _ws()
        op_path = _op_path()
        op_store = OperationalStore(op_path) if op_path and op_path.exists() else None
        result = apply_response_event(
            ws,
            sender_email=req.sender_email,
            subject=req.subject,
            body=req.body,
            is_dsn=req.is_dsn,
            operational_store=op_store,
            evidence_ref=req.evidence_ref,
        )
        return result

    @router.post("/inbox/suppress")
    async def add_suppression(req: SuppressRequest) -> Dict[str, Any]:
        op_path = _op_path()
        if not op_path or not op_path.exists():
            raise HTTPException(status_code=400, detail="Operational SQLite store is not configured")
        if req.kind not in {"email", "domain"} or req.classification not in PERMANENT:
            raise HTTPException(status_code=400, detail="Invalid suppression kind or classification")
        store = OperationalStore(op_path)
        try:
            store.suppress(req.kind, req.value.strip().lower(), req.classification, evidence=req.evidence)
            _ws().log_activity("suppression", f"Recorded permanent suppression {req.kind}:{req.value} ({req.classification})")
            return {"status": scheduler.status(store)}
        except (Denied, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.post("/inbox/prior-contact")
    async def add_prior_contact(req: PriorContactRequest) -> Dict[str, Any]:
        op_path = _op_path()
        if not op_path or not op_path.exists():
            raise HTTPException(status_code=400, detail="Operational SQLite store is not configured")
        store = OperationalStore(op_path)
        try:
            store.exclude_prior_contact(req.recipient.strip().lower(), evidence=req.evidence, business=req.business)
            _ws().log_activity("prior_contact", f"Recorded prior-contact exclusion for {req.recipient}")
            return {"status": scheduler.status(store)}
        except (Denied, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.post("/manual-queue")
    async def manual_queue(req: ManualQueueRequest) -> Dict[str, Any]:
        """Return approved, non-excluded drafts ready for manual copy-paste (never sends email)."""
        ws = _ws()
        requested = max(1, min(int(req.count or 1), 30))
        excluded_ids = set(req.exclude_draft_ids or [])
        prospect_map = {p["business_id"]: p for p in ws.list_prospects(limit=1000)}
        candidates = ws.list_drafts(status="APPROVED", limit=1000)
        # Oldest first so the operator works cleanly through the queue.
        candidates.sort(key=lambda d: (d.get("created_at_utc") or "", d.get("id") or ""))
        items: List[Dict[str, Any]] = []
        total_available = 0
        for d in candidates:
            if d.get("sent_at") is not None:
                continue
            prospect = prospect_map.get(d["business_id"], {})
            if prospect.get("exclusion_status") in {"suppressed", "prior_contact"}:
                continue
            if prospect.get("eligibility_status") == "excluded":
                continue
            if not d.get("validation_valid"):
                continue
            total_available += 1
            if d["id"] in excluded_ids or len(items) >= requested:
                continue
            items.append({
                "draft_id": d["id"],
                "business_id": d["business_id"],
                "company_name": prospect.get("name") or d["business_id"],
                "area": prospect.get("area") or "",
                "city": prospect.get("city") or "",
                "category": prospect.get("category") or "",
                "website_url": prospect.get("website_url") or "",
                "recipient_email": d["recipient_email"],
                "subject": d["subject"],
                "body": d["body"],
            })
        return {
            "requested": requested,
            "returned": len(items),
            "total_available": total_available,
            "items": items,
            "authorizes_sending": False,
        }

    # ── 6. Settings (Non-secret only) ──────────────────────────────────────────

    @router.get("/settings")
    async def get_settings() -> Dict[str, Any]:
        ws = _ws()
        op_path = _op_path()
        src_path = _src_path()
        return {
            "settings": ws.get_settings(),
            "mail_provider": _active_mail_provider(ws, op_path),
            "runtime": {
                "workspace_db": ws.path.name,
                "operational_db": op_path.name if op_path else None,
                "operational_configured": bool(op_path and op_path.exists()),
                "source_db": src_path.name if src_path else None,
                "source_configured": bool(src_path and src_path.exists()),
                "production_enabled": False,
                "credentials_exposed": False,
            },
        }

    @router.put("/settings/{key}")
    async def update_setting(key: str, req: SettingUpdateRequest) -> Dict[str, Any]:
        if is_secret_setting_key(key):
            raise HTTPException(status_code=400, detail=f"Secret setting key '{key}' is prohibited in Control Room settings")
        ws = _ws()
        try:
            saved = ws.set_setting(key, req.value)
            ws.log_activity("settings", f"Updated non-secret setting '{key}'")
            return saved
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    return router
