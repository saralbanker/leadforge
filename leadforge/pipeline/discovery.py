"""Phase 1 — Permitted public IndiaMART discovery, website enrichment and qualification.

Reuses existing repository helpers (`normalizer`, `enrichment.aggregator`,
`enrichment.website`, `outreach.content_classifier`). Never bypasses access
restrictions or CAPTCHAs, never fabricates contacts/ratings, and keeps MX
availability strictly distinct from confirmed mailbox validity.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
from pathlib import Path
import re
import sqlite3
from typing import Any, Dict, List, Optional, Sequence
import urllib.parse

from bs4 import BeautifulSoup
import httpx

from leadforge.enrichment.aggregator import (
    DOMAIN_MX_NOT_CHECKED,
    EmailCandidateAggregator,
    IGNORED_EMAIL_DOMAINS,
    MAILBOX_DELIVERABILITY_UNKNOWN,
    MAILBOX_FREEMAIL,
    MAILBOX_ROLE_UNMONITORED,
    MAILBOX_SYNTAX_INVALID,
    _FREEMAIL_DOMAINS,
    classify_role_category,
    validate_mailbox_candidate,
)
from leadforge.enrichment.base import EXTRACTOR_VERSION, is_non_business_host
from leadforge.enrichment.website import _BLOCKED_IP_PATTERNS, _hosts_match_same_business
from leadforge.normalizer import (
    canonical_phone,
    is_valid_recipient_email,
    normalize_domain,
    normalize_email,
    normalize_phone,
)
from leadforge.outreach.content_classifier import classify_scraped_content, sanitize_scraped_text
from leadforge.outreach.discovery import GENERIC_EMAILS_IGNORE

from .workspace import WorkspaceStore, evidence_sha256, normalize_business_name_key, utc_now

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

AHMEDABAD_AREA_KEYWORDS = frozenset({
    "ahmedabad", "amdavad", "gidc", "vatva", "naroda", "odhav", "changodar",
    "sanand", "kathwada", "bavla", "narol", "nikol", "rakhiyal", "bapunagar",
    "asarwa", "makarba", "prahladnagar", "prahlad nagar", "sg highway",
    "s.g. highway", "ashram road", "navrangpura", "bopal", "sarkhej",
    "bakrol", "moraiya", "dholka", "kalol", "santej", "chhatral",
    "amraiwadi", "behampura", "danilimda", "isanpur", "maninagar",
    "ghatlodia", "chandkheda", "motera", "vasna", "paldi", "ellisbridge",
    "sabarmati", "kubernagar", "rakhial", "singarva", "memco", "gujarat",
})

OUTSIDE_CITY_KEYWORDS = frozenset({
    "mumbai", "pune", "delhi", "new delhi", "bengaluru", "bangalore", "chennai",
    "hyderabad", "kolkata", "jaipur", "rajkot", "surat", "vadodara", "baroda",
    "noida", "gurgaon", "gurugram", "faridabad", "ludhiana", "coimbatore", "indore",
})

FREEMAIL_PROVIDER_MAP = {
    "gmail.com": "gmail",
    "yahoo.com": "yahoo",
    "yahoo.co.in": "yahoo",
    "yahoo.in": "yahoo",
    "hotmail.com": "outlook",
    "outlook.com": "outlook",
    "live.com": "outlook",
    "rediffmail.com": "rediffmail",
    "icloud.com": "icloud",
    "proton.me": "proton",
    "protonmail.com": "proton",
    "aol.com": "aol",
}

_ACCESS_BLOCK_PATTERNS = re.compile(
    r"(captcha|recaptcha|hcaptcha|cf-turnstile|verify you are human|access denied|"
    r"request blocked|unusual traffic|bot detection|just a moment\.\.\.)",
    re.IGNORECASE,
)

_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+'-])([A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)(?![A-Za-z0-9._%+'-])"
)
_PIN_RE = re.compile(r"\b(\d{6})\b")
_CONTACT_LINK_RE = re.compile(r"/(contact|contact-us|about|about-us|reach-us|products|product)", re.IGNORECASE)
_OWNER_ROLE = r"(?:business owner|owner|co[- ]?founder|founder|proprietor)"
_PHONE_LABEL = r"(?:phone|mobile|tel(?:ephone)?)(?:\s+(?:no\.?|number))?"
_OWNER_NAME = r"[^\W\d_](?:[^\W\d_]|[ .'’\-]){0,69}"
_OWNER_PHONE_RE = re.compile(
    rf"(?:{_OWNER_ROLE}(?:['’]s)?\s+{_PHONE_LABEL}"
    rf"|(?:{_OWNER_ROLE}\s*:\s*{_OWNER_NAME}|{_OWNER_NAME}\s*\({_OWNER_ROLE}\))"
    rf"\s*[|,;–—-]\s*{_PHONE_LABEL})"
    r"\s*[:–—-]?\s*(?P<phone>\+?\(?[0-9][0-9 ().-]{5,28}[0-9])",
    re.IGNORECASE,
)
_CONTACT_BLOCKS = ("p", "li", "tr", "div", "address", "dd")


def classify_email_category(email: str) -> Dict[str, Any]:
    """Categorize an email as corporate, freemail (with provider), or missing."""
    cleaned = normalize_email(email or "")
    if not cleaned or "@" not in cleaned:
        return {"email_category": "missing", "freemail_provider": "", "review_required": False}
    domain = cleaned.split("@", 1)[1].lower()
    if domain in _FREEMAIL_DOMAINS:
        provider = FREEMAIL_PROVIDER_MAP.get(domain, domain.split(".")[0])
        return {"email_category": "freemail", "freemail_provider": provider, "review_required": True}
    return {"email_category": "corporate", "freemail_provider": "", "review_required": False}


def classify_ahmedabad_geography(
    *,
    city: str = "",
    area: str = "",
    address: str = "",
    pin_prefixes: Sequence[str] = ("380", "382"),
) -> str:
    """Classify a prospect's Ahmedabad geography without guessing.

    Specific `area`/`address` evidence (PIN codes or city names) takes precedence
    over the search query `city`, because directory searches for Ahmedabad often
    include out-of-city suppliers.
    """
    specific = " ".join([area or "", address or ""]).lower()
    combined = " ".join([city or "", specific]).lower()
    if not combined.strip():
        return "ahmedabad_uncertain"

    # Specific PIN code in address is the strongest signal
    specific_pins = _PIN_RE.findall(specific)
    if specific_pins:
        if any(any(pin.startswith(p) for p in pin_prefixes) for pin in specific_pins):
            return "ahmedabad_confirmed"
        return "outside_ahmedabad"

    # Specific city name in address overrides a generic search-query city
    if specific.strip():
        if any(re.search(rf"\b{re.escape(kw)}\b", specific) for kw in ("ahmedabad", "amdavad")):
            return "ahmedabad_confirmed"
        if any(re.search(rf"\b{re.escape(oc)}\b", specific) for oc in OUTSIDE_CITY_KEYWORDS):
            return "outside_ahmedabad"
        if any(kw in specific for kw in (AHMEDABAD_AREA_KEYWORDS - {"gujarat"})):
            return "ahmedabad_confirmed"

    city_l = (city or "").strip().lower()
    if city_l in {"ahmedabad", "amdavad"}:
        return "ahmedabad_confirmed"
    if any(re.search(rf"\b{re.escape(oc)}\b", city_l) for oc in OUTSIDE_CITY_KEYWORDS):
        return "outside_ahmedabad"

    return "ahmedabad_uncertain"


def load_exclusions(
    *,
    operational_db: Optional[str | Path] = None,
    source_db: Optional[str | Path] = None,
) -> Dict[str, set]:
    """Load permanent suppressions and prior contacts read-only from SQLite stores."""
    result: Dict[str, set] = {
        "suppressed_emails": set(),
        "suppressed_domains": set(),
        "prior_emails": set(),
        "prior_businesses": set(),
    }
    for db_path in (operational_db, source_db):
        if not db_path:
            continue
        p = Path(db_path).resolve()
        if not p.exists():
            continue
        try:
            with closing(sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, timeout=3.0)) as conn:
                conn.row_factory = sqlite3.Row
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "permanent_suppressions" in tables:
                    for r in conn.execute("SELECT kind, value FROM permanent_suppressions"):
                        val = str(r["value"] or "").strip().lower()
                        if r["kind"] == "email" and val:
                            result["suppressed_emails"].add(val)
                        elif r["kind"] == "domain" and val:
                            result["suppressed_domains"].add(val)
                if "prior_contacts" in tables:
                    for r in conn.execute("SELECT business_id, recipient FROM prior_contacts"):
                        em = str(r["recipient"] or "").strip().lower()
                        biz = str(r["business_id"] or "").strip()
                        if em:
                            result["prior_emails"].add(em)
                        if biz:
                            result["prior_businesses"].add(biz)
                if "acceptances" in tables and "messages" in tables:
                    for r in conn.execute(
                        "SELECT m.business, m.recipient FROM messages m JOIN acceptances a ON m.id=a.message_id"
                    ):
                        em = str(r["recipient"] or "").strip().lower()
                        biz = str(r["business"] or "").strip()
                        if em:
                            result["prior_emails"].add(em)
                        if biz:
                            result["prior_businesses"].add(biz)
        except sqlite3.Error:
            continue
    return result


def build_indiamart_url(category: str, city: str = "Ahmedabad") -> str:
    """Build permitted public IndiaMART directory URL."""
    clean_city = re.sub(r"[^a-z0-9]+", "-", (city or "ahmedabad").strip().lower()).strip("-") or "ahmedabad"
    clean_cat = (category or "").strip()
    slug_map = {
        "industrial boilers": "industrial-boilers",
        "boiler manufacturer": "industrial-boilers",
        "boilers": "industrial-boilers",
        "industrial valves": "industrial-valves",
        "valve manufacturer": "industrial-valves",
        "chemical manufacturers": "industrial-chemicals",
        "chemical manufacturer": "industrial-chemicals",
        "chemicals": "industrial-chemicals",
        "fabrication works": "fabrication-work",
        "cnc machining & precision components": "cnc-machined-components",
        "cnc machining": "cnc-machined-components",
        "plastic manufacturers": "plastic-products",
    }
    slug = slug_map.get(clean_cat.lower())
    if slug:
        return f"https://dir.indiamart.com/{clean_city}/{slug}.html"
    q = urllib.parse.quote(f"{clean_cat} {city}".strip())
    return f"https://dir.indiamart.com/search.mp?ss={q}"


def _is_access_blocked(status_code: int, html: str) -> Optional[str]:
    if status_code in (403, 429, 503):
        return f"HTTP {status_code} access restriction returned by source"
    if status_code >= 400:
        return f"HTTP {status_code} error returned by source"
    if html and len(html) < 50000 and _ACCESS_BLOCK_PATTERNS.search(html):
        # Avoid false positives on huge legitimate directory pages mentioning words in scripts
        text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)[:2000]
        if _ACCESS_BLOCK_PATTERNS.search(text):
            return "Source returned anti-bot/CAPTCHA challenge; stopping without bypassing"
    return None


def parse_indiamart_html(html: str, *, source_url: str, city: str, category: str, limit: int = 30) -> List[Dict[str, Any]]:
    """Parse public IndiaMART directory HTML into raw provenance-attached records.

    Does NOT fabricate ratings, reviews, or emails.
    """
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.find_all(
        lambda tag: tag.name in ("article", "div", "li")
        and any(
            k in " ".join(tag.get("class") or []).lower()
            for k in ("lst_cl", "pcard2", "product-card", "template7-product-card", "g-card", "res-card", "card")
        )
    )
    if not cards:
        cards = soup.find_all("div", attrs={"data-click": True})

    non_company_words = {
        "website", "visit website", "click here", "view details", "view catalog",
        "company profile", "get best quote", "call now", "contact supplier", "view more",
    }
    now = utc_now()
    seen_names: set[str] = set()
    records: List[Dict[str, Any]] = []

    for card in cards:
        if len(records) >= limit:
            break

        name_el = (
            card.find(class_=re.compile(r"(seller-name|company-name|c-name|cnm|cncf1|gp-name|org)", re.IGNORECASE))
            or card.find(["h2", "h3", "h4"])
        )
        name = " ".join((name_el.get_text(" ", strip=True) if name_el else "").split())

        external_url = ""
        profile_url = ""
        for a in card.find_all("a", href=True):
            href = str(a["href"]).strip()
            txt = " ".join(a.get_text(" ", strip=True).split())
            if href.startswith("/"):
                href = urllib.parse.urljoin("https://dir.indiamart.com", href)
            if not href.startswith(("http://", "https://")):
                continue
            host = (urllib.parse.urlparse(href).netloc or "").lower().removeprefix("www.")
            if "indiamart.com" in host:
                if not profile_url and not any(x in href for x in ("proddetail", "search.mp", "/impcat/", "dir.indiamart")):
                    profile_url = href
                    if (not name or name.lower() in non_company_words) and len(txt) > 2 and txt.lower() not in non_company_words:
                        name = txt
            elif not is_non_business_host(host) and "imimg.com" not in host:
                if not external_url:
                    external_url = href

        if not name or len(name) < 3 or name.lower() in non_company_words:
            continue
        norm_key = normalize_business_name_key(name)
        if not norm_key or norm_key in seen_names:
            continue
        seen_names.add(norm_key)

        # Phone extraction (no fabrication)
        phone = ""
        tel = card.find("a", href=re.compile(r"^tel:", re.IGNORECASE))
        if tel:
            phone = normalize_phone(str(tel["href"]).replace("tel:", "").strip())
        if not phone:
            for m in re.findall(r"(?:(?:\+|0{0,2})91[\s-]?)?([6-9]\d{9})\b", card.get_text(" ")):
                if canonical_phone(m):
                    phone = f"+91{m}"
                    break

        # Location / address
        loc_el = card.find(class_=re.compile(r"(location|city|locality|address|cty|loc)", re.IGNORECASE))
        address = " ".join((loc_el.get_text(" ", strip=True) if loc_el else "").split())

        # Product mentions (grounded directly from card text)
        products: List[str] = []
        for p_el in card.find_all(class_=re.compile(r"(prd|product|title|desc|item)", re.IGNORECASE)):
            pt = " ".join(p_el.get_text(" ", strip=True).split())
            if 3 <= len(pt) <= 80 and pt.lower() != name.lower() and pt not in products:
                products.append(pt)
            if len(products) >= 5:
                break

        # Email if publicly listed on card (rare, never fabricated)
        public_email = ""
        mailto = card.find("a", href=re.compile(r"^mailto:", re.IGNORECASE))
        if mailto:
            m = re.search(r"mailto:([A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)", str(mailto["href"]), re.IGNORECASE)
            if m:
                cand = normalize_email(m.group(1))
                if is_valid_recipient_email(cand)[0] and cand not in GENERIC_EMAILS_IGNORE:
                    public_email = cand

        card_snippet = " ".join(card.get_text(" ", strip=True).split())[:300]
        website_domain = normalize_domain(external_url) if external_url else ""

        records.append({
            "name": name,
            "normalized_name": norm_key,
            "category": category,
            "city": city,
            "area": address,
            "address": address,
            "phone": phone,
            "website_url": external_url,
            "website_domain": website_domain,
            "has_website": bool(website_domain),
            "indiamart_url": profile_url,
            "contact_email": public_email,
            "products": products,
            "source_provider": "indiamart",
            "source_url": profile_url or source_url,
            "source_type": "indiamart_public_listing",
            "discovered_at_utc": now,
            "extractor_version": EXTRACTOR_VERSION,
            "evidence_snippet": card_snippet,
            "evidence_ref": evidence_sha256(f"{profile_url or source_url}|{card_snippet}"),
        })

    return records


async def discover_indiamart_public(
    *,
    city: str = "Ahmedabad",
    category: str = "Industrial Boilers",
    limit: int = 20,
    timeout_seconds: float = 10.0,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Fetch public IndiaMART listings safely. Returns explicit status on block/error."""
    url = build_indiamart_url(category, city)
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(headers=HEADERS, timeout=timeout_seconds, follow_redirects=True, verify=True)
    try:
        resp = await client.get(url)
        block_reason = _is_access_blocked(resp.status_code, resp.text)
        if block_reason:
            return {
                "status": "blocked",
                "source_url": url,
                "error": block_reason,
                "records": [],
            }
        records = parse_indiamart_html(resp.text, source_url=str(resp.url or url), city=city, category=category, limit=limit)
        return {
            "status": "ok" if records else "empty",
            "source_url": str(resp.url or url),
            "error": None if records else "No matching public listings parsed from page",
            "records": records,
        }
    except Exception as exc:
        return {
            "status": "error",
            "source_url": url,
            "error": f"{type(exc).__name__}: {exc}",
            "records": [],
        }
    finally:
        if owns_client and client is not None:
            await client.aclose()


