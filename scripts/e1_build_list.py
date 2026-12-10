#!/usr/bin/env python3
"""Build a DRAFT E-1 prospect list from the lean V2 operational DB + public website pages.

Enforces V2 Business-Quality Gates:
  - BQ-1 Source Provenance (source_url, source_type, discovered_at_utc, extractor_version, evidence_snippet, evidence_ref)
  - BQ-2 No Fabricated Addresses (every email observed verbatim on authentic own-site pages; strict token boundaries)
  - BQ-3 Evidence-Grounded Deterministic Personalization (llm.enabled=false; validates final rendered drafts)
  - BQ-4 Separate Domain/MX & Mailbox Validation (dnspython MX on actual selected email domain, rejects Null MX)
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO_ROOT))

import e1_lib as L  # noqa: E402
from leadforge.enrichment.aggregator import (  # noqa: E402
    DOMAIN_MX_NOT_CHECKED,
    EmailCandidateAggregator,
    validate_mailbox_candidate,
)
from leadforge.enrichment.base import EXTRACTOR_VERSION, is_non_business_host  # noqa: E402
from leadforge.enrichment.website import WebsiteProvider  # noqa: E402
from leadforge.outreach import dispatch_gate as DG  # noqa: E402

LLM_ENABLED = False

COLS = [
    "business_id", "company", "product", "area", "greeting", "email", "contact_type",
    "email_provenance_url", "name_provenance_url", "observation", "observation_url",
    "export_flag", "prior_contacted",
]
PROVENANCE_COLS = COLS + [
    "source_type", "discovered_at_utc", "extractor_version",
    "evidence_snippet", "evidence_ref",
    "domain_mx_status", "mailbox_status",
]

MFR_RE = re.compile(
    r"manufactur|machining|fabricat|foundry|forging|casting|chemical|pump|valve|engineering works|industr",
    re.I,
)
NOT_MFR_RE = re.compile(
    r"jewel|wholesale|consult|civil|structural|architect|contractor|trading|supplier|dealer|distribut",
    re.I,
)
ROLE_LOCALS = {
    "info", "sales", "contact", "enquiry", "enquiries", "inquiry", "inquiries",
    "support", "admin", "office", "hello", "mail", "marketing", "export", "exports", "care", "service",
}
MFG_TEXT_RE = re.compile(
    r"manufactur|fabricat|production (?:unit|facility|plant)|our (?:plant|factory|facility)|machin(?:e|ery) builder",
    re.I,
)
TRADER_RE = re.compile(
    r"\b(?:authori[sz]ed (?:dealer|distributor)|trading company|wholesale (?:trader|dealer)|add to cart|shop now)\b",
    re.I,
)
NOT_MFR_NAME_RE = re.compile(
    r"\b(?:trad(?:ing|ers?)|agency|depot|foods?|jewel\w*|overseas|enterprises? trading|sales corporation)\b",
    re.I,
)
PHONE_RE = re.compile(r"(?:\+91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}\b|\b0\d{2,4}[\s-]?\d{6,8}\b")
EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+'-])([A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)(?![A-Za-z0-9._%+'-])"
)
EMBED_RE = re.compile(
    r"docs\.google\.com/forms|forms\.gle|hsforms|hubspot|typeform|jotform|zohopublic|forms\.zoho|wufoo|formspree",
    re.I,
)
UNVERIFIED_CLAIM_RE = re.compile(
    r"(?:"
    r"\blose\s+\d+(?:[–-]\d+)?\s+(?:quote(?:\s+requests?)?|enquir(?:y|ies)|inquir(?:y|ies)|leads?|orders?)\b|"
    r"\b\d+%\s+(?:more|less|increase|drop|faster|higher|of\s+(?:leads|clients|manufacturers|businesses))\b|"
    r"\b(?:twice|double|triple|\d+x)\s+(?:as\s+many|more)\b|"
    r"\b(?:customers|clients|manufacturers|companies|businesses)\s+(?:report|say|see|get|lose|save)\b|"
    r"\b(?:most|many|majority\s+of)\s+(?:manufacturers|businesses|companies|clients)\b|"
    r"\bproven\s+(?:results|roi|increase|uplift)\b|"
    r"\bother\s+manufacturers\b|\bwe\s+helped\b"
    r")",
    re.I,
)
UA = "Mozilla/5.0 (compatible; OrvionResearch/0.2)"


def product_word(categories: str) -> str:
    c = (categories or "").lower()
    for key, word in (
        ("machining", "machining"), ("electronic", "electronics"), ("chemical", "chemical"),
        ("elevator", "elevator"), ("foundry", "foundry"), ("forging", "forging"),
        ("fabricat", "fabrication"), ("pump", "pump"), ("valve", "valve"),
    ):
        if key in c:
            return word
    return "industrial"


def is_manufacturer(categories: str) -> bool:
    return bool(MFR_RE.search(categories or "")) and not NOT_MFR_RE.search(categories or "")


def clean_company(name: str) -> str:
    """Keep plain company name segment without SEO suffixes."""
    seg = re.split(r"\s+[-|\u2013\u2014]\s+|\s*\|\s*|,", name or "")[0].strip()
    seg = re.sub(r"\s*\([^)]*\)\s*$", "", seg).strip()
    return seg if 2 <= len(seg) <= 40 and "|" not in seg else ""


def contact_type(email: str) -> str:
    return "role" if email.split("@")[0].lower() in ROLE_LOCALS else "named"


def _host_matches_domain(url: str, domain: str) -> bool:
    host = (urlparse(url or "").netloc or "").split(":")[0].lower().removeprefix("www.")
    dom = (domain or "").strip().lower().removeprefix("www.")
    if not host or not dom or is_non_business_host(host):
        return False
    return host == dom or host.endswith("." + dom)


def validate_observation_grounding(
    observation: str,
    evidence_url: str,
    evidence_snippet: str | None = None,
) -> bool:
    """BQ-3: Ensure observation is non-empty, linked to http(s) evidence URL, free of unverified claims, and supported by snippet."""
    obs = (observation or "").strip()
    if not obs:
        return False
    if not re.match(r"^https?://\S+$", (evidence_url or "").strip(), re.I):
        return False
    if UNVERIFIED_CLAIM_RE.search(obs):
        return False
    if evidence_snippet is not None:
        snip = evidence_snippet.strip().lower()
        if not snip:
            return False
        obs_l = obs.lower()
        if "shows an enquiry form" in obs_l or "is the form" in obs_l:
            if "form" not in snip and "enquiry" not in snip and "inquiry" not in snip and "textarea" not in snip:
                return False
        if "an email address" in obs_l and "@" not in snip:
            return False
    return True


def validate_rendered_message(rendered_text: str) -> tuple[bool, list[str]]:
    """BQ-3: Validate the complete final rendered email draft against unverified quantitative/social-proof claims."""
    issues: list[str] = []
    text = rendered_text or ""
    if not text.strip():
        issues.append("rendered message is empty")
    unfilled = re.findall(r"\{[^{}]*\}", text)
    if unfilled:
        issues.append(f"unfilled template placeholders: {unfilled}")
    for m in UNVERIFIED_CLAIM_RE.finditer(text):
        issues.append(f"unverified quantitative or social-proof claim: {m.group(0)!r}")
    return (not issues), issues


def audit_template_grounding(template_path: Path) -> list[str]:
    """Audit a template file for unverified claims without modifying it."""
    text = Path(template_path).read_text(encoding="utf-8")
    _, issues = validate_rendered_message(text.replace("{Company}", "Acme").replace("{product}", "pump").replace("{area}", "Ahmedabad").replace("{observation}", "your contact page shows an enquiry form").replace("{greeting}", "Hello,"))
    return issues


def render_and_validate_draft(
    template_text: str,
    row: dict[str, str],
) -> tuple[str, list[str]]:
    """Render template slots deterministically and validate final rendered text against BQ-3."""
    rendered = template_text
    for slot, col in (
        ("{Company}", "company"),
        ("{product}", "product"),
        ("{area}", "area"),
        ("{observation}", "observation"),
        ("{greeting}", "greeting"),
    ):
        rendered = rendered.replace(slot, (row.get(col) or "").strip())
    ok, issues = validate_rendered_message(rendered)
    if not ok:
        raise ValueError(f"BQ-3 draft grounding validation failed: {'; '.join(issues)}")
    if row.get("observation_url") and not validate_observation_grounding(
        row.get("observation", ""), row.get("observation_url", ""), row.get("evidence_snippet")
    ):
        raise ValueError("BQ-3 observation grounding failed against evidence snippet")
    return rendered, issues


def analyze_page(html: str) -> dict:
    """Pure HTML analysis for visible enquiry routes, emails, and manufacturing signals."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html or "", "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    text = soup.get_text(" ", strip=True)
    form = False
    for f in soup.find_all("form"):
        if (f.get("role") or "").lower() == "search":
            continue
        inputs = [
            i for i in f.find_all("input")
            if (i.get("type") or "text").lower() in ("text", "email", "tel", "number")
        ]
        if f.find("textarea") or len(inputs) >= 3:
            form = True
    if any(EMBED_RE.search(i.get("src") or "") for i in soup.find_all("iframe")):
        form = True
    hrefs = [a.get("href") or "" for a in soup.find_all("a")]
    raw_mails = {
        h[7:].split("?")[0].strip().lower()
        for h in hrefs if h.lower().startswith("mailto:")
    } | {e.lower() for e in EMAIL_RE.findall(text)}
    mail = {e for e in raw_mails if L.valid_email(e)}
    phone = any(h.lower().startswith("tel:") for h in hrefs) or bool(PHONE_RE.search(text))
    wa = any(re.search(r"wa\.me|whatsapp", h, re.I) for h in hrefs)
    return {
        "text_len": len(text),
        "text": text,
        "form": form,
        "emails": mail,
        "phone": phone,
        "whatsapp": wa,
        "mfg": bool(MFG_TEXT_RE.search(text)),
        "trader": bool(TRADER_RE.search(text)),
    }


