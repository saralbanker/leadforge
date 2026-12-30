"""SQLite workspace store for Control Room prospects, evidence, templates, drafts and settings.

Kept intentionally separate from Loop 1's OperationalStore (schema v2) so that:
- Loop 1 operational authority (STOP, caps, reconciliations, reviewed batches) stays unchanged.
- `leadforge.operational.scheduler.prepare()` can open this DB read-only and read
  `opportunities` and `email_drafts` natively.
- Template edits, prospect approvals, or draft approvals NEVER implicitly authorize sending.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Dict, Iterable, List, Optional
from uuid import uuid4

from leadforge.normalizer import canonical_phone, normalize_domain, normalize_email, normalize_phone
from leadforge.outreach.cleaning import clean_company_name
from leadforge.pipeline.first_touch import FIRST_TOUCH_SUBJECT_KEY, contact_first_name, has_contact_names

SECRET_KEY_PATTERN = re.compile(
    r"(^smtp\.|password|passwd|secret|token|api[_-]?key|credential|oauth|bearer|private[_-]?key)",
    re.IGNORECASE,
)

DEFAULT_OPT_OUT_TEXT = "If you'd prefer not to receive further emails, please let me know."

DEFAULT_TEMPLATES: List[Dict[str, str]] = [
    {
        "id": "orvion-website-t1",
        "name": "OrvionTech Free Website Redesign — Portfolio Offer",
        "category": "free_website_development",
        "subject_template": "A thought about {{company_name}}'s website",
        "body_template": (
            "Hi,\n\n"
            "Your {{product_category}} reflects the engineering behind your business.\n\n"
            "I'm building my portfolio at OrvionTech and would like to offer you a free website redesign, "
            "with no payment or obligation.\n\n"
            "Would you be interested?\n\n"
            "Regards,\n"
            "{{sender_name}}\n"
            "{{sender_company}}\n"
            "www.orviontech.xyz\n\n"
            "{{opt_out_line}}"
        ),
        "description": "Short, genuine free website redesign offer for portfolio building with no payment or testimonial obligation.",
    },
    {
        "id": "orvion-no-website-t1",
        "name": "OrvionTech Free New Website — Portfolio Offer",
        "category": "free_website_development_no_website",
        "subject_template": "A thought about {{company_name}}'s website",
        "body_template": (
            "Hi,\n\n"
            "Your {{product_category}} reflects the engineering behind your business.\n\n"
            "I'm building my portfolio at OrvionTech and would like to offer you a free website, "
            "with no payment or obligation.\n\n"
            "Would you be interested?\n\n"
            "Regards,\n"
            "{{sender_name}}\n"
            "{{sender_company}}\n"
            "www.orviontech.xyz\n\n"
            "{{opt_out_line}}"
        ),
        "description": "Short, genuine free website offer for manufacturers without a standalone website.",
    },
]

DEFAULT_SETTINGS: Dict[str, Dict[str, str]] = {
    "campaign.objective": {
        "value": "PORTFOLIO_AND_REPUTATION",
        "description": "Current business objective for OrvionTech outreach.",
    },
    "campaign.offer": {
        "value": "FREE_WEBSITE_DEVELOPMENT",
        "description": "Genuine free website design and development offer (no payment or mandatory testimonial).",
    },
    "campaign.target_audience": {
        "value": "Established industrial manufacturers and SMEs in Ahmedabad and surrounding industrial areas",
        "description": "Target audience for portfolio-building projects.",
    },
    "campaign.primary_conversion": {
        "value": "Business expresses interest in receiving a free website project",
        "description": "Primary conversion outcome. Testimonials and case studies remain strictly voluntary.",
    },
    "campaign.project_capacity_min": {
        "value": "3",
        "description": "Minimum initial target for completed free website projects.",
    },
    "campaign.project_capacity_max": {
        "value": "5",
        "description": "Maximum active/completed free website projects before campaign intake pauses automatically.",
    },
    "campaign.eligibility_policy": {
        "value": "permission_required_under_provider_policy",
        "description": "Free offers are not automatically exempt from provider restrictions on unsolicited promotional mail.",
    },
    "target.city": {
        "value": "Ahmedabad",
        "description": "Primary target city for business discovery.",
    },
    "target.pin_prefixes": {
        "value": "380,382",
        "description": "Comma-separated PIN prefixes accepted as Ahmedabad area.",
    },
    "target.categories": {
        "value": "Industrial Boilers,Industrial Valves,CNC Machining & Precision Components,Chemical Manufacturers,Fabrication Works,Plastic Manufacturers",
        "description": "Comma-separated target manufacturing categories for permitted public-search discovery.",
    },
    "target.daily_acquisition_target": {
        "value": "30",
        "description": "Target newly qualified prospects per working day (acquisition only; not sending authorization).",
    },
    "target.allow_indiamart_scraping": {
        "value": "false",
        "description": "Keep false unless written permission is obtained from IndiaMART.",
    },
    "discovery.query_cursor": {
        "value": "0",
        "description": "Persistent rotation cursor across permitted public-search cluster/category queries.",
    },
    "discovery.last_run_utc": {
        "value": "",
        "description": "Timestamp of the most recent autonomous discovery cycle.",
    },
    "discovery.last_status": {
        "value": "idle",
        "description": "Outcome status of the most recent autonomous discovery cycle.",
    },
    "inbox.poll_since_date": {
        "value": "",
        "description": "IST start date bounding continuous read-only inbox monitoring to current-campaign traffic.",
    },
    "inbox.last_poll_utc": {
        "value": "",
        "description": "Timestamp of the most recent inbox monitor poll.",
    },
    "inbox.last_status": {
        "value": "idle",
        "description": "Outcome status of the most recent inbox monitor poll.",
    },
    "inbox.last_summary_json": {
        "value": "{}",
        "description": "Sanitized JSON counts from the most recent inbox monitor poll.",
    },
    "target.include_uncertain_geo": {
        "value": "true",
        "description": "Stage uncertain Ahmedabad geography records for manual review.",
    },
    "policy.retain_freemail_for_review": {
        "value": "true",
        "description": "Retain publicly verified freemail contacts for individual review instead of discarding.",
    },
    "policy.default_daily_cap": {
        "value": "5",
        "description": "Initial maximum daily authorized attempts (configurable ceiling up to 30 in Loop 1).",
    },
    "lm.enabled": {
        "value": "true",
        "description": "Enable optional local LM factual extraction (never fabricates or rewrites full email).",
    },
    "lm.provider": {
        "value": "openai_compat",
        "description": "Local LM adapter mode: 'openai_compat' (llama-server) or 'ollama'.",
    },
    "lm.base_url": {
        "value": "http://127.0.0.1:18094",
        "description": "Loopback/local endpoint URL for the persistent LM runtime.",
    },
    "lm.model": {
        "value": "qwen3-4b-q4-k-m",
        "description": "Downloaded local Qwen3-4B Q4_K_M model identifier.",
    },
    "lm.timeout_seconds": {
        "value": "55",
        "description": "HTTP timeout in seconds for local LM calls.",
    },
    "lm.temperature": {
        "value": "0.0",
        "description": "Sampling temperature for factual extraction.",
    },
    "outreach.sender_name": {
        "value": "Saral Banker",
        "description": "Sender name placed in email sign-off.",
    },
    "outreach.sender_address": {
        "value": "hello@orviontech.xyz",
        "description": "Preserved From address for authorized dispatch.",
    },
    "outreach.reply_to": {
        "value": "hello@orviontech.xyz",
        "description": "Preserved Reply-To address for authorized dispatch.",
    },
    "outreach.alias_verified": {
        "value": "false",
        "description": "Set to true only after an authorized diagnostic confirms live alias acceptance and routing.",
    },
    "outreach.footer_company_name": {
        "value": "OrvionTech",
        "description": "Company identity shown in email sign-off.",
    },
    "outreach.footer_postal_address": {
        "value": "",
        "description": "Optional verified business mailing address if required by the selected provider (home number kept private).",
    },
    "outreach.footer_opt_out_text": {
        "value": DEFAULT_OPT_OUT_TEXT,
        "description": "Required opt-out wording included in every outbound draft.",
    },
}

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS prospects (
    id TEXT PRIMARY KEY,
    business_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    area TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    geo_status TEXT NOT NULL DEFAULT 'ahmedabad_uncertain'
        CHECK(geo_status IN ('ahmedabad_confirmed', 'ahmedabad_uncertain', 'outside_ahmedabad')),
    phone TEXT NOT NULL DEFAULT '',
    canonical_phone TEXT NOT NULL DEFAULT '',
    website_url TEXT NOT NULL DEFAULT '',
    website_domain TEXT NOT NULL DEFAULT '',
    has_website INTEGER NOT NULL DEFAULT 0,
    indiamart_url TEXT NOT NULL DEFAULT '',
    contact_email TEXT NOT NULL DEFAULT '',
    email_category TEXT NOT NULL DEFAULT 'missing'
        CHECK(email_category IN ('corporate', 'freemail', 'missing')),
    freemail_provider TEXT NOT NULL DEFAULT '',
    email_review_required INTEGER NOT NULL DEFAULT 0,
    domain_mx_status TEXT NOT NULL DEFAULT 'DOMAIN_MX_NOT_CHECKED',
    mx_records_json TEXT NOT NULL DEFAULT '[]',
    mailbox_status TEXT NOT NULL DEFAULT 'MAILBOX_DELIVERABILITY_UNKNOWN',
    role_category TEXT NOT NULL DEFAULT '',
    products_json TEXT NOT NULL DEFAULT '[]',
    source_provider TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT '',
    discovered_at_utc TEXT NOT NULL DEFAULT '',
    extractor_version TEXT NOT NULL DEFAULT 'leadforge-loop2-v1',
    exclusion_status TEXT NOT NULL DEFAULT 'clear'
        CHECK(exclusion_status IN ('clear', 'suppressed', 'prior_contact', 'duplicate')),
    exclusion_reason TEXT NOT NULL DEFAULT '',
    review_status TEXT NOT NULL DEFAULT 'PENDING_REVIEW'
        CHECK(review_status IN ('PENDING_REVIEW', 'APPROVED_FOR_DRAFT', 'HELD', 'EXCLUDED')),
    review_note TEXT NOT NULL DEFAULT '',
    eligibility_status TEXT NOT NULL DEFAULT 'held_provider_policy'
        CHECK(eligibility_status IN ('eligible_permission', 'eligible_self_test', 'held_provider_policy', 'excluded')),
    eligibility_basis TEXT NOT NULL DEFAULT 'Published contact does not establish recipient permission under provider policy',
    eligibility_evidence TEXT NOT NULL DEFAULT '',
    eligibility_checked_at_utc TEXT NOT NULL DEFAULT '',
    response_status TEXT NOT NULL DEFAULT 'none'
        CHECK(response_status IN ('none', 'INTERESTED_FREE_WEBSITE', 'INFO_REQUEST', 'NOT_INTERESTED', 'OPT_OUT', 'DELIVERY_FAILURE', 'UNRELATED_OR_UNCERTAIN')),
    last_response_at_utc TEXT NOT NULL DEFAULT '',
    last_response_summary TEXT NOT NULL DEFAULT '',
    project_status TEXT NOT NULL DEFAULT 'none'
        CHECK(project_status IN ('none', 'scoped', 'active', 'completed', 'declined', 'cancelled')),
    project_scope_note TEXT NOT NULL DEFAULT '',
    domain_hosting_agreed INTEGER NOT NULL DEFAULT 0,
    testimonial_status TEXT NOT NULL DEFAULT 'none'
        CHECK(testimonial_status IN ('none', 'voluntary_approved', 'declined')),
    case_study_status TEXT NOT NULL DEFAULT 'none'
        CHECK(case_study_status IN ('none', 'voluntary_approved', 'declined')),
    portfolio_approved INTEGER NOT NULL DEFAULT 0,
    enriched_at_utc TEXT NOT NULL DEFAULT '',
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_prospects_norm_name ON prospects(normalized_name);
CREATE INDEX IF NOT EXISTS idx_prospects_domain ON prospects(website_domain);
CREATE INDEX IF NOT EXISTS idx_prospects_email ON prospects(contact_email);
CREATE INDEX IF NOT EXISTS idx_prospects_review ON prospects(review_status);

CREATE TABLE IF NOT EXISTS prospect_evidence (
    id TEXT PRIMARY KEY,
    prospect_id TEXT NOT NULL REFERENCES prospects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    source_provider TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    snippet TEXT NOT NULL DEFAULT '',
    evidence_ref TEXT NOT NULL,
    observed_at_utc TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_evidence_prospect ON prospect_evidence(prospect_id);

CREATE TABLE IF NOT EXISTS email_templates (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'website_design',
    subject_template TEXT NOT NULL,
    body_template TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    updated_at_utc TEXT NOT NULL
);

-- Exact column names expected by leadforge.operational.scheduler.prepare()
CREATE TABLE IF NOT EXISTS opportunities (
    id TEXT PRIMARY KEY,
    business_id TEXT NOT NULL,
    created_at_utc TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_opps_business ON opportunities(business_id);

CREATE TABLE IF NOT EXISTS email_drafts (
    id TEXT PRIMARY KEY,
    opportunity_id TEXT NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    template_id TEXT NOT NULL DEFAULT '',
    recipient_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    opening_line TEXT NOT NULL DEFAULT '',
    product_focus TEXT NOT NULL DEFAULT '',
    generation_mode TEXT NOT NULL DEFAULT 'template_only'
        CHECK(generation_mode IN ('lm_grounded', 'template_only', 'manual')),
    lm_status TEXT NOT NULL DEFAULT '',
    lm_error TEXT NOT NULL DEFAULT '',
    manual_edited INTEGER NOT NULL DEFAULT 0,
    validation_valid INTEGER NOT NULL DEFAULT 0,
    validation_json TEXT NOT NULL DEFAULT '{}',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'PENDING_REVIEW'
        CHECK(status IN ('PENDING_REVIEW', 'APPROVED', 'REJECTED')),
    review_note TEXT NOT NULL DEFAULT '',
    sent_at TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_drafts_status ON email_drafts(status);
CREATE INDEX IF NOT EXISTS idx_drafts_recipient ON email_drafts(recipient_email);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY CHECK(
        lower(key) NOT LIKE 'smtp.%'
        AND lower(key) NOT LIKE '%password%'
        AND lower(key) NOT LIKE '%passwd%'
        AND lower(key) NOT LIKE '%secret%'
        AND lower(key) NOT LIKE '%token%'
        AND lower(key) NOT LIKE '%api_key%'
        AND lower(key) NOT LIKE '%apikey%'
        AND lower(key) NOT LIKE '%credential%'
        AND lower(key) NOT LIKE '%oauth%'
    ),
    value TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'info',
    category TEXT NOT NULL,
    message TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}'
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_secret_setting_key(key: str) -> bool:
    return bool(SECRET_KEY_PATTERN.search((key or "").strip()))


def normalize_business_name_key(name: str) -> str:
    """Stable deduplication key for industrial SME names."""
    cleaned = clean_company_name(name or "")
    key = re.sub(r"\b(pvt|private|ltd|limited|llp|inc|corp|co|company|industries|enterprise|enterprises)\b", "", cleaned.lower())
    key = re.sub(r"[^a-z0-9]+", "", key)
    return key or re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def evidence_sha256(text: str) -> str:
    return "sha256:" + hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def _row_to_prospect(row: sqlite3.Row) -> Dict[str, Any]:
    data = dict(row)
    data["has_website"] = bool(data["has_website"])
    data["email_review_required"] = bool(data["email_review_required"])
    data["domain_hosting_agreed"] = bool(data.get("domain_hosting_agreed", 0))
    data["portfolio_approved"] = bool(data.get("portfolio_approved", 0))
    data["mx_records"] = json.loads(data.pop("mx_records_json") or "[]")
    data["products"] = json.loads(data.pop("products_json") or "[]")
    return data


def _row_to_draft(row: sqlite3.Row) -> Dict[str, Any]:
    data = dict(row)
    data["manual_edited"] = bool(data["manual_edited"])
    data["validation_valid"] = bool(data["validation_valid"])
    data["validation"] = json.loads(data.pop("validation_json") or "{}")
    data["evidence"] = json.loads(data.pop("evidence_json") or "{}")
    return data


class WorkspaceStore:
    """SQLite-backed workspace for discovery, evidence, templates, drafts and non-secret settings."""

    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def _connect(self, *, readonly: bool = False):
        if readonly:
            uri = self.path.as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        else:
            conn = sqlite3.connect(str(self.path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            if not readonly:
                conn.commit()
        except BaseException:
            if not readonly:
                conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute("PRAGMA journal_mode = WAL")
            existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(prospects)").fetchall()}
            migrations = [
                ("eligibility_status", "TEXT NOT NULL DEFAULT 'held_provider_policy'"),
                ("eligibility_basis", "TEXT NOT NULL DEFAULT 'Published contact does not establish recipient permission under provider policy'"),
                ("eligibility_evidence", "TEXT NOT NULL DEFAULT ''"),
                ("eligibility_checked_at_utc", "TEXT NOT NULL DEFAULT ''"),
                ("response_status", "TEXT NOT NULL DEFAULT 'none'"),
                ("last_response_at_utc", "TEXT NOT NULL DEFAULT ''"),
                ("last_response_summary", "TEXT NOT NULL DEFAULT ''"),
                ("project_status", "TEXT NOT NULL DEFAULT 'none'"),
                ("project_scope_note", "TEXT NOT NULL DEFAULT ''"),
                ("domain_hosting_agreed", "INTEGER NOT NULL DEFAULT 0"),
                ("testimonial_status", "TEXT NOT NULL DEFAULT 'none'"),
                ("case_study_status", "TEXT NOT NULL DEFAULT 'none'"),
                ("portfolio_approved", "INTEGER NOT NULL DEFAULT 0"),
            ]
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE prospects ADD COLUMN {col_name} {col_def}")
            now = utc_now()
            for tmpl in DEFAULT_TEMPLATES:
                conn.execute(
                    """INSERT OR IGNORE INTO email_templates
                       (id, name, category, subject_template, body_template, description, updated_at_utc)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        tmpl["id"],
                        tmpl["name"],
                        tmpl["category"],
                        tmpl["subject_template"],
                        tmpl["body_template"],
                        tmpl["description"],
                        now,
                    ),
                )
            for key, meta in DEFAULT_SETTINGS.items():
                conn.execute(
                    """INSERT OR IGNORE INTO settings (key, value, description, updated_at_utc)
                       VALUES (?, ?, ?, ?)""",
                    (key, meta["value"], meta["description"], now),
                )

    def log_activity(
        self,
        category: str,
        message: str,
        *,
        level: str = "info",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO activity_log (ts_utc, level, category, message, details_json) VALUES (?, ?, ?, ?, ?)",
                (utc_now(), level, category, message[:500], json.dumps(details or {}, sort_keys=True)),
            )

    def list_activity(self, *, limit: int = 30, level: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._connect(readonly=True) as conn:
            if level:
                rows = conn.execute(
                    "SELECT * FROM activity_log WHERE level=? ORDER BY id DESC LIMIT ?",
                    (level, limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM activity_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["details"] = json.loads(d.pop("details_json") or "{}")
            out.append(d)
        return out

    # ── Settings (non-secret only) ─────────────────────────────────────────────

    def get_settings(self) -> Dict[str, Dict[str, str]]:
        with self._connect(readonly=True) as conn:
            rows = conn.execute("SELECT key, value, description, updated_at_utc FROM settings ORDER BY key").fetchall()
        return {
            r["key"]: {
                "value": r["value"],
                "description": r["description"],
                "updated_at_utc": r["updated_at_utc"],
            }
            for r in rows
            if not is_secret_setting_key(r["key"])
        }

    def get_setting(self, key: str, default: str = "") -> str:
        if is_secret_setting_key(key):
            raise ValueError(f"Secret setting key '{key}' is not allowed in workspace settings")
        with self._connect(readonly=True) as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str, description: Optional[str] = None) -> Dict[str, str]:
        clean_key = (key or "").strip()
        if not clean_key or is_secret_setting_key(clean_key):
            raise ValueError(f"Setting key '{clean_key}' is prohibited (non-secret configuration only)")
        if not isinstance(value, str):
            raise ValueError("Setting value must be a string")
        if clean_key == FIRST_TOUCH_SUBJECT_KEY:
            if value and not value.isprintable():
                raise ValueError("Use a single line of printable text for the subject")
            value = value.strip()
        now = utc_now()
        with self._connect() as conn:
            existing = conn.execute("SELECT description FROM settings WHERE key=?", (clean_key,)).fetchone()
            desc = description if description is not None else (existing["description"] if existing else "")
            conn.execute(
                """INSERT INTO settings (key, value, description, updated_at_utc)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                   description=excluded.description, updated_at_utc=excluded.updated_at_utc""",
                (clean_key, value, desc, now),
            )
        return {"key": clean_key, "value": value, "description": desc, "updated_at_utc": now}

    # ── Templates ──────────────────────────────────────────────────────────────

    def get_contact_first_name(self, business_id: str, email: str) -> str:
        with self._connect(readonly=True) as conn:
            if has_contact_names(conn):
                return contact_first_name(conn, business_id, email)
        return ""

    def list_templates(self) -> List[Dict[str, Any]]:
        with self._connect(readonly=True) as conn:
            rows = conn.execute("SELECT * FROM email_templates ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def get_template(self, template_id: str) -> Optional[Dict[str, Any]]:
        with self._connect(readonly=True) as conn:
            row = conn.execute("SELECT * FROM email_templates WHERE id=?", (template_id,)).fetchone()
        return dict(row) if row else None

    def upsert_template(
        self,
        *,
        template_id: str,
        name: str,
        subject_template: str,
        body_template: str,
        category: str = "website_design",
        description: str = "",
    ) -> Dict[str, Any]:
        tid = (template_id or "").strip()
        if not tid or not re.fullmatch(r"[a-zA-Z0-9_-]{2,80}", tid):
            raise ValueError("Template id must be 2-80 alphanumeric, dash, or underscore characters")
        if not name.strip() or not subject_template.strip() or not body_template.strip():
            raise ValueError("Template name, subject, and body are required")
        if "\r" in subject_template or "\n" in subject_template:
            raise ValueError("Template subject cannot contain newlines")
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO email_templates
                   (id, name, category, subject_template, body_template, description, updated_at_utc)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                   name=excluded.name, category=excluded.category,
                   subject_template=excluded.subject_template, body_template=excluded.body_template,
                   description=excluded.description, updated_at_utc=excluded.updated_at_utc""",
                (tid, name.strip(), category.strip(), subject_template.strip(), body_template.strip(), description.strip(), now),
            )
        self.log_activity("template", f"Saved template '{tid}' (does not authorize sending)")
        return self.get_template(tid)  # type: ignore[return-value]

    # ── Prospects & Evidence ───────────────────────────────────────────────────

    def upsert_prospect(
        self,
        prospect: Dict[str, Any],
        *,
        evidence_items: Optional[Iterable[Dict[str, Any]]] = None,
    ) -> tuple[Dict[str, Any], bool]:
        """Insert or update a staged prospect by business_id. Returns (record, created)."""
        biz_id = str(prospect.get("business_id") or "").strip()
        if not biz_id:
            raise ValueError("business_id is required")
        name = str(prospect.get("name") or "").strip()
        if not name:
            raise ValueError("name is required")
        now = utc_now()
        norm_name = prospect.get("normalized_name") or normalize_business_name_key(name)
        phone_raw = str(prospect.get("phone") or "").strip()
        phone_norm = normalize_phone(phone_raw) if phone_raw else ""
        phone_canon = canonical_phone(phone_raw) if phone_raw else ""
        web_url = str(prospect.get("website_url") or "").strip()
        web_dom = normalize_domain(str(prospect.get("website_domain") or web_url)) if (prospect.get("website_domain") or web_url) else ""
        email_val = normalize_email(str(prospect.get("contact_email") or "")) if prospect.get("contact_email") else ""

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, review_status, review_note, eligibility_status, eligibility_basis, eligibility_evidence, eligibility_checked_at_utc "
                "FROM prospects WHERE business_id=?",
                (biz_id,),
            ).fetchone()
            pid = existing["id"] if existing else str(prospect.get("id") or f"prsp_{uuid4().hex[:12]}")
            created = existing is None
            review_status = prospect.get("review_status") if created else (existing["review_status"])
            if not review_status:
                review_status = "PENDING_REVIEW"
            review_note = prospect.get("review_note", "") if created else existing["review_note"]
            excl_status = str(prospect.get("exclusion_status") or "clear")
            if excl_status in {"suppressed", "prior_contact"}:
                elig_status = "excluded"
                elig_basis = str(prospect.get("eligibility_basis") or prospect.get("exclusion_reason") or "Excluded by suppression or prior contact")
                elig_evidence = str(prospect.get("eligibility_evidence") or "")
                elig_checked = now
            elif created:
                elig_status = str(prospect.get("eligibility_status") or "held_provider_policy")
                elig_basis = str(
                    prospect.get("eligibility_basis")
                    or "Published contact does not establish recipient permission under provider policy"
                )
                elig_evidence = str(prospect.get("eligibility_evidence") or "")
                elig_checked = str(prospect.get("eligibility_checked_at_utc") or now)
            else:
                elig_status = existing["eligibility_status"]
                elig_basis = existing["eligibility_basis"]
                elig_evidence = existing["eligibility_evidence"]
                elig_checked = existing["eligibility_checked_at_utc"]

            conn.execute(
                """INSERT INTO prospects (
                       id, business_id, name, normalized_name, category, city, area, address, geo_status,
                       phone, canonical_phone, website_url, website_domain, has_website, indiamart_url,
                       contact_email, email_category, freemail_provider, email_review_required,
                       domain_mx_status, mx_records_json, mailbox_status, role_category,
                       products_json, source_provider, source_url, source_type, discovered_at_utc,
                       extractor_version, exclusion_status, exclusion_reason, review_status,
                       review_note, eligibility_status, eligibility_basis, eligibility_evidence,
                       eligibility_checked_at_utc, enriched_at_utc, created_at_utc, updated_at_utc
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(business_id) DO UPDATE SET
                       name=excluded.name,
                       normalized_name=excluded.normalized_name,
                       category=CASE WHEN excluded.category != '' THEN excluded.category ELSE prospects.category END,
                       city=CASE WHEN excluded.city != '' THEN excluded.city ELSE prospects.city END,
                       area=CASE WHEN excluded.area != '' THEN excluded.area ELSE prospects.area END,
                       address=CASE WHEN excluded.address != '' THEN excluded.address ELSE prospects.address END,
                       geo_status=excluded.geo_status,
                       phone=CASE WHEN excluded.phone != '' THEN excluded.phone ELSE prospects.phone END,
                       canonical_phone=CASE WHEN excluded.canonical_phone != '' THEN excluded.canonical_phone ELSE prospects.canonical_phone END,
                       website_url=CASE WHEN excluded.website_url != '' THEN excluded.website_url ELSE prospects.website_url END,
                       website_domain=CASE WHEN excluded.website_domain != '' THEN excluded.website_domain ELSE prospects.website_domain END,
                       has_website=CASE WHEN excluded.has_website = 1 THEN 1 ELSE prospects.has_website END,
                       indiamart_url=CASE WHEN excluded.indiamart_url != '' THEN excluded.indiamart_url ELSE prospects.indiamart_url END,
                       contact_email=CASE WHEN excluded.contact_email != '' THEN excluded.contact_email ELSE prospects.contact_email END,
                       email_category=CASE WHEN excluded.contact_email != '' THEN excluded.email_category ELSE prospects.email_category END,
                       freemail_provider=CASE WHEN excluded.contact_email != '' THEN excluded.freemail_provider ELSE prospects.freemail_provider END,
                       email_review_required=CASE WHEN excluded.contact_email != '' THEN excluded.email_review_required ELSE prospects.email_review_required END,
                       domain_mx_status=CASE WHEN excluded.domain_mx_status != 'DOMAIN_MX_NOT_CHECKED' THEN excluded.domain_mx_status ELSE prospects.domain_mx_status END,
                       mx_records_json=CASE WHEN excluded.mx_records_json != '[]' THEN excluded.mx_records_json ELSE prospects.mx_records_json END,
                       mailbox_status=CASE WHEN excluded.contact_email != '' THEN excluded.mailbox_status ELSE prospects.mailbox_status END,
                       role_category=CASE WHEN excluded.role_category != '' THEN excluded.role_category ELSE prospects.role_category END,
                       products_json=CASE WHEN excluded.products_json != '[]' THEN excluded.products_json ELSE prospects.products_json END,
                       exclusion_status=excluded.exclusion_status,
                       exclusion_reason=excluded.exclusion_reason,
                       eligibility_status=CASE WHEN excluded.exclusion_status IN ('suppressed','prior_contact') THEN 'excluded' ELSE prospects.eligibility_status END,
                       eligibility_basis=CASE WHEN excluded.exclusion_status IN ('suppressed','prior_contact') THEN excluded.eligibility_basis ELSE prospects.eligibility_basis END,
                       enriched_at_utc=CASE WHEN excluded.enriched_at_utc != '' THEN excluded.enriched_at_utc ELSE prospects.enriched_at_utc END,
                       updated_at_utc=excluded.updated_at_utc
                """,
                (
                    pid,
                    biz_id,
                    name,
                    norm_name,
                    str(prospect.get("category") or ""),
                    str(prospect.get("city") or ""),
                    str(prospect.get("area") or ""),
                    str(prospect.get("address") or ""),
                    str(prospect.get("geo_status") or "ahmedabad_uncertain"),
                    phone_norm,
                    phone_canon,
                    web_url,
                    web_dom,
                    1 if (prospect.get("has_website") or web_dom) else 0,
                    str(prospect.get("indiamart_url") or ""),
                    email_val,
                    str(prospect.get("email_category") or ("missing" if not email_val else "corporate")),
                    str(prospect.get("freemail_provider") or ""),
                    1 if prospect.get("email_review_required") else 0,
                    str(prospect.get("domain_mx_status") or "DOMAIN_MX_NOT_CHECKED"),
                    json.dumps(list(prospect.get("mx_records") or [])),
                    str(prospect.get("mailbox_status") or "MAILBOX_DELIVERABILITY_UNKNOWN"),
                    str(prospect.get("role_category") or ""),
                    json.dumps(list(prospect.get("products") or [])),
                    str(prospect.get("source_provider") or ""),
                    str(prospect.get("source_url") or ""),
                    str(prospect.get("source_type") or ""),
                    str(prospect.get("discovered_at_utc") or now),
                    str(prospect.get("extractor_version") or "leadforge-loop2-v1"),
                    excl_status,
                    str(prospect.get("exclusion_reason") or ""),
                    review_status,
                    review_note,
                    elig_status,
                    elig_basis,
                    elig_evidence,
                    elig_checked,
                    str(prospect.get("enriched_at_utc") or ""),
                    now,
                    now,
                ),
            )
            if evidence_items:
                self._insert_prospect_evidence(conn, pid, evidence_items, now)
        return self.get_prospect(pid), created  # type: ignore[return-value]

    @staticmethod
    def _insert_prospect_evidence(
        conn: sqlite3.Connection, pid: str, evidence_items: Iterable[Dict[str, Any]], now: str,
    ) -> None:
        for ev in evidence_items:
            snippet = str(ev.get("snippet") or "")
            ref = str(ev.get("evidence_ref") or evidence_sha256(f"{ev.get('source_url','')}|{snippet}"))
            eid = str(ev.get("id") or f"ev_{hashlib.sha256(f'{pid}|{ev.get('kind','')}|{ref}'.encode()).hexdigest()[:16]}")
            conn.execute(
                """INSERT OR IGNORE INTO prospect_evidence
                   (id, prospect_id, kind, source_provider, source_url, snippet, evidence_ref, observed_at_utc, metadata_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET observed_at_utc=excluded.observed_at_utc
                   WHERE excluded.kind='email_provenance'
                     AND excluded.metadata_json=prospect_evidence.metadata_json
                     AND excluded.source_url=prospect_evidence.source_url
                     AND excluded.evidence_ref=prospect_evidence.evidence_ref
                     AND excluded.observed_at_utc>prospect_evidence.observed_at_utc""",
                (
                    eid,
                    pid,
                    str(ev.get("kind") or "observation"),
                    str(ev.get("source_provider") or ""),
                    str(ev.get("source_url") or ""),
                    snippet[:1000],
                    ref,
                    str(ev.get("observed_at_utc") or now),
                    json.dumps(ev.get("metadata") or {}, sort_keys=True),
                ),
            )

    def record_owner_phone_evidence(
        self, prospect_id: str, website_url: str, evidence_items: Iterable[Dict[str, Any]],
    ) -> bool:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                """SELECT id FROM prospects WHERE id=? AND website_url=?
                   AND exclusion_status='clear' AND review_status<>'EXCLUDED'
                   AND eligibility_status<>'excluded'""",
                (prospect_id, website_url),
            ).fetchone()
            if current is None:
                return False
            self._insert_prospect_evidence(conn, prospect_id, evidence_items, utc_now())
        return True

    def get_prospect(self, prospect_id: str) -> Optional[Dict[str, Any]]:
        with self._connect(readonly=True) as conn:
            row = conn.execute(
                "SELECT * FROM prospects WHERE id=? OR business_id=?",
                (prospect_id, prospect_id),
            ).fetchone()
            if not row:
                return None
            item = _row_to_prospect(row)
            evs = conn.execute(
                "SELECT * FROM prospect_evidence WHERE prospect_id=? ORDER BY observed_at_utc DESC, id DESC",
                (item["id"],),
            ).fetchall()
            item["evidence"] = [
                {**{k: e[k] for k in ("id", "kind", "source_provider", "source_url", "snippet", "evidence_ref", "observed_at_utc")},
                 "metadata": json.loads(e["metadata_json"] or "{}")}
                for e in evs
            ]
            return item

    def list_prospects(
        self,
        *,
        search: str = "",
        category: str = "",
        review_status: str = "",
        email_category: str = "",
        geo_status: str = "",
        exclusion_status: str = "",
        eligibility_status: str = "",
        response_status: str = "",
        project_status: str = "",
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if search.strip():
            like = f"%{search.strip().lower()}%"
            clauses.append("(lower(name) LIKE ? OR lower(contact_email) LIKE ? OR lower(website_domain) LIKE ? OR lower(category) LIKE ? OR lower(area) LIKE ?)")
            params.extend([like, like, like, like, like])
        if review_status:
            clauses.append("review_status = ?")
            params.append(review_status)
        if category.strip():
            for term in category.lower().split():
                clauses.append("instr(lower(category), ?) > 0")
                params.append(term)
        if email_category:
            clauses.append("email_category = ?")
            params.append(email_category)
        if geo_status:
            clauses.append("geo_status = ?")
            params.append(geo_status)
        if exclusion_status:
            clauses.append("exclusion_status = ?")
            params.append(exclusion_status)
        if eligibility_status:
            clauses.append("eligibility_status = ?")
            params.append(eligibility_status)
        if response_status:
            clauses.append("response_status = ?")
            params.append(response_status)
        if project_status:
            clauses.append("project_status = ?")
            params.append(project_status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(limit, 1000)))
        with self._connect(readonly=True) as conn:
            rows = conn.execute(
                f"SELECT * FROM prospects{where} ORDER BY updated_at_utc DESC, name ASC LIMIT ?",
                params,
            ).fetchall()
            return [_row_to_prospect(r) for r in rows]

    def set_prospect_eligibility(
        self,
        prospect_id: str,
        eligibility_status: str,
        *,
        basis: str = "",
        evidence: str = "",
    ) -> Dict[str, Any]:
        allowed = {"eligible_permission", "eligible_self_test", "held_provider_policy", "excluded"}
        if eligibility_status not in allowed:
            raise ValueError(f"Invalid eligibility_status: {eligibility_status}")
        if eligibility_status in {"eligible_permission", "eligible_self_test"} and not (evidence or "").strip():
            raise ValueError(
                "Documented evidence reference is required to mark a recipient eligible under provider policy"
            )
        now = utc_now()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, business_id, exclusion_status FROM prospects WHERE id=? OR business_id=?",
                (prospect_id, prospect_id),
            ).fetchone()
            if not row:
                raise KeyError(f"Prospect '{prospect_id}' not found")
            if row["exclusion_status"] in {"suppressed", "prior_contact"} and eligibility_status != "excluded":
                raise ValueError("Suppressed or prior-contact prospects cannot be marked eligible")
            default_basis = {
                "eligible_permission": "Documented recipient permission or existing relationship established",
                "eligible_self_test": "Founder-owned or consenting diagnostic recipient",
                "held_provider_policy": "Published contact does not establish recipient permission under provider policy",
                "excluded": "Excluded by suppression, prior contact, or operator decision",
            }[eligibility_status]
            conn.execute(
                """UPDATE prospects
                   SET eligibility_status=?, eligibility_basis=?, eligibility_evidence=?,
                       eligibility_checked_at_utc=?, updated_at_utc=?
                   WHERE id=?""",
                (
                    eligibility_status,
                    (basis or default_basis).strip(),
                    (evidence or "").strip(),
                    now,
                    now,
                    row["id"],
                ),
            )
        self.log_activity(
            "eligibility",
            f"Prospect {row['business_id']} eligibility set to {eligibility_status} (does not authorize sending)",
            details={"prospect_id": row["id"], "eligibility_status": eligibility_status},
        )
        return self.get_prospect(row["id"])  # type: ignore[return-value]

    def record_prospect_response(
        self,
        prospect_or_email: str,
        response_status: str,
        summary: str = "",
        *,
        at_utc: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        allowed = {
            "INTERESTED_FREE_WEBSITE",
            "INFO_REQUEST",
            "NOT_INTERESTED",
            "OPT_OUT",
            "DELIVERY_FAILURE",
            "UNRELATED_OR_UNCERTAIN",
        }
        if response_status not in allowed:
            raise ValueError(f"Invalid response_status: {response_status}")
        now = at_utc or utc_now()
        needle = (prospect_or_email or "").strip()
        needle_em = normalize_email(needle) if "@" in needle else ""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, business_id, name, contact_email, review_status, exclusion_status, eligibility_status "
                "FROM prospects WHERE id=? OR business_id=? OR (contact_email != '' AND lower(contact_email)=?)",
                (needle, needle, needle_em),
            ).fetchone()
            if not row:
                return None
            new_review = row["review_status"]
            new_excl = row["exclusion_status"]
            new_elig = row["eligibility_status"]
            new_reason = None
            if response_status == "OPT_OUT":
                new_review = "EXCLUDED"
                new_excl = "suppressed"
                new_elig = "excluded"
                new_reason = "Opt-out reply recorded — permanently suppressed"
            elif response_status == "NOT_INTERESTED":
                new_review = "HELD"
            elif response_status == "DELIVERY_FAILURE":
                new_review = "HELD"
            if new_reason is not None:
                conn.execute(
                    """UPDATE prospects
                       SET response_status=?, last_response_at_utc=?, last_response_summary=?,
                           review_status=?, exclusion_status=?, exclusion_reason=?, eligibility_status=?,
                           updated_at_utc=?
                       WHERE id=?""",
                    (response_status, now, (summary or "")[:400], new_review, new_excl, new_reason, new_elig, now, row["id"]),
                )
            else:
                conn.execute(
                    """UPDATE prospects
                       SET response_status=?, last_response_at_utc=?, last_response_summary=?,
                           review_status=?, updated_at_utc=?
                       WHERE id=?""",
                    (response_status, now, (summary or "")[:400], new_review, now, row["id"]),
                )
        if response_status == "INTERESTED_FREE_WEBSITE":
            self.log_activity(
                "founder_alert",
                f"INTERESTED: {row['name']} ({row['contact_email']}) expressed interest in a free website project.",
                level="warning",
                details={"prospect_id": row["id"], "business_id": row["business_id"], "response_status": response_status},
            )
        elif response_status == "OPT_OUT":
            self.log_activity(
                "opt_out",
                f"OPT-OUT: {row['name']} ({row['contact_email']}) suppressed permanently.",
                level="warning",
                details={"prospect_id": row["id"], "business_id": row["business_id"], "response_status": response_status},
            )
        else:
            self.log_activity(
                "response",
                f"Response {response_status} recorded for {row['name']}",
                details={"prospect_id": row["id"], "business_id": row["business_id"], "response_status": response_status},
            )
        return self.get_prospect(row["id"])

    def set_prospect_project(
        self,
        prospect_id: str,
        *,
        project_status: Optional[str] = None,
        scope_note: Optional[str] = None,
        domain_hosting_agreed: Optional[bool] = None,
        testimonial_status: Optional[str] = None,
        case_study_status: Optional[str] = None,
        portfolio_approved: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if project_status is not None and project_status not in {"none", "scoped", "active", "completed", "declined", "cancelled"}:
            raise ValueError(f"Invalid project_status: {project_status}")
        if testimonial_status is not None and testimonial_status not in {"none", "voluntary_approved", "declined"}:
            raise ValueError(f"Invalid testimonial_status: {testimonial_status}")
        if case_study_status is not None and case_study_status not in {"none", "voluntary_approved", "declined"}:
            raise ValueError(f"Invalid case_study_status: {case_study_status}")
        now = utc_now()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM prospects WHERE id=? OR business_id=?",
                (prospect_id, prospect_id),
            ).fetchone()
            if not row:
                raise KeyError(f"Prospect '{prospect_id}' not found")
            new_proj = project_status if project_status is not None else row["project_status"]
            if new_proj in {"scoped", "active"} and row["project_status"] not in {"scoped", "active"}:
                cap = int(self.get_setting("campaign.project_capacity_max", "5") or 5)
                current = int(conn.execute("SELECT COUNT(*) FROM prospects WHERE project_status IN ('scoped','active','completed')").fetchone()[0])
                if current >= cap:
                    raise ValueError(
                        f"Project capacity reached ({current}/{cap} project slots occupied). Pause intake or increase capacity first."
                    )
            conn.execute(
                """UPDATE prospects
                   SET project_status=?, project_scope_note=?, domain_hosting_agreed=?,
                       testimonial_status=?, case_study_status=?, portfolio_approved=?,
                       updated_at_utc=?
                   WHERE id=?""",
                (
                    new_proj,
                    scope_note.strip() if scope_note is not None else row["project_scope_note"],
                    (1 if domain_hosting_agreed else 0) if domain_hosting_agreed is not None else row["domain_hosting_agreed"],
                    testimonial_status if testimonial_status is not None else row["testimonial_status"],
                    case_study_status if case_study_status is not None else row["case_study_status"],
                    (1 if portfolio_approved else 0) if portfolio_approved is not None else row["portfolio_approved"],
                    now,
                    row["id"],
                ),
            )
        self.log_activity(
            "project",
            f"Updated project state for {row['name']}: status={new_proj}",
            details={"prospect_id": row["id"], "project_status": new_proj},
        )
        return self.get_prospect(row["id"])  # type: ignore[return-value]

    def campaign_capacity_status(self) -> Dict[str, Any]:
        settings = self.get_settings()
        def _sv(k: str, d: str) -> str:
            return settings[k]["value"] if k in settings else d
        cap_min = int(_sv("campaign.project_capacity_min", "3") or 3)
        cap_max = int(_sv("campaign.project_capacity_max", "5") or 5)
        with self._connect(readonly=True) as conn:
            active = int(conn.execute("SELECT COUNT(*) FROM prospects WHERE project_status IN ('scoped','active')").fetchone()[0])
            completed = int(conn.execute("SELECT COUNT(*) FROM prospects WHERE project_status = 'completed'").fetchone()[0])
            interested = int(conn.execute("SELECT COUNT(*) FROM prospects WHERE response_status = 'INTERESTED_FREE_WEBSITE'").fetchone()[0])
            testimonials = int(conn.execute("SELECT COUNT(*) FROM prospects WHERE testimonial_status = 'voluntary_approved'").fetchone()[0])
            case_studies = int(conn.execute("SELECT COUNT(*) FROM prospects WHERE case_study_status = 'voluntary_approved'").fetchone()[0])
            portfolio_items = int(conn.execute("SELECT COUNT(*) FROM prospects WHERE portfolio_approved = 1").fetchone()[0])
        occupied = active + completed
        intake_paused = occupied >= cap_max
        return {
            "objective": _sv("campaign.objective", "PORTFOLIO_AND_REPUTATION"),
            "offer": _sv("campaign.offer", "FREE_WEBSITE_DEVELOPMENT"),
            "target_audience": _sv("campaign.target_audience", "Established industrial manufacturers and SMEs in Ahmedabad and surrounding industrial areas"),
            "primary_conversion": _sv("campaign.primary_conversion", "Business expresses interest in receiving a free website project"),
            "capacity_min": cap_min,
            "capacity_max": cap_max,
            "active_projects": active,
            "completed_projects": completed,
            "occupied_slots": occupied,
            "remaining_slots": max(0, cap_max - occupied),
            "intake_paused": intake_paused,
            "interested_businesses": interested,
            "voluntary_testimonials": testimonials,
            "approved_case_studies": case_studies,
            "approved_portfolio_examples": portfolio_items,
        }

    def list_founder_alerts(self, *, limit: int = 20) -> List[Dict[str, Any]]:
        with self._connect(readonly=True) as conn:
            rows = conn.execute(
                "SELECT * FROM activity_log WHERE category IN ('founder_alert', 'opt_out') ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["details"] = json.loads(d.pop("details_json") or "{}")
            out.append(d)
        return out

    def set_prospect_review(self, prospect_id: str, review_status: str, note: str = "") -> Dict[str, Any]:
        if review_status not in {"PENDING_REVIEW", "APPROVED_FOR_DRAFT", "HELD", "EXCLUDED"}:
            raise ValueError(f"Invalid review_status: {review_status}")
        now = utc_now()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, business_id, exclusion_status, geo_status, contact_email FROM prospects WHERE id=? OR business_id=?",
                (prospect_id, prospect_id),
            ).fetchone()
            if not row:
                raise KeyError(f"Prospect '{prospect_id}' not found")
            if review_status == "APPROVED_FOR_DRAFT":
                if row["exclusion_status"] != "clear" or row["geo_status"] == "outside_ahmedabad":
                    raise ValueError("Cannot approve an excluded or out-of-area prospect")
                if not row["contact_email"]:
                    raise ValueError("A recipient address is required before approving a prospect")
            conn.execute(
                "UPDATE prospects SET review_status=?, review_note=?, updated_at_utc=? WHERE id=?",
                (review_status, (note or "").strip(), now, row["id"]),
            )
        self.log_activity(
            "prospect_review",
            f"Prospect {row['business_id']} marked {review_status} (does not authorize sending)",
            details={"prospect_id": row["id"], "review_status": review_status},
        )
        return self.get_prospect(row["id"])  # type: ignore[return-value]

    def find_existing_keys(self) -> Dict[str, set]:
        """Return deduplication keys already staged in the workspace."""
        with self._connect(readonly=True) as conn:
            rows = conn.execute("SELECT business_id, normalized_name, website_domain, canonical_phone, contact_email FROM prospects").fetchall()
        return {
            "business_ids": {r["business_id"] for r in rows if r["business_id"]},
            "normalized_names": {r["normalized_name"] for r in rows if r["normalized_name"]},
            "domains": {r["website_domain"] for r in rows if r["website_domain"]},
            "phones": {r["canonical_phone"] for r in rows if r["canonical_phone"]},
            "emails": {r["contact_email"] for r in rows if r["contact_email"]},
        }

    # ── Opportunities & Drafts (Loop 1 prepare-batch compatible) ───────────────

    def ensure_opportunity(self, business_id: str) -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT id FROM opportunities WHERE business_id=? ORDER BY id LIMIT 1", (business_id,)).fetchone()
            if row:
                return row["id"]
            opp_id = f"opp_{hashlib.sha256(business_id.encode()).hexdigest()[:12]}"
            conn.execute(
                "INSERT INTO opportunities (id, business_id, created_at_utc) VALUES (?, ?, ?)",
                (opp_id, business_id, utc_now()),
            )
            return opp_id

    def save_draft(
        self,
        *,
        business_id: str,
        recipient_email: str,
        subject: str,
        body: str,
        template_id: str = "",
        opening_line: str = "",
        product_focus: str = "",
        generation_mode: str = "template_only",
        lm_status: str = "",
        lm_error: str = "",
        manual_edited: bool = False,
        validation: Optional[Dict[str, Any]] = None,
        evidence: Optional[Dict[str, Any]] = None,
        draft_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        opp_id = self.ensure_opportunity(business_id)
        now = utc_now()
        did = draft_id or f"draft_{uuid4().hex[:12]}"
        val = validation or {"valid": False, "errors": ["Not validated"], "warnings": [], "checks": {}}
        with self._connect() as conn:
            existing = conn.execute("SELECT id, sent_at FROM email_drafts WHERE id=?", (did,)).fetchone()
            if existing and existing["sent_at"] is not None:
                raise ValueError("Cannot modify an already-sent draft")
            conn.execute(
                """INSERT INTO email_drafts (
                       id, opportunity_id, template_id, recipient_email, subject, body,
                       opening_line, product_focus, generation_mode, lm_status, lm_error,
                       manual_edited, validation_valid, validation_json, evidence_json,
                       status, review_note, sent_at, created_at_utc, updated_at_utc
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING_REVIEW', '', NULL, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       recipient_email=excluded.recipient_email,
                       subject=excluded.subject,
                       body=excluded.body,
                       opening_line=excluded.opening_line,
                       product_focus=excluded.product_focus,
                       generation_mode=excluded.generation_mode,
                       lm_status=excluded.lm_status,
                       lm_error=excluded.lm_error,
                       manual_edited=excluded.manual_edited,
                       validation_valid=excluded.validation_valid,
                       validation_json=excluded.validation_json,
                       evidence_json=excluded.evidence_json,
                       status='PENDING_REVIEW',
                       updated_at_utc=excluded.updated_at_utc""",
                (
                    did,
                    opp_id,
                    template_id,
                    normalize_email(recipient_email),
                    subject,
                    body,
                    opening_line,
                    product_focus,
                    generation_mode,
                    lm_status,
                    lm_error,
                    1 if manual_edited else 0,
                    1 if val.get("valid") else 0,
                    json.dumps(val, sort_keys=True),
                    json.dumps(evidence or {}, sort_keys=True),
                    now,
                    now,
                ),
            )
        return self.get_draft(did)  # type: ignore[return-value]

    def get_draft(self, draft_id: str) -> Optional[Dict[str, Any]]:
        with self._connect(readonly=True) as conn:
            row = conn.execute(
                """SELECT d.*, o.business_id
                   FROM email_drafts d JOIN opportunities o ON o.id=d.opportunity_id
                   WHERE d.id=?""",
                (draft_id,),
            ).fetchone()
        return _row_to_draft(row) if row else None

    def list_drafts(self, *, status: str = "", limit: int = 200) -> List[Dict[str, Any]]:
        with self._connect(readonly=True) as conn:
            if status:
                rows = conn.execute(
                    """SELECT d.*, o.business_id
                       FROM email_drafts d JOIN opportunities o ON o.id=d.opportunity_id
                       WHERE d.status=? ORDER BY d.updated_at_utc DESC LIMIT ?""",
                    (status, max(1, min(limit, 500))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT d.*, o.business_id
                       FROM email_drafts d JOIN opportunities o ON o.id=d.opportunity_id
                       ORDER BY d.updated_at_utc DESC LIMIT ?""",
                    (max(1, min(limit, 500)),),
                ).fetchall()
        return [_row_to_draft(r) for r in rows]

    def set_draft_status(self, draft_id: str, status: str, note: str = "") -> Dict[str, Any]:
        if status not in {"PENDING_REVIEW", "APPROVED", "REJECTED"}:
            raise ValueError(f"Invalid draft status: {status}")
        now = utc_now()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, validation_valid, sent_at FROM email_drafts WHERE id=?",
                (draft_id,),
            ).fetchone()
            if not row:
                raise KeyError(f"Draft '{draft_id}' not found")
            if row["sent_at"] is not None:
                raise ValueError("Cannot change status of an already-sent draft")
            if status == "APPROVED" and not row["validation_valid"]:
                raise ValueError("Draft failed deterministic validation and cannot be approved")
            conn.execute(
                "UPDATE email_drafts SET status=?, review_note=?, updated_at_utc=? WHERE id=?",
                (status, (note or "").strip(), now, draft_id),
            )
        self.log_activity(
            "draft_review",
            f"Draft {draft_id} marked {status} (does not authorize sending)",
            details={"draft_id": draft_id, "status": status},
        )
        return self.get_draft(draft_id)  # type: ignore[return-value]

    def summary_counts(self) -> Dict[str, int]:
        with self._connect(readonly=True) as conn:
            def _cnt(sql: str) -> int:
                return int(conn.execute(sql).fetchone()[0])
            return {
                "prospects_total": _cnt("SELECT COUNT(*) FROM prospects"),
                "prospects_pending": _cnt("SELECT COUNT(*) FROM prospects WHERE review_status='PENDING_REVIEW'"),
                "prospects_approved": _cnt("SELECT COUNT(*) FROM prospects WHERE review_status='APPROVED_FOR_DRAFT'"),
                "prospects_excluded": _cnt("SELECT COUNT(*) FROM prospects WHERE exclusion_status IN ('suppressed','prior_contact')"),
                "prospects_eligible": _cnt("SELECT COUNT(*) FROM prospects WHERE eligibility_status IN ('eligible_permission','eligible_self_test')"),
                "prospects_held_policy": _cnt("SELECT COUNT(*) FROM prospects WHERE eligibility_status='held_provider_policy'"),
                "prospects_interested": _cnt("SELECT COUNT(*) FROM prospects WHERE response_status='INTERESTED_FREE_WEBSITE'"),
                "projects_active": _cnt("SELECT COUNT(*) FROM prospects WHERE project_status IN ('scoped','active')"),
                "projects_completed": _cnt("SELECT COUNT(*) FROM prospects WHERE project_status='completed'"),
                "prospects_freemail": _cnt("SELECT COUNT(*) FROM prospects WHERE email_category='freemail'"),
                "prospects_with_email": _cnt("SELECT COUNT(*) FROM prospects WHERE contact_email != ''"),
                "prospects_with_website": _cnt("SELECT COUNT(*) FROM prospects WHERE has_website = 1"),
                "drafts_total": _cnt("SELECT COUNT(*) FROM email_drafts"),
                "drafts_pending": _cnt("SELECT COUNT(*) FROM email_drafts WHERE status='PENDING_REVIEW'"),
                "drafts_approved": _cnt("SELECT COUNT(*) FROM email_drafts WHERE status='APPROVED' AND sent_at IS NULL"),
                "drafts_rejected": _cnt("SELECT COUNT(*) FROM email_drafts WHERE status='REJECTED'"),
                "templates_total": _cnt("SELECT COUNT(*) FROM email_templates"),
            }

    def import_from_existing_db(
        self,
        source_db: str | Path,
        *,
        operational_db: Optional[str | Path] = None,
        limit: int = 500,
    ) -> Dict[str, int]:
        """Read-only reuse of existing business records before any external discovery.

        Reads `businesses` (and optional `contacts`/`validation_checks`) from a lean v2
        SQLite DB opened with `?mode=ro`. Never modifies the source DB.
        """
        from .discovery import classify_ahmedabad_geography, classify_email_category, load_exclusions

        src = Path(source_db).resolve()
        if not src.exists():
            raise FileNotFoundError(f"Source DB not found: {src}")

        exclusions = load_exclusions(operational_db=operational_db, source_db=src)
        imported = 0
        updated = 0
        skipped_excluded = 0

        with closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "businesses" not in tables:
                raise ValueError("Source database has no 'businesses' table")

            val_map: Dict[str, Dict[str, Any]] = {}
            if "validation_checks" in tables:
                for vr in conn.execute("SELECT * FROM validation_checks ORDER BY checked_at_utc DESC"):
                    em = normalize_email(vr["contact_email"] or "")
                    if em and em not in val_map:
                        val_map[em] = dict(vr)

            rows = conn.execute("SELECT * FROM businesses ORDER BY updated_at_utc DESC LIMIT ?", (limit,)).fetchall()
            pin_prefixes = [p.strip() for p in self.get_setting("target.pin_prefixes", "380,382").split(",") if p.strip()]
            for row in rows:
                r = dict(row)
                email_val = normalize_email(r.get("contact_email") or "")
                email_meta = classify_email_category(email_val)
                val_rec = val_map.get(email_val, {})
                biz_id = str(r["id"])
                excl_status, excl_reason = _check_exclusion(biz_id, email_val, exclusions)
                if excl_status in {"suppressed", "prior_contact"}:
                    skipped_excluded += 1
                geo = classify_ahmedabad_geography(
                    city=str(r.get("city") or ""),
                    area=str(r.get("area") or ""),
                    address=str(r.get("area") or ""),
                    pin_prefixes=pin_prefixes,
                )
                domain = normalize_domain(str(r.get("website_domain") or ""))
                url = f"https://{domain}" if domain else ""
                ev_list = []
                if r.get("source_url"):
                    ev_list.append({
                        "kind": "existing_record",
                        "source_provider": str(r.get("source_type") or "existing_db"),
                        "source_url": str(r["source_url"]),
                        "snippet": f"Reused record: {r['name']} ({r.get('city','')}, {r.get('categories','')})",
                        "observed_at_utc": str(r.get("discovered_at_utc") or utc_now()),
                    })
                _, created = self.upsert_prospect(
                    {
                        "business_id": biz_id,
                        "name": r["name"],
                        "category": str(r.get("categories") or ""),
                        "city": str(r.get("city") or ""),
                        "area": str(r.get("area") or ""),
                        "address": str(r.get("area") or ""),
                        "geo_status": geo,
                        "phone": str(r.get("display_phone") or ""),
                        "website_url": url,
                        "website_domain": domain,
                        "has_website": bool(domain),
                        "contact_email": email_val,
                        "email_category": email_meta["email_category"],
                        "freemail_provider": email_meta["freemail_provider"],
                        "email_review_required": email_meta["review_required"],
                        "domain_mx_status": str(val_rec.get("domain_mx_status") or "DOMAIN_MX_NOT_CHECKED"),
                        "mx_records": json.loads(val_rec.get("mx_records_json") or "[]"),
                        "mailbox_status": str(val_rec.get("mailbox_status") or ("MAILBOX_FREEMAIL" if email_meta["email_category"] == "freemail" else "MAILBOX_DELIVERABILITY_UNKNOWN")),
                        "role_category": str(val_rec.get("role_category") or ""),
                        "source_provider": "existing_db",
                        "source_url": str(r.get("source_url") or ""),
                        "source_type": str(r.get("source_type") or "existing_db"),
                        "discovered_at_utc": str(r.get("discovered_at_utc") or ""),
                        "extractor_version": str(r.get("extractor_version") or "leadforge-v2.0"),
                        "exclusion_status": excl_status,
                        "exclusion_reason": excl_reason,
                        "review_status": "EXCLUDED" if excl_status in {"suppressed", "prior_contact"} else "PENDING_REVIEW",
                    },
                    evidence_items=ev_list,
                )
                if created:
                    imported += 1
                else:
                    updated += 1

        self.log_activity(
            "import",
            f"Reused existing DB records: {imported} added, {updated} updated, {skipped_excluded} flagged excluded",
            details={"source": str(src.name), "imported": imported, "updated": updated, "excluded": skipped_excluded},
        )
        return {"imported": imported, "updated": updated, "excluded_flagged": skipped_excluded}


def _check_exclusion(business_id: str, email_val: str, exclusions: Dict[str, set]) -> tuple[str, str]:
    em = (email_val or "").strip().lower()
    dom = em.split("@", 1)[1] if "@" in em else ""
    if em and em in exclusions["suppressed_emails"]:
        return "suppressed", f"Email '{em}' is on permanent suppression list"
    if dom and dom in exclusions["suppressed_domains"]:
        return "suppressed", f"Domain '{dom}' is on permanent suppression list"
    if em and em in exclusions["prior_emails"]:
        return "prior_contact", f"Email '{em}' has recorded prior contact"
    if business_id and business_id in exclusions["prior_businesses"]:
        return "prior_contact", f"Business '{business_id}' has recorded prior contact"
    return "clear", ""