def _extract_owner_phone_evidence(soup: BeautifulSoup, url: str) -> List[Dict[str, Any]]:
    evidence: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for block in soup.find_all(_CONTACT_BLOCKS):
        if block.find(_CONTACT_BLOCKS) or block.has_attr("hidden") or block.find_parent(attrs={"hidden": True}):
            continue
        text = " ".join(block.get_text(" ", strip=True).split())
        match = _OWNER_PHONE_RE.fullmatch(text)
        if not match:
            continue
        raw_phone = match["phone"]
        canonical = canonical_phone(raw_phone)
        if not 8 <= len(canonical) <= 15 or canonical in seen:
            continue
        seen.add(canonical)
        snippet = sanitize_scraped_text(text)[:300]
        evidence.append({
            "kind": "owner_phone_provenance",
            "source_provider": "official_website",
            "source_url": url,
            "snippet": snippet,
            "evidence_ref": evidence_sha256(f"{url}|{canonical}|{snippet}"),
            "metadata": {"phone": normalize_phone(raw_phone)},
        })
    return evidence


def _extract_page_observations(html: str, url: str) -> Dict[str, Any]:
    """Extract compact emails, product headings, and sanitized snippet from HTML."""
    soup = BeautifulSoup(html, "html.parser")
    title = " ".join((soup.title.get_text(" ", strip=True) if soup.title else "").split())[:140]
    meta_desc = ""
    meta_tag = soup.find("meta", attrs={"name": re.compile(r"^description$", re.IGNORECASE)})
    if meta_tag and meta_tag.get("content"):
        meta_desc = " ".join(str(meta_tag["content"]).split())[:240]

    for noise in soup(["script", "style", "noscript", "svg"]):
        noise.decompose()

    raw_text = " ".join(soup.get_text(" ", strip=True).split())
    emails: List[Dict[str, Any]] = []
    seen_em: set[str] = set()

    def _add_email(em_raw: str, source_type: str) -> None:
        em = normalize_email(em_raw)
        if not em or em in seen_em or not is_valid_recipient_email(em)[0]:
            return
        if em in GENERIC_EMAILS_IGNORE:
            return
        dom = em.split("@", 1)[1].lower()
        if dom in IGNORED_EMAIL_DOMAINS or is_non_business_host(dom):
            return
        seen_em.add(em)
        idx = raw_text.lower().find(em.lower())
        snip = raw_text[max(0, idx - 60) : idx + len(em) + 60] if idx >= 0 else raw_text[:180]
        snip = sanitize_scraped_text(snip)[:300]
        emails.append({
            "email": em,
            "source_type": source_type,
            "source_url": url,
            "snippet": snip,
            "evidence_ref": evidence_sha256(f"{url}|{source_type}|{em}|{snip}"),
        })

    for link in soup.find_all("a", href=re.compile(r"^mailto:", re.IGNORECASE)):
        target = str(link["href"])[7:].partition("?")[0]
        if is_valid_recipient_email(target)[0]:
            _add_email(target, "website_mailto")

    for m in _EMAIL_RE.findall(raw_text):
        _add_email(m, "website_body_text")

    headings: List[str] = []
    for h in soup.find_all(["h1", "h2", "h3"]):
        ht = sanitize_scraped_text(" ".join(h.get_text(" ", strip=True).split()))
        if 4 <= len(ht) <= 90 and ht not in headings:
            headings.append(ht)
        if len(headings) >= 6:
            break

    subpages: List[str] = []
    base_host = (urllib.parse.urlparse(url).netloc or "").lower()
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if _CONTACT_LINK_RE.search(href):
            full = urllib.parse.urljoin(url, href)
            if (urllib.parse.urlparse(full).netloc or "").lower() == base_host and full not in subpages:
                subpages.append(full)
        if len(subpages) >= 3:
            break

    summary_text = sanitize_scraped_text(" | ".join(p for p in [title, meta_desc, " ; ".join(headings[:4])] if p))
    classification = classify_scraped_content(summary_text or raw_text[:600])
    return {
        "url": url,
        "title": title,
        "meta_description": meta_desc,
        "headings": headings,
        "emails": emails,
        "owner_phone_evidence": _extract_owner_phone_evidence(soup, url),
        "subpages": subpages,
        "summary_text": summary_text,
        "content_classification": classification.classification,
        "content_usable": classification.is_usable,
        "evidence_ref": evidence_sha256(f"{url}|{summary_text or raw_text[:200]}"),
    }