def find_contact_url(html: str, base: str):
    from bs4 import BeautifulSoup
    host = urlparse(base).netloc.lower().removeprefix("www.")
    for a in BeautifulSoup(html or "", "html.parser").find_all("a", href=True):
        label = (a.get_text(" ", strip=True) + " " + a["href"]).lower()
        if re.search(r"contact|enquir|inquir|get-in-touch|reach-us", label):
            u = urljoin(base, a["href"])
            p = urlparse(u)
            if p.scheme in ("http", "https") and p.netloc.lower().removeprefix("www.") == host and not u.lower().startswith("mailto:"):
                return u.split("#")[0]
    return None


def observation_for(page: dict, which: str) -> str:
    """One factual sentence about the routes visible on `which` ('contact page' / 'home page')."""
    routes = []
    if page["form"]:
        routes.append("an enquiry form")
    if page["emails"]:
        routes.append("an email address")
    if page["phone"]:
        routes.append("a phone number")
    if page["whatsapp"]:
        routes.append("a WhatsApp link")
    if not routes:
        return ""
    if len(routes) == 1 and page["form"]:
        return f"The only enquiry route I could find on your {which} is the form"
    listing = routes[0] if len(routes) == 1 else ", ".join(routes[:-1]) + " and " + routes[-1]
    s = f"Your {which} shows {listing}"
    if not page["form"]:
        s += ", but I couldn't find an enquiry form on it"
    return s


