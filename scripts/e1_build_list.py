#!/usr/bin/env python3
"""Build a DRAFT E-1 prospect list from the lean V2 operational DB + public website pages.

Enforces V2 Business-Quality Gates:
  - BQ-1 Source Provenance (source_url, source_type, discovered_at_utc, extractor_version)
  - BQ-2 No Fabricated Addresses (every email observed verbatim on fetched pages)
  - BQ-3 Evidence-Grounded Deterministic Personalization (llm.enabled=false; rejects unverified claims)
  - BQ-4 Separate Domain/MX & Mailbox Validation (dnspython MX, no A-record fallback)
"""

from __future__ import annotations

import argparse
import asyncio
import csv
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
from leadforge.enrichment.base import EXTRACTOR_VERSION  # noqa: E402

LLM_ENABLED = False

COLS = [
    "business_id", "company", "product", "area", "greeting", "email", "contact_type",
    "email_provenance_url", "name_provenance_url", "observation", "observation_url",
    "export_flag", "prior_contacted",
]
PROVENANCE_COLS = COLS + [
    "source_type", "discovered_at_utc", "extractor_version",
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
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
EMBED_RE = re.compile(
    r"docs\.google\.com/forms|forms\.gle|hsforms|hubspot|typeform|jotform|zohopublic|forms\.zoho|wufoo|formspree",
    re.I,
)
UNVERIFIED_CLAIM_RE = re.compile(
    r"(?:\blose\s+\d+(?:-\d+)?\s+(?:quote|enquir|inquir|lead|order)s?\b|"
    r"\b\d+%\s+(?:more|less|increase|drop|of\s+(?:leads|clients|manufacturers))\b|"
    r"\bother\s+manufacturers\b|\bwe\s+helped\b)",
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


def validate_observation_grounding(observation: str, evidence_url: str) -> bool:
    """BQ-3: Ensure observation is non-empty, linked to http(s) evidence URL, and free of unverified claims."""
    if not (observation or "").strip():
        return False
    if not re.match(r"^https?://\S+$", (evidence_url or "").strip(), re.I):
        return False
    if UNVERIFIED_CLAIM_RE.search(observation):
        return False
    return True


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
    mail = {
        h[7:].split("?")[0].strip().lower()
        for h in hrefs if h.lower().startswith("mailto:")
    } | {e.lower() for e in EMAIL_RE.findall(text)}
    phone = any(h.lower().startswith("tel:") for h in hrefs) or bool(PHONE_RE.search(text))
    wa = any(re.search(r"wa\.me|whatsapp", h, re.I) for h in hrefs)
    return {
        "text_len": len(text),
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


def build_row(
    biz: dict,
    area: str,
    pages: list[tuple[str, str]],
    *,
    domain_mx_status: str = DOMAIN_MX_NOT_CHECKED,
    known_bounces: set[str] | None = None,
):
    """Pure row builder enforcing BQ-1 provenance, BQ-2 non-fabrication, BQ-3 grounding, BQ-4 split validation."""
    parsed = [(u, analyze_page(h)) for u, h in pages if h]
    if not parsed:
        return None, "site not reachable"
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
        domain = (biz.get("website_domain") or "").lower().removeprefix("www.")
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
    if not validate_observation_grounding(obs, cu):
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
        "domain_mx_status": domain_mx_status,
        "mailbox_status": mbx.status,
    }, None


def fetch(session, url: str) -> tuple[str, str]:
    try:
        r = session.get(url, timeout=12, allow_redirects=True, headers={"User-Agent": UA}, verify=True)
        if r.status_code == 200 and "html" in r.headers.get("content-type", "").lower():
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
            # Lean V2 operational schema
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


def main(argv=None) -> int:
    default_db = os.environ.get("LEADFORGE_DB_PATH", "/mnt/data/leadforge_data/db/leadforge.db")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=default_db)
    ap.add_argument("--limit", type=int, default=0, help="stop after this many candidates are fetched (0 = all)")
    ap.add_argument("--skip-mx", action="store_true", help="skip live DNS MX check (for offline dry tests)")
    a = ap.parse_args(argv)

    import requests

    truth = L.truth_dir()
    dnc = L.load_dnc(truth)
    events = L.read_rows(truth / "events.csv") if (truth / "events.csv").exists() else []
    sends = L.read_rows(truth / "sends.csv") if (truth / "sends.csv").exists() else []
    prior_addrs = {L.norm_addr(r["recipient"]) for r in sends} | {
        r["value"] for r in dnc if r["kind"] == "email" and "PRIOR_SENT" in L.dnc_reasons(r)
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
        elif b["id"] in excluded:
            why = "excluded in human review"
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

        dom_mx_status = DOMAIN_MX_NOT_CHECKED
        if not a.skip_mx:
            dom_res = asyncio.run(agg.validate_domain_mx(bdom))
            dom_mx_status = dom_res.status
            if not dom_res.has_mx:
                skipped[f"MX check failed ({dom_mx_status})"] = skipped.get(f"MX check failed ({dom_mx_status})", 0) + 1
                continue

        row, reason = build_row(
            b,
            (b.get("_area") or b.get("_city") or "").strip(),
            pages,
            domain_mx_status=dom_mx_status,
            known_bounces=known_bounces,
        )
        if row is not None and (
            L.permanent_dnc_hit(row["email"], dnc, events=events) or row["email"] in prior_addrs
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

    print(f"considered {len(cands)}; fetched {n}; kept {len(keep)}; wrote {out}")
    for k, v in sorted(skipped.items(), key=lambda kv: -kv[1]):
        print(f"  skipped {v}: {k}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