async def enrich_official_website(
    website_url: str,
    *,
    timeout_seconds: float = 8.0,
    max_subpages: int = 2,
    check_mx: bool = False,
    mx_aggregator: Optional[EmailCandidateAggregator] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Crawl official website safely (SSRF & redirect guarded) and extract email/evidence."""
    raw = (website_url or "").strip()
    if not raw:
        return {"status": "no_website", "emails": [], "observations": [], "error": None}
    target = raw if raw.startswith(("http://", "https://")) else f"https://{raw}"
    parsed = urllib.parse.urlparse(target)
    host = (parsed.netloc or "").split(":")[0].lower()
    if not host or is_non_business_host(host):
        return {"status": "skipped_platform", "emails": [], "observations": [], "error": "Platform/aggregator host skipped"}
    if _BLOCKED_IP_PATTERNS.match(host):
        return {"status": "blocked_ssrf", "emails": [], "observations": [], "error": f"Blocked private/local host: {host}"}

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(headers=HEADERS, timeout=timeout_seconds, follow_redirects=True, verify=True)

    observations: List[Dict[str, Any]] = []
    emails: List[Dict[str, Any]] = []
    visited: set[str] = set()
    error: Optional[str] = None

    try:
        queue = [target]
        while queue and len(visited) <= max_subpages:
            cur = queue.pop(0)
            if cur in visited:
                continue
            visited.add(cur)
            resp = await client.get(cur)
            final_url = str(resp.url or cur)
            if not _hosts_match_same_business(cur, final_url):
                error = f"Rejected cross-domain redirect to {final_url}"
                continue
            block = _is_access_blocked(resp.status_code, resp.text)
            if block:
                if not observations:
                    return {"status": "blocked", "emails": [], "observations": [], "error": block}
                continue
            obs = _extract_page_observations(resp.text, final_url)
            observations.append(obs)
            for em in obs["emails"]:
                emails.append(em)  # Preserve corroboration across pages and alternative contacts.
            if len(visited) == 1:
                for sub in obs["subpages"][:max_subpages]:
                    if sub not in visited and sub not in queue:
                        queue.append(sub)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        if owns_client and client is not None:
            await client.aclose()

    domain = normalize_domain(target)

    def _rank(e: Dict[str, Any]) -> tuple:
        cat = classify_email_category(e["email"])
        role = classify_role_category(e["email"])
        role_score = {"preferred": 3, "person": 2, "generic": 1, "other": 1, "unmonitored": -1}.get(role, 0)
        return (
            int(e["email"].split("@")[-1] == domain),
            0 if cat["email_category"] == "corporate" else -1,
            1 if e["source_type"] == "website_mailto" else 0,
            role_score,
            1 if "contact" in e["source_url"].lower() else 0,
        )

    emails.sort(key=_rank, reverse=True)
    mx_status = DOMAIN_MX_NOT_CHECKED
    mx_records: List[str] = []
    mailbox_status = MAILBOX_DELIVERABILITY_UNKNOWN
    role_category = ""
    best_email = emails[0]["email"] if emails else ""
    if best_email:
        mbx = validate_mailbox_candidate(best_email)
        role_category = mbx.role_category
        if not mbx.syntax_valid:
            mailbox_status = MAILBOX_SYNTAX_INVALID
        elif mbx.role_category == "unmonitored":
            mailbox_status = MAILBOX_ROLE_UNMONITORED
        elif mbx.is_freemail:
            mailbox_status = MAILBOX_FREEMAIL
        else:
            mailbox_status = MAILBOX_DELIVERABILITY_UNKNOWN
        if check_mx:
            agg = mx_aggregator or EmailCandidateAggregator(verify_mx=True)
            dom_res = await agg.validate_domain_mx(best_email.split("@", 1)[1])
            mx_status = dom_res.status
            mx_records = list(dom_res.mx_records)

    status = "ok" if observations else ("error" if error else "empty")
    return {
        "status": status,
        "best_email": best_email,
        "emails": emails,
        "domain_mx_status": mx_status,
        "mx_records": mx_records,
        "mailbox_status": mailbox_status,
        "role_category": role_category,
        "observations": observations,
        "error": error,
    }


def qualify_and_stage_prospect(
    store: WorkspaceStore,
    raw: Dict[str, Any],
    *,
    exclusions: Dict[str, set],
    existing_keys: Dict[str, set],
    enrichment: Optional[Dict[str, Any]] = None,
    pin_prefixes: Sequence[str] = ("380", "382"),
) -> tuple[Dict[str, Any], str]:
    """Qualify one discovery record and stage it in SQLite for review (never authorizes sending).

    Returns (prospect_record, outcome) where outcome is one of:
    'staged', 'duplicate', 'excluded', 'outside_ahmedabad'.
    """
    name = str(raw.get("name") or "").strip()
    norm_name = raw.get("normalized_name") or normalize_business_name_key(name)
    web_domain = normalize_domain(str(raw.get("website_domain") or raw.get("website_url") or ""))
    canon_phone = canonical_phone(str(raw.get("phone") or ""))
    candidate = (enrichment or {}).get("best_email") or raw.get("contact_email") or ""
    email_val = normalize_email(candidate) if is_valid_recipient_email(candidate)[0] else ""

    biz_id = str(raw.get("business_id") or "")
    if not biz_id:
        seed = web_domain or canon_phone or norm_name
        biz_id = "im_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]

    # Duplicate check against existing workspace records
    is_dup = (
        biz_id in existing_keys["business_ids"]
        or (norm_name and norm_name in existing_keys["normalized_names"])
        or (web_domain and web_domain in existing_keys["domains"])
        or (canon_phone and canon_phone in existing_keys["phones"])
        or (email_val and email_val in existing_keys["emails"])
    )

    geo_status = classify_ahmedabad_geography(
        city=str(raw.get("city") or ""),
        area=str(raw.get("area") or ""),
        address=str(raw.get("address") or ""),
        pin_prefixes=pin_prefixes,
    )

    email_meta = classify_email_category(email_val)
    mbx_status = (enrichment or {}).get("mailbox_status") or (
        MAILBOX_FREEMAIL if email_meta["email_category"] == "freemail" else MAILBOX_DELIVERABILITY_UNKNOWN
    )
    mx_status = (enrichment or {}).get("domain_mx_status") or DOMAIN_MX_NOT_CHECKED
    mx_records = list((enrichment or {}).get("mx_records") or [])
    role_category = (enrichment or {}).get("role_category") or (classify_role_category(email_val) if email_val else "")

    # Check historical exclusions
    excl_status = "clear"
    excl_reason = ""
    em_dom = email_val.split("@", 1)[1] if "@" in email_val else ""
    if email_val and email_val in exclusions["suppressed_emails"]:
        excl_status, excl_reason = "suppressed", f"Email '{email_val}' is permanently suppressed"
    elif em_dom and em_dom in exclusions["suppressed_domains"]:
        excl_status, excl_reason = "suppressed", f"Domain '{em_dom}' is permanently suppressed"
    elif email_val and email_val in exclusions["prior_emails"]:
        excl_status, excl_reason = "prior_contact", f"Email '{email_val}' was previously contacted"
    elif biz_id in exclusions["prior_businesses"]:
        excl_status, excl_reason = "prior_contact", f"Business '{biz_id}' was previously contacted"
    elif is_dup:
        excl_status, excl_reason = "duplicate", "Matches an existing staged or reused business record"

    products = list(raw.get("products") or [])
    evidence_items: List[Dict[str, Any]] = []
    if raw.get("evidence_snippet") or raw.get("source_url"):
        evidence_items.append({
            "kind": "directory_listing",
            "source_provider": str(raw.get("source_provider") or "indiamart"),
            "source_url": str(raw.get("source_url") or ""),
            "snippet": str(raw.get("evidence_snippet") or ""),
            "evidence_ref": str(raw.get("evidence_ref") or ""),
            "observed_at_utc": str(raw.get("discovered_at_utc") or utc_now()),
        })
    for obs in (enrichment or {}).get("observations") or []:
        evidence_items.extend(obs.get("owner_phone_evidence") or [])
        if obs.get("summary_text"):
            evidence_items.append({
                "kind": "website_observation",
                "source_provider": "official_website",
                "source_url": str(obs.get("url") or ""),
                "snippet": str(obs.get("summary_text") or "")[:400],
                "evidence_ref": str(obs.get("evidence_ref") or ""),
                "metadata": {
                    "content_classification": obs.get("content_classification"),
                    "content_usable": bool(obs.get("content_usable")),
                },
            })
        for h in obs.get("headings") or []:
            if h not in products and len(products) < 8:
                products.append(h)
    for em in (enrichment or {}).get("emails") or []:
        evidence_items.append({
            "kind": "email_provenance",
            "source_provider": "official_website",
            "source_url": str(em.get("source_url") or ""),
            "snippet": str(em.get("snippet") or "")[:300],
            "evidence_ref": str(em.get("evidence_ref") or ""),
            "metadata": {
                "email": em["email"],
                "source_type": em.get("source_type"),
                "category": classify_email_category(em["email"]),
            },
        })

    if excl_status in {"suppressed", "prior_contact"}:
        review_status = "EXCLUDED"
        outcome = "excluded"
    elif excl_status == "duplicate":
        review_status = "HELD"
        outcome = "duplicate"
    elif geo_status == "outside_ahmedabad":
        review_status = "HELD"
        outcome = "outside_ahmedabad"
    else:
        review_status = "PENDING_REVIEW"
        outcome = "staged"

    record, _ = store.upsert_prospect(
        {
            "business_id": biz_id,
            "name": name,
            "normalized_name": norm_name,
            "category": str(raw.get("category") or ""),
            "city": str(raw.get("city") or ""),
            "area": str(raw.get("area") or ""),
            "address": str(raw.get("address") or ""),
            "geo_status": geo_status,
            "phone": str(raw.get("phone") or ""),
            "website_url": str(raw.get("website_url") or ""),
            "website_domain": web_domain,
            "has_website": bool(web_domain),
            "indiamart_url": str(raw.get("indiamart_url") or ""),
            "contact_email": email_val,
            "email_category": email_meta["email_category"],
            "freemail_provider": email_meta["freemail_provider"],
            "email_review_required": email_meta["review_required"],
            "domain_mx_status": mx_status,
            "mx_records": mx_records,
            "mailbox_status": mbx_status,
            "role_category": role_category,
            "products": products,
            "source_provider": str(raw.get("source_provider") or "indiamart"),
            "source_url": str(raw.get("source_url") or ""),
            "source_type": str(raw.get("source_type") or "indiamart_public_listing"),
            "discovered_at_utc": str(raw.get("discovered_at_utc") or utc_now()),
            "extractor_version": EXTRACTOR_VERSION,
            "exclusion_status": excl_status,
            "exclusion_reason": excl_reason,
            "review_status": review_status,
            "enriched_at_utc": utc_now() if enrichment else "",
        },
        evidence_items=evidence_items,
    )

    if outcome == "staged":
        existing_keys["business_ids"].add(biz_id)
        if norm_name:
            existing_keys["normalized_names"].add(norm_name)
        if web_domain:
            existing_keys["domains"].add(web_domain)
        if canon_phone:
            existing_keys["phones"].add(canon_phone)
        if email_val:
            existing_keys["emails"].add(email_val)

    return record, outcome


async def run_official_site_pipeline(
    store: WorkspaceStore,
    candidates: Sequence[Dict[str, Any]],
    *,
    enrich_websites: bool = True,
    check_mx: bool = False,
    operational_db: Optional[str | Path] = None,
    source_db: Optional[str | Path] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Qualify permitted public-search official-website candidates without IndiaMART scraping.

    Checks project capacity first so campaign intake pauses automatically when full.
    """
    capacity = store.campaign_capacity_status()
    if capacity["intake_paused"]:
        store.log_activity(
            "intake_paused",
            f"Campaign intake paused: {capacity['occupied_slots']}/{capacity['capacity_max']} free project slots filled.",
            level="warning",
        )
        return {
            "status": "intake_paused",
            "source_url": "official_site_search",
            "error": f"Project capacity reached ({capacity['occupied_slots']}/{capacity['capacity_max']}). Intake paused.",
            "counts": {"discovered": len(candidates), "staged": 0, "duplicate": 0, "excluded": 0, "outside_ahmedabad": 0},
            "prospect_ids": [],
            "capacity": capacity,
        }

    pin_prefixes = [p.strip() for p in store.get_setting("target.pin_prefixes", "380,382").split(",") if p.strip()]
    exclusions = load_exclusions(operational_db=operational_db, source_db=source_db)
    existing_keys = store.find_existing_keys()
    counts = {"discovered": len(candidates), "staged": 0, "duplicate": 0, "excluded": 0, "outside_ahmedabad": 0}
    staged_ids: List[str] = []
    mx_agg = EmailCandidateAggregator(verify_mx=True) if check_mx else None

    for item in candidates:
        rec = dict(item)
        rec.setdefault("source_provider", "official_site_search")
        rec.setdefault("source_type", "official_site_search")
        rec.setdefault("city", "Ahmedabad")
        rec.setdefault("discovered_at_utc", utc_now())
        if not rec.get("website_domain") and rec.get("website_url"):
            rec["website_domain"] = normalize_domain(str(rec["website_url"]))
        enr = None
        if enrich_websites and rec.get("website_url"):
            enr = await enrich_official_website(
                str(rec["website_url"]), check_mx=check_mx, mx_aggregator=mx_agg, client=http_client
            )
        elif check_mx and rec.get("contact_email"):
            agg = mx_agg or EmailCandidateAggregator(verify_mx=True)
            dom_res = await agg.validate_domain_mx(str(rec["contact_email"]).split("@", 1)[1])
            em = str(rec["contact_email"])
            enr = {
                "best_email": em,
                "emails": [],
                "observations": [],
                "domain_mx_status": dom_res.status,
                "mx_records": list(dom_res.mx_records),
                "mailbox_status": MAILBOX_FREEMAIL if classify_email_category(em)["email_category"] == "freemail" else MAILBOX_DELIVERABILITY_UNKNOWN,
                "role_category": classify_role_category(em),
            }
        # Avoid overwriting existing approved records on duplicate qualification
        norm_name = rec.get("normalized_name") or normalize_business_name_key(str(rec.get("name") or ""))
        web_dom = normalize_domain(str(rec.get("website_domain") or rec.get("website_url") or ""))
        if (norm_name and norm_name in existing_keys["normalized_names"]) or (web_dom and web_dom in existing_keys["domains"]):
            counts["duplicate"] += 1
            continue
        saved, outcome = qualify_and_stage_prospect(
            store, rec, exclusions=exclusions, existing_keys=existing_keys,
            enrichment=enr, pin_prefixes=pin_prefixes,
        )
        counts[outcome] += 1
        staged_ids.append(saved["id"])

    store.log_activity(
        "discovery",
        f"Official-site qualification: {counts['staged']} staged, {counts['duplicate']} duplicates, {counts['excluded']} excluded",
        details={"source_type": "official_site_search", **counts},
    )
    return {
        "status": "ok",
        "source_url": "official_site_search",
        "error": None,
        "counts": counts,
        "prospect_ids": staged_ids,
        "capacity": capacity,
    }


async def run_discovery_pipeline(
    store: WorkspaceStore,
    *,
    city: str = "Ahmedabad",
    category: str = "Industrial Boilers",
    limit: int = 15,
    enrich_websites: bool = True,
    check_mx: bool = False,
    operational_db: Optional[str | Path] = None,
    source_db: Optional[str | Path] = None,
    http_client: Optional[httpx.AsyncClient] = None,
    allow_indiamart: Optional[bool] = None,
) -> Dict[str, Any]:
    """Run one complete discovery -> website enrichment -> qualification -> staging pass.

    Checks project capacity first. IndiaMART scraping is disabled unless explicitly
    permitted (`allow_indiamart=True` or workspace setting `target.allow_indiamart_scraping=true`).
    """
    capacity = store.campaign_capacity_status()
    if capacity["intake_paused"]:
        store.log_activity(
            "intake_paused",
            f"Campaign intake paused: {capacity['occupied_slots']}/{capacity['capacity_max']} free project slots filled.",
            level="warning",
        )
        return {
            "status": "intake_paused",
            "source_url": "",
            "error": f"Project capacity reached ({capacity['occupied_slots']}/{capacity['capacity_max']}). Intake paused.",
            "counts": {"discovered": 0, "staged": 0, "duplicate": 0, "excluded": 0, "outside_ahmedabad": 0},
            "prospect_ids": [],
            "capacity": capacity,
        }
    if allow_indiamart is None:
        allow_indiamart = store.get_setting("target.allow_indiamart_scraping", "false").lower() in {"true", "1", "yes"}
    if not allow_indiamart:
        return {
            "status": "source_restricted",
            "source_url": build_indiamart_url(category, city),
            "error": "Systematic IndiaMART scraping is disabled without written permission. Use permitted official-site search candidates.",
            "counts": {"discovered": 0, "staged": 0, "duplicate": 0, "excluded": 0, "outside_ahmedabad": 0},
            "prospect_ids": [],
            "capacity": capacity,
        }
    pin_prefixes = [p.strip() for p in store.get_setting("target.pin_prefixes", "380,382").split(",") if p.strip()]
    exclusions = load_exclusions(operational_db=operational_db, source_db=source_db)
    existing_keys = store.find_existing_keys()

    disc = await discover_indiamart_public(
        city=city, category=category, limit=limit, client=http_client
    )
    counts = {"discovered": len(disc["records"]), "staged": 0, "duplicate": 0, "excluded": 0, "outside_ahmedabad": 0}
    staged_ids: List[str] = []

    if disc["status"] == "ok":
        mx_agg = EmailCandidateAggregator(verify_mx=True) if check_mx else None
        for rec in disc["records"]:
            enr = None
            if enrich_websites and rec.get("website_url"):
                enr = await enrich_official_website(
                    rec["website_url"], check_mx=check_mx, mx_aggregator=mx_agg, client=http_client
                )
            elif check_mx and rec.get("contact_email"):
                agg = mx_agg or EmailCandidateAggregator(verify_mx=True)
                dom_res = await agg.validate_domain_mx(rec["contact_email"].split("@", 1)[1])
                enr = {
                    "best_email": rec["contact_email"],
                    "emails": [],
                    "observations": [],
                    "domain_mx_status": dom_res.status,
                    "mx_records": list(dom_res.mx_records),
                    "mailbox_status": MAILBOX_FREEMAIL if classify_email_category(rec["contact_email"])["email_category"] == "freemail" else MAILBOX_DELIVERABILITY_UNKNOWN,
                    "role_category": classify_role_category(rec["contact_email"]),
                }
            # Avoid overwriting existing approved records on duplicate discovery
            norm_name = rec.get("normalized_name") or normalize_business_name_key(rec["name"])
            web_dom = normalize_domain(str(rec.get("website_domain") or rec.get("website_url") or ""))
            if (norm_name and norm_name in existing_keys["normalized_names"]) or (web_dom and web_dom in existing_keys["domains"]):
                counts["duplicate"] += 1
                continue
            saved, outcome = qualify_and_stage_prospect(
                store, rec, exclusions=exclusions, existing_keys=existing_keys,
                enrichment=enr, pin_prefixes=pin_prefixes,
            )
            counts[outcome] += 1
            staged_ids.append(saved["id"])

    level = "warning" if disc["status"] in {"blocked", "error"} else "info"
    store.log_activity(
        "discovery",
        f"IndiaMART '{category}' in {city}: {disc['status']} ({counts['staged']} staged, {counts['duplicate']} duplicates, {counts['excluded']} excluded)",
        level=level,
        details={"source_url": disc["source_url"], "error": disc["error"], **counts},
    )
    return {
        "status": disc["status"],
        "source_url": disc["source_url"],
        "error": disc["error"],
        "counts": counts,
        "prospect_ids": staged_ids,
    }