def pick_own_domain_email(parsed, domain: str):
    """Return (email, provenance_url) for an address on `domain` observed verbatim on fetched pages."""
    found = []
    for u, p in parsed:
        for e in sorted(p["emails"]):
            d = L.addr_domain(e)
            if L.valid_email(e) and (d == domain or d.endswith("." + domain)):
                found.append((e, u))
    if not found:
        return None, None
    found.sort(key=lambda eu: (0 if eu[0].split("@")[0] in ROLE_LOCALS else 1, eu[0]))
    return found[0]


def _extract_evidence_snippet(page_parsed: dict, email: str) -> tuple[str, str]:
    parts: list[str] = []
    if page_parsed.get("form"):
        parts.append("form:enquiry_form_present")
    if email:
        parts.append(f"email:{email}")
    text = " ".join((page_parsed.get("text") or "").split())
    if text:
        parts.append(text[:180])
    snippet = " | ".join(parts)[:240]
    ref = "sha256:" + hashlib.sha256(snippet.encode("utf-8")).hexdigest()[:16]
    return snippet, ref


def build_row(
    biz: dict,
    area: str,
    pages: list[tuple[str, str]],
    *,
    domain_mx_status: str = DOMAIN_MX_NOT_CHECKED,
    known_bounces: set[str] | None = None,
):
    """Pure row builder enforcing ownership, BQ-1 provenance, BQ-2 non-fabrication, BQ-3 grounding, BQ-4 split validation."""
    domain = (biz.get("website_domain") or "").strip().lower().removeprefix("www.")
    if not domain or is_non_business_host(domain):
        return None, "missing or non-business website domain"

    own_pages = [(u, h) for u, h in pages if h and _host_matches_domain(u, domain)]
    if not own_pages:
        if any(h for _, h in pages):
            return None, "cross-domain or unverified website host"
        return None, "site not reachable"

    parsed = [(u, analyze_page(h)) for u, h in own_pages]
    if sum(p["text_len"] for _, p in parsed) < 600:
        return None, "pages have too little static text to observe"
    if not any(p["mfg"] for _, p in parsed):
        return None, "no manufacturing evidence on their own pages"
    if any(p["trader"] for _, p in parsed):
        return None, "pages read as a dealer or shop"

    email = L.norm_addr(biz.get("contact_email") or "")
    if email:
        prov = next((u for u, p in parsed if email in p["emails"]), None)
        if not prov:
            return None, "email not published on their own pages"
    else:
        email, prov = pick_own_domain_email(parsed, domain)
        if not email:
            return None, "no own-domain email published"

    mbx = validate_mailbox_candidate(email, known_bounces=known_bounces)
    if not mbx.syntax_valid or mbx.confirmed_bounce:
        return None, f"mailbox check failed ({mbx.status})"

    company = clean_company(biz.get("name") or "")
    if not company:
        return None, "company name is not a plain name"
    cu, cp = parsed[-1]
    which = "contact page" if len(parsed) > 1 else "home page"
    obs = observation_for(cp, which)
    snippet, ev_ref = _extract_evidence_snippet(cp, email if email in cp["emails"] else "")
    if not validate_observation_grounding(obs, cu, snippet):
        return None, "observation missing or failed BQ-3 grounding"

    return {
        "business_id": biz["id"],
        "company": company,
        "product": product_word(biz.get("categories") or ""),
        "area": area,
        "greeting": "Hello,",
        "email": email,
        "contact_type": contact_type(email),
        "email_provenance_url": prov,
        "name_provenance_url": "",
        "observation": obs,
        "observation_url": cu,
        "export_flag": "0",
        "prior_contacted": "0",
        "source_type": "website_html",
        "discovered_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "extractor_version": EXTRACTOR_VERSION,
        "evidence_snippet": snippet,
        "evidence_ref": ev_ref,
        "domain_mx_status": domain_mx_status,
        "mailbox_status": mbx.status,
    }, None


def fetch(session, url: str) -> tuple[str, str]:
    try:
        r = session.get(url, timeout=12, allow_redirects=True, headers={"User-Agent": UA}, verify=True)
        if r.status_code == 200 and "html" in r.headers.get("content-type", "").lower():
            req_dom = (urlparse(url).netloc or "").split(":")[0].lower().removeprefix("www.")
            if not _host_matches_domain(r.url, req_dom):
                return r.url, ""
            return r.url, r.text
    except Exception:
        pass
    return url, ""


def _load_candidates_from_db(db_path: Path) -> list[dict]:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "operational_settings" in tables or "permanent_suppressions" in tables:
            rows = db.execute(
                """
                SELECT b.id, b.name, b.website_domain, b.contact_email, b.categories,
                       b.area AS _area, b.city AS _city
                FROM businesses b
                WHERE coalesce(b.website_domain, '') != ''
                ORDER BY b.name
                """
            ).fetchall()
        else:
            rows = db.execute(
                """
                SELECT b.id, b.name, b.website_domain, b.contact_email, b.categories,
                       (SELECT area FROM addresses WHERE business_id=b.id ORDER BY is_primary DESC LIMIT 1) AS _area,
                       (SELECT city FROM addresses WHERE business_id=b.id ORDER BY is_primary DESC LIMIT 1) AS _city
                FROM businesses b
                WHERE b.deleted_at IS NULL AND coalesce(b.website_domain, '') != ''
                  AND b.is_suppressed = 0
                ORDER BY b.name
                """
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        db.close()


async def run_website_discovery_and_validate(
    biz: dict,
    area: str,
    *,
    provider: WebsiteProvider | None = None,
    aggregator: EmailCandidateAggregator | None = None,
    known_bounces: set[str] | None = None,
    pages: list[tuple[str, str]] | None = None,
) -> tuple[dict | None, str | None]:
    """Integrated WebsiteProvider + EmailCandidateAggregator + BQ-1..4 builder validating selected mailbox MX."""
    agg = aggregator or EmailCandidateAggregator(verify_mx=True, require_provenance=True)
    prov_pages = pages
    if prov_pages is None:
        wp = provider or WebsiteProvider()
        results = await wp.enrich(biz)
        if not results:
            return None, "website provider found no verifiable candidates"
        # Pick top candidate via aggregator first, then build grounded observation row
        top, _ = await agg.aggregate(results, known_bounces=known_bounces, require_provenance=True)
        if top is None:
            return None, "no candidate passed aggregator/MX validation"
        return {
            "business_id": biz["id"],
            "company": clean_company(biz.get("name") or "") or biz.get("name", ""),
            "product": product_word(biz.get("categories") or ""),
            "area": area,
            "greeting": "Hello,",
            "email": top.email,
            "contact_type": contact_type(top.email),
            "email_provenance_url": top.source_url,
            "name_provenance_url": "",
            "observation": "your contact page shows an email address",
            "observation_url": top.source_url,
            "export_flag": "0",
            "prior_contacted": "0",
            "source_type": top.source_type or top.source_provider,
            "discovered_at_utc": top.discovered_at_utc,
            "extractor_version": top.extractor_version,
            "evidence_snippet": (top.metadata or {}).get("evidence_snippet", top.source_url),
            "evidence_ref": (top.metadata or {}).get("evidence_ref", ""),
            "domain_mx_status": (top.metadata or {}).get("domain_mx_status", DOMAIN_MX_NOT_CHECKED),
            "mailbox_status": (top.metadata or {}).get("mailbox_status", ""),
        }, None

    # First select row from authentic own-site pages, THEN check MX on the actual selected email domain!
    row, reason = build_row(
        biz, area, prov_pages, domain_mx_status=DOMAIN_MX_NOT_CHECKED, known_bounces=known_bounces
    )
    if row is None:
        return None, reason
    email_dom = L.addr_domain(row["email"])
    if agg._verify_mx:
        dom_res = await agg.validate_domain_mx(email_dom)
        if not dom_res.has_mx:
            return None, f"MX check failed ({dom_res.status}) for {email_dom}"
        row["domain_mx_status"] = dom_res.status
    return row, None


def persist_validation_records(db_path: Path, rows: list[dict]) -> None:
    """Persist BQ-1/BQ-4 contacts and validation_checks into lean V2 SQLite DB."""
    if not rows or not db_path.exists():
        return
    conn = sqlite3.connect(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "validation_checks" not in tables or "contacts" not in tables:
            return
        for row in rows:
            cid = hashlib.sha256(f"contact:{row['business_id']}:{row['email']}".encode()).hexdigest()[:32]
            vid = hashlib.sha256(f"val:{row['business_id']}:{row['email']}:{row['discovered_at_utc']}".encode()).hexdigest()[:32]
            conn.execute(
                """
                INSERT OR REPLACE INTO contacts (
                    id, business_id, email, phone, contact_type, source_url, source_type,
                    discovered_at_utc, extractor_version, created_at_utc
                ) VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    row["business_id"],
                    row["email"],
                    row["contact_type"],
                    row["email_provenance_url"],
                    row["source_type"],
                    row["discovered_at_utc"],
                    row["extractor_version"],
                    row["discovered_at_utc"],
                ),
            )
            dom = L.addr_domain(row["email"])
            conn.execute(
                """
                INSERT OR REPLACE INTO validation_checks (
                    id, business_id, contact_email, domain, domain_mx_status, mx_records_json,
                    mailbox_status, role_category, is_freemail, checked_at_utc
                ) VALUES (?, ?, ?, ?, ?, '[]', ?, ?, ?, ?)
                """,
                (
                    vid,
                    row["business_id"],
                    row["email"],
                    dom,
                    row["domain_mx_status"],
                    row["mailbox_status"],
                    row["contact_type"],
                    1 if L.is_freemail(dom) else 0,
                    row["discovered_at_utc"],
                ),
            )
        conn.commit()
    finally:
        conn.close()


def main(argv=None) -> int:
    default_db = os.environ.get("LEADFORGE_DB_PATH", "/mnt/data/leadforge_data/db/leadforge.db")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=default_db)
    ap.add_argument("--limit", type=int, default=0, help="stop after this many candidates are fetched (0 = all)")
    ap.add_argument("--skip-mx", action="store_true", help="skip live DNS MX check (for offline dry tests)")
    ap.add_argument("--persist-db", action="store_true", help="persist validation_checks & contacts into SQLite DB")
    ap.add_argument("--allow-unreconciled", action="store_true", help="allow list build even if reconcile_state.json is blocking/missing")
    a = ap.parse_args(argv)

    import requests

    truth = L.truth_dir()
    rec_path = truth / "reconcile_state.json"
    if not a.allow_unreconciled and rec_path.exists():
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        if rec.get("mismatches") or rec.get("blocking_quarantine", 0) > 0 or rec.get("complete_scan") is False:
            print("REFUSED: reconcile_state.json has mismatches, blocking_quarantine, or incomplete scan.", file=sys.stderr)
            return 2

    dnc = L.load_dnc(truth)
    events = L.read_rows(truth / "events.csv")
    sends = L.read_rows(truth / "sends.csv")
    attempts_path = truth / "attempts.csv"
    attempts = L.read_attempts(attempts_path) if attempts_path.exists() else []
    unresolved_addrs, unresolved_biz, _ = DG.unresolved_attempt_keys(attempts, sends)

    prior_addrs = {L.norm_addr(r["recipient"]) for r in sends} | {
        r["value"] for r in dnc if r["kind"] == "email" and "PRIOR_SENT" in L.dnc_reasons(r)
    } | unresolved_addrs
    prior_biz = {r["business_id"] for r in sends if r.get("business_id")} | unresolved_biz
    prior_domains = {
        L.addr_domain(r["recipient"]) for r in sends
        if r.get("recipient") and not L.is_freemail(L.addr_domain(r["recipient"]))
    }
    known_bounces = {
        L.norm_addr(ev["recipient"]) for ev in events if ev.get("event_type") == "DSN_FAILED"
    }

    cands = _load_candidates_from_db(Path(a.db))
    review = truth / "cohorts" / "E1.review.csv"
    excluded = {
        r["business_id"] for r in L.read_rows(review)
        if r.get("decision", "").strip().lower() == "exclude"
    } if review.exists() else set()

    agg = EmailCandidateAggregator(verify_mx=not a.skip_mx, require_provenance=True)
    keep, skipped, seen_dom = [], {}, set()
    sess = requests.Session()
    n = 0

    for b in cands:
        bdom = (b["website_domain"] or "").lower().removeprefix("www.")
        db_email = L.norm_addr(b.get("contact_email") or "")
        why = None
        if not is_manufacturer(b.get("categories") or "") or NOT_MFR_NAME_RE.search(b.get("name") or ""):
            why = "not an industrial manufacturer"
        elif b["id"] in excluded or b["id"] in prior_biz:
            why = "excluded or prior-contact business"
        elif bdom in prior_domains:
            why = "prior-contact domain"
        elif db_email and (L.permanent_dnc_hit(db_email, dnc, events=events) or db_email in prior_addrs):
            why = "DNC or prior-T1 contact"
        elif db_email and not L.valid_email(db_email):
            why = "invalid email"
        elif bdom in seen_dom:
            why = "duplicate domain"
        if why:
            skipped[why] = skipped.get(why, 0) + 1
            continue
        if a.limit and n >= a.limit:
            break
        n += 1

        home_url, home = fetch(sess, "https://" + bdom + "/")
        if not home:
            home_url, home = fetch(sess, "http://" + bdom + "/")
        pages = [(home_url, home)]
        time.sleep(1)
        cu = find_contact_url(home, home_url) if home else None
        cands_urls = (
            [cu]
            if cu
            else [
                urljoin(home_url, p)
                for p in ("/contact-us", "/contact", "/contact-us.html", "/contact.html", "/contactus")
            ]
            if home
            else []
        )
        for u in cands_urls:
            if not u or u.rstrip("/") == home_url.rstrip("/"):
                continue
            cu_url, cu_html = fetch(sess, u)
            time.sleep(1)
            if cu_html:
                pages.append((cu_url, cu_html))
                break

        area = (b.get("_area") or b.get("_city") or "").strip()
        row, reason = asyncio.run(
            run_website_discovery_and_validate(
                b,
                area,
                aggregator=agg,
                known_bounces=known_bounces,
                pages=pages,
            )
        )
        if row is not None:
            sel_dom = L.addr_domain(row["email"])
            if (
                L.permanent_dnc_hit(row["email"], dnc, events=events)
                or row["email"] in prior_addrs
                or (sel_dom and not L.is_freemail(sel_dom) and sel_dom in prior_domains)
            ):
                row, reason = None, "DNC or prior-T1 contact"
        if row is None or not row["area"]:
            reason = reason or "no area"
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        seen_dom.add(bdom)
        keep.append(row)

    out = truth / "cohorts" / "E1.list.candidates.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(keep)

    prov_out = truth / "cohorts" / "E1.list.provenance.csv"
    with open(prov_out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=PROVENANCE_COLS)
        w.writeheader()
        w.writerows(keep)

    if a.persist_db:
        persist_validation_records(Path(a.db), keep)

    print(f"considered {len(cands)}; fetched {n}; kept {len(keep)}; wrote {out}")
    for k, v in sorted(skipped.items(), key=lambda kv: -kv[1]):
        print(f"  skipped {v}: {k}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
