"""Autonomous permitted public-search discovery for Ahmedabad & Gandhinagar manufacturers.

Uses DuckDuckGo HTML public search (no paid API, no IndiaMART scraping, no CAPTCHA bypass),
honestly identifies itself, rate-limits queries, filters directories/aggregators, resolves
official standalone websites in a single fetch pass, checks MX & exclusions, and records
per-prospect timings.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse

from bs4 import BeautifulSoup
import httpx

from leadforge.enrichment.aggregator import (
    DOMAIN_MX_NOT_CHECKED,
    EmailCandidateAggregator,
    MAILBOX_DELIVERABILITY_UNKNOWN,
    MAILBOX_FREEMAIL,
    MAILBOX_ROLE_UNMONITORED,
    MAILBOX_SYNTAX_INVALID,
    classify_role_category,
    validate_mailbox_candidate,
)
from leadforge.enrichment.base import is_non_business_host
from leadforge.enrichment.website import _BLOCKED_IP_PATTERNS, _hosts_match_same_business
from leadforge.normalizer import normalize_domain
from leadforge.operational.store import IST
from leadforge.outreach.content_classifier import sanitize_scraped_text

from .discovery import (
    _extract_page_observations,
    _is_access_blocked,
    classify_email_category,
    load_exclusions,
    qualify_and_stage_prospect,
)
from .drafting import LocalLMAdapter, generate_draft
from .workspace import WorkspaceStore, normalize_business_name_key, utc_now

SEARCH_URL = "https://html.duckduckgo.com/html/"
SEARCH_HEADERS = {
    "User-Agent": "LeadForge-OrvionTech/1.0 (https://www.orviontech.xyz)",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9",
}
SITE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

INDUSTRIAL_CLUSTERS: Tuple[Tuple[str, str], ...] = (
    ("Vatva GIDC", "Ahmedabad"),
    ("Odhav GIDC", "Ahmedabad"),
    ("Naroda GIDC", "Ahmedabad"),
    ("Changodar", "Ahmedabad"),
    ("Kathwada GIDC", "Ahmedabad"),
    ("Sanand GIDC", "Ahmedabad"),
    ("Gandhinagar GIDC", "Gandhinagar"),
    ("Santej", "Gandhinagar"),
    ("Bavla", "Ahmedabad"),
    ("Rakhial", "Ahmedabad"),
    ("Narol", "Ahmedabad"),
)

MANUFACTURING_CATEGORIES: Tuple[str, ...] = (
    "industrial pump",
    "industrial valve",
    "hydraulic cylinder",
    "process machinery",
    "industrial boiler",
    "cnc machining precision components",
    "industrial gearbox",
    "chemical process equipment",
    "heat exchanger",
    "sheet metal fabrication",
    "material handling equipment",
    "plastic injection molding",
    "electrical control panel",
    "air compressor",
    "conveyor system",
)

DIRECTORY_BLOCKLIST = frozenset({
    "indiamart.com", "justdial.com", "tradeindia.com", "exportersindia.com",
    "alibaba.com", "dial4trade.com", "kompass.com", "sulekha.com",
    "yellowpages.in", "yellowpages.com", "flipkart.com", "amazon.in", "amazon.com",
    "wikipedia.org", "wikimedia.org", "wikidata.org", "britannica.com",
    "linkedin.com", "facebook.com", "instagram.com", "youtube.com", "youtu.be",
    "twitter.com", "x.com", "pinterest.com", "reddit.com", "quora.com",
    "zaubacorp.com", "tofler.in", "ambitionbox.com", "glassdoor.co.in",
    "glassdoor.com", "crunchbase.com", "tracxn.com", "bloomberg.com",
    "moneycontrol.com", "economictimes.indiatimes.com", "indiatimes.com",
    "dnb.com", "zoominfo.com", "rocketreach.co", "signalhire.com",
    "clutch.co", "goodfirms.co", "scribd.com", "issuu.com", "slideshare.net",
    "github.com", "medium.com", "blogspot.com", "wordpress.com", "wixsite.com",
    "google.com", "google.co.in", "bing.com", "duckduckgo.com", "yahoo.com",
    "gov.in", "nic.in", "gidc.gujarat.gov.in", "ibef.org", "makeinindia.com",
    "globalspec.com", "directindustry.com", "thomasnet.com", "mfg.com",
    "b2bmap.com", "foursquare.com", "yelp.com", "mapquest.com", "openstreetmap.org",
    "vakilsearch.com", "cleartax.in", "companycheck.co.in", "instafinancials.com",
    "exportgenius.in", "volza.com", "zauba.com", "importgenius.com", "panjiva.com",
})

_NON_OFFICIAL_PATH_RE = re.compile(
    r"/(?:demo|demos|blog|blogs|news|article|articles|jobs|careers|tag|category|locations?)/",
    re.IGNORECASE,
)

_GANDHINAGAR_AHMEDABAD_RE = re.compile(
    r"\b(ahmedabad|amdavad|gandhinagar|vatva|odhav|naroda|changodar|kathwada|sanand|santej|bavla|rakhial|narol|gidc|380\d{3}|382\d{3})\b",
    re.IGNORECASE,
)

_TITLE_SPLIT_RE = re.compile(r"\s*[|–—•:]\s*|\s+-\s+")
_COMPANY_HINT_RE = re.compile(
    r"\b(pvt|private|ltd|limited|llp|inc|corp|corporation|co\.|company|industries|industry|works|engineering|engineers|engineers|fabricators|hydraulics|pumps|valves|machinery|equipments?|controls?|systems?|components?|enterprise|enterprises|group|india|tech|technologies|metals?|plastics?|polymers?|tools?|forge|forgings?|castings?|automation)\b",
    re.IGNORECASE,
)
_COPYRIGHT_RE = re.compile(
    r"(?:©|copyright)\s*(?:\d{4}(?:\s*[-–]\s*\d{4})?\s*)?([A-Za-z][A-Za-z0-9&.,'() -]{2,70})",
    re.IGNORECASE,
)
_PIN_ADDR_RE = re.compile(
    r"([^.|;\n]{0,90}\b(?:ahmedabad|amdavad|gandhinagar|vatva|odhav|naroda|changodar|kathwada|sanand|santej|bavla|rakhial|narol)\b[^.|;\n]{0,70}(?:380\d{3}|382\d{3})?)",
    re.IGNORECASE,
)
_NOISE_NAME_WORDS = {
    "home", "welcome", "contact", "contact us", "about", "about us", "products",
    "services", "index", "main page", "official website", "page not found", "404",
}
_GENERIC_SEO_NAME_RE = re.compile(
    r"^(?:industrial|centrifugal|hydraulic|pumping|process|chemical|precision|heavy duty|best|top|leading|"
    r"manufacturer|manufacturers|supplier|suppliers|exporter|exporters|equipment|equipments|products|"
    r"pumps?|valves?|boilers?|machinery|components?|services?|solutions?|company|india|gujarat|ahmedabad|"
    r"gandhinagar|vatva|odhav|naroda|gidc|in|and|of|for|from|the|&|\s)+$",
    re.IGNORECASE,
)


def build_query_plan() -> List[Tuple[str, str, str]]:
    """Deterministic rotation over industrial clusters and manufacturing categories."""
    plan: List[Tuple[str, str, str]] = []
    for cat in MANUFACTURING_CATEGORIES:
        for area, city in INDUSTRIAL_CLUSTERS:
            plan.append((area, city, cat))
    return plan


def _unwrap_ddg_url(href: str) -> str:
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    parsed = urllib.parse.urlparse(href)
    if "duckduckgo.com" in parsed.netloc and "uddg" in urllib.parse.parse_qs(parsed.query):
        return urllib.parse.unquote(urllib.parse.parse_qs(parsed.query)["uddg"][0])
    return href


def is_candidate_domain_allowed(url: str) -> bool:
    """Return True only for standalone business website candidates."""
    parsed = urllib.parse.urlparse(url or "")
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    host = parsed.netloc.split(":")[0].lower().removeprefix("www.")
    if not host or "." not in host:
        return False
    if _BLOCKED_IP_PATTERNS.match(host) or is_non_business_host(host):
        return False
    if any(host == d or host.endswith("." + d) for d in DIRECTORY_BLOCKLIST):
        return False
    if _NON_OFFICIAL_PATH_RE.search(parsed.path or ""):
        return False
    if parsed.path.lower().endswith((".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip")):
        return False
    return True


def _root_homepage(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}/"


def parse_ddg_results(html: str, *, limit: int = 15) -> List[Dict[str, str]]:
    """Parse DuckDuckGo HTML results into candidate official-website entries."""
    soup = BeautifulSoup(html, "html.parser")
    results: List[Dict[str, str]] = []
    seen_domains: set[str] = set()
    for block in soup.select("div.result"):
        a = block.select_one("a.result__a")
        if not a:
            continue
        url = _unwrap_ddg_url(str(a.get("href") or ""))
        if not is_candidate_domain_allowed(url):
            continue
        domain = normalize_domain(url)
        if not domain or domain in seen_domains:
            continue
        seen_domains.add(domain)
        title = " ".join(a.get_text(" ", strip=True).split())
        snip_el = block.select_one("a.result__snippet, div.result__snippet")
        snippet = " ".join((snip_el.get_text(" ", strip=True) if snip_el else "").split())
        results.append({
            "url": _root_homepage(url),
            "result_url": url,
            "domain": domain,
            "title": title,
            "snippet": snippet,
        })
        if len(results) >= limit:
            break
    return results


async def search_public_manufacturers(
    area: str,
    city: str,
    category: str,
    *,
    limit: int = 15,
    business_type: str = "manufacturer",
    timeout_seconds: float = 12.0,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Run one permitted DuckDuckGo HTML query and return filtered official-site candidates."""
    query = " ".join(part for part in (category, business_type, area, city, "official website") if part)
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(headers=SEARCH_HEADERS, timeout=timeout_seconds, follow_redirects=True, verify=True)
    started = time.monotonic()
    try:
        resp = await client.get(SEARCH_URL, params={"q": query})
        blocked = _is_access_blocked(resp.status_code, resp.text)
        if blocked:
            return {
                "status": "blocked",
                "query": query,
                "error": blocked,
                "seconds": round(time.monotonic() - started, 4),
                "results": [],
            }
        results = parse_ddg_results(resp.text, limit=limit)
        return {
            "status": "ok" if results else "empty",
            "query": query,
            "error": None if results else "No standalone business websites matched query",
            "seconds": round(time.monotonic() - started, 4),
            "results": results,
        }
    except Exception as exc:
        return {
            "status": "error",
            "query": query,
            "error": f"{type(exc).__name__}: {exc}",
            "seconds": round(time.monotonic() - started, 4),
            "results": [],
        }
    finally:
        if owns_client and client is not None:
            await client.aclose()


def _clean_extracted_name(raw: str) -> str:
    text = " ".join((raw or "").split()).strip(" -|–—•:,.")
    text = re.sub(r"\b(all rights reserved|powered by.*|website designed.*|designed by.*|developed by.*)\b.*$", "", text, flags=re.IGNORECASE).strip(" -|–—•:,.")
    text = re.sub(r"^(?:welcome to|about|contact)\s+", "", text, flags=re.IGNORECASE).strip()
    if len(text) < 3 or len(text) > 80:
        return ""
    if text.lower() in _NOISE_NAME_WORDS:
        return ""
    if _GENERIC_SEO_NAME_RE.match(text):
        return ""
    if re.search(r"\b(manufacturer|supplier|exporter)\b", text, re.IGNORECASE) and not re.search(
        r"\b(pvt|private|ltd|limited|llp|inc|corp|corporation|co\.|industries|works|engineering|engineers|enterprise|enterprises)\b",
        text,
        re.IGNORECASE,
    ):
        return ""
    return text


def _extract_official_identity(html: str, fallback_title: str, domain: str) -> Dict[str, str]:
    """Extract verified company name & Ahmedabad/Gandhinagar address hint from official site HTML."""
    soup = BeautifulSoup(html, "html.parser")
    candidates: List[str] = []

    # 1. JSON-LD Organization name
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw_json = script.string or ""
        try:
            data = json.loads(raw_json)
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for obj in items:
            if not isinstance(obj, dict):
                continue
            graph = obj.get("@graph") if isinstance(obj.get("@graph"), list) else [obj]
            for node in graph:
                if not isinstance(node, dict):
                    continue
                node_type = node.get("@type")
                node_types = set(node_type) if isinstance(node_type, list) else ({node_type} if isinstance(node_type, str) else set())
                if node_types & {"Organization", "LocalBusiness", "Corporation", "Manufacturer"}:
                    if isinstance(node.get("name"), str):
                        candidates.append(node["name"])

    # 2. og:site_name
    og = soup.find("meta", attrs={"property": "og:site_name"})
    if og and og.get("content"):
        candidates.append(str(og["content"]))

    # 3. Title/meta parts matching company hints
    title_text = soup.title.get_text(" ", strip=True) if soup.title else fallback_title
    meta_desc = ""
    meta_el = soup.find("meta", attrs={"name": re.compile(r"^description$", re.IGNORECASE)})
    if meta_el and meta_el.get("content"):
        meta_desc = str(meta_el["content"])
    for source in (title_text, fallback_title):
        for part in _TITLE_SPLIT_RE.split(source or ""):
            cleaned = _clean_extracted_name(part)
            if cleaned and len(cleaned.split()) <= 8 and _COMPANY_HINT_RE.search(cleaned):
                candidates.append(cleaned)
        # Extract leading brand name before " is a ..." or " - ..."
        m_lead = re.match(r"^([A-Z][A-Za-z0-9&.,' ]{2,55}?)\s+(?:is\s+a|is\s+an|are\s+leading|offers|manufactures|provides)\b", source or "")
        if m_lead:
            candidates.append(m_lead.group(1))
    m_meta = re.match(r"^([A-Z][A-Za-z0-9&.,' ]{2,55}?)\s+(?:is\s+a|is\s+an|are\s+leading|manufactures)\b", meta_desc or "")
    if m_meta:
        candidates.append(m_meta.group(1))

    # 4. Copyright line in footer/body
    body_text = " ".join(soup.get_text(" ", strip=True).split())
    for m in _COPYRIGHT_RE.findall(body_text[-1800:]):
        cleaned = _clean_extracted_name(m)
        if cleaned and len(cleaned.split()) <= 7:
            candidates.append(cleaned)

    # 5. Any concise title part
    for part in _TITLE_SPLIT_RE.split(title_text or ""):
        cleaned = _clean_extracted_name(part)
        if cleaned and len(cleaned.split()) <= 6:
            candidates.append(cleaned)

    best_name = ""
    for cand in candidates:
        cleaned = _clean_extracted_name(cand)
        if not cleaned:
            continue
        if cleaned.lower() in _NOISE_NAME_WORDS:
            continue
        if len(cleaned.split()) <= 8:
            best_name = cleaned
            break
    if not best_name:
        best_name = domain.split(".")[0].replace("-", " ").title()

    addr_match = _PIN_ADDR_RE.search(body_text)
    address_hint = sanitize_scraped_text(addr_match.group(1).strip())[:160] if addr_match else ""
    return {
        "company_name": best_name,
        "address_hint": address_hint,
        "body_excerpt": sanitize_scraped_text(body_text[:1200]),
    }


def _category_phrase(raw_category: str) -> str:
    """Turn a search category into a grammatical plural noun phrase for the template."""
    cat = (raw_category or "").strip().lower()
    mapping = {
        "industrial pump": "industrial pumps",
        "industrial valve": "industrial valves",
        "hydraulic cylinder": "hydraulic cylinders",
        "process machinery": "process machinery",
        "industrial boiler": "industrial boilers",
        "cnc machining precision components": "precision-machined components",
        "industrial gearbox": "industrial gearboxes",
        "chemical process equipment": "chemical process equipment",
        "heat exchanger": "heat exchangers",
        "sheet metal fabrication": "sheet metal fabrication",
        "material handling equipment": "material handling equipment",
        "plastic injection molding": "injection-molded components",
        "electrical control panel": "electrical control panels",
        "air compressor": "air compressors",
        "conveyor system": "conveyor systems",
    }
    return mapping.get(cat, cat)


async def fetch_and_analyze_official_site(
    url: str,
    *,
    fallback_title: str = "",
    timeout_seconds: float = 8.0,
    max_subpages: int = 2,
    check_mx: bool = True,
    mx_aggregator: Optional[EmailCandidateAggregator] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Fetch official website once (SSRF + redirect guarded) and return identity, contacts, MX, and excerpts."""
    started = time.monotonic()
    raw = (url or "").strip()
    if not raw or not is_candidate_domain_allowed(raw):
        return {"status": "skipped_domain", "seconds": round(time.monotonic() - started, 4), "emails": [], "observations": []}
    domain = normalize_domain(raw)
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(headers=SITE_HEADERS, timeout=timeout_seconds, follow_redirects=True, verify=True)

    observations: List[Dict[str, Any]] = []
    emails: List[Dict[str, Any]] = []
    visited: set[str] = set()
    identity: Dict[str, str] = {"company_name": "", "address_hint": "", "body_excerpt": ""}
    error: Optional[str] = None

    try:
        queue = [raw]
        while queue and len(visited) <= max_subpages:
            cur = queue.pop(0)
            if cur in visited:
                continue
            visited.add(cur)
            try:
                resp = await client.get(cur)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                continue
            final_url = str(resp.url or cur)
            if not _hosts_match_same_business(cur, final_url):
                error = f"Rejected cross-domain redirect to {final_url}"
                continue
            block = _is_access_blocked(resp.status_code, resp.text)
            if block:
                if not observations:
                    return {
                        "status": "blocked",
                        "error": block,
                        "seconds": round(time.monotonic() - started, 4),
                        "emails": [],
                        "observations": [],
                    }
                continue
            obs = _extract_page_observations(resp.text, final_url)
            observations.append(obs)
            if not identity["company_name"]:
                identity = _extract_official_identity(resp.text, fallback_title, domain)
            elif not identity["address_hint"]:
                extra = _extract_official_identity(resp.text, fallback_title, domain)
                if extra["address_hint"]:
                    identity["address_hint"] = extra["address_hint"]
            for em in obs["emails"]:
                emails.append(em)  # Preserve corroboration across pages and alternative contacts.
            if len(visited) == 1:
                # Prioritize contact/about pages first
                ordered = sorted(
                    obs["subpages"],
                    key=lambda s: 0 if "contact" in s.lower() else (1 if "about" in s.lower() else 2),
                )
                for sub in ordered[:max_subpages]:
                    if sub not in visited and sub not in queue:
                        queue.append(sub)
    finally:
        if owns_client and client is not None:
            await client.aclose()

    def _rank(e: Dict[str, Any]) -> tuple:
        cat = classify_email_category(e["email"])
        role = classify_role_category(e["email"])
        em_dom = normalize_domain(e["email"].split("@", 1)[1])
        same_dom = 1 if em_dom == domain else 0
        role_score = {"preferred": 3, "person": 2, "generic": 1, "other": 1, "unmonitored": -1}.get(role, 0)
        return (
            same_dom,
            0 if cat["email_category"] == "corporate" else -1,
            1 if e["source_type"] == "website_mailto" else 0,
            role_score,
            1 if "contact" in e["source_url"].lower() else 0,
        )

    emails.sort(key=_rank, reverse=True)
    best_email = emails[0]["email"] if emails else ""
    mx_status = DOMAIN_MX_NOT_CHECKED
    mx_records: List[str] = []
    mailbox_status = MAILBOX_DELIVERABILITY_UNKNOWN
    role_category = ""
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
        if check_mx and mbx.syntax_valid:
            agg = mx_aggregator or EmailCandidateAggregator(verify_mx=True)
            dom_res = await agg.validate_domain_mx(best_email.split("@", 1)[1])
            mx_status = dom_res.status
            mx_records = list(dom_res.mx_records)

    has_local_evidence = bool(_GANDHINAGAR_AHMEDABAD_RE.search(
        f"{identity.get('address_hint', '')} {identity.get('body_excerpt', '')}"
    ))
    return {
        "status": "ok" if observations else ("error" if error else "empty"),
        "error": error,
        "seconds": round(time.monotonic() - started, 4),
        "domain": domain,
        "identity": identity,
        "has_local_evidence": has_local_evidence,
        "best_email": best_email,
        "emails": emails,
        "domain_mx_status": mx_status,
        "mx_records": mx_records,
        "mailbox_status": mailbox_status,
        "role_category": role_category,
        "observations": observations,
    }


def _today_ist_prefix() -> str:
    return datetime.now(IST).date().isoformat()


def _count_qualified_today(workspace: WorkspaceStore) -> int:
    """Count newly staged prospects created today in IST."""
    today = _today_ist_prefix()
    count = 0
    for p in workspace.list_prospects(limit=500):
        created = str(p.get("created_at_utc") or "")
        if not created:
            continue
        try:
            dt = datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(IST)
            if dt.date().isoformat() == today:
                count += 1
        except ValueError:
            continue
    return count


async def run_autonomous_cycle(
    workspace: WorkspaceStore,
    *,
    batch_target: int = 6,
    max_queries: int = 4,
    query_delay_seconds: float = 2.0,
    operational_db: Optional[str | Path] = None,
    source_db: Optional[str | Path] = None,
    check_mx: bool = True,
    use_lm: bool = True,
    lm_adapter: Optional[LocalLMAdapter] = None,
    search_client: Optional[httpx.AsyncClient] = None,
    site_client: Optional[httpx.AsyncClient] = None,
    metrics_path: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Run one autonomous discovery -> verify -> enrich -> Qwen3 -> draft -> persist cycle.

    Advances `discovery.query_cursor` persistently across runs, respects daily acquisition
    target and free-project capacity pause, and NEVER authorizes email transmission.
    """
    cycle_started = time.monotonic()
    capacity = workspace.campaign_capacity_status()
    if capacity["intake_paused"]:
        return {
            "status": "intake_paused",
            "reason": f"Project capacity reached ({capacity['occupied_slots']}/{capacity['capacity_max']}).",
            "capacity": capacity,
            "newly_qualified": 0,
            "drafts_created": 0,
            "authorizes_sending": False,
        }

    daily_target = int(workspace.get_setting("target.daily_acquisition_target", "30") or 30)
    already_today = _count_qualified_today(workspace)
    remaining_today = max(0, daily_target - already_today)
    if remaining_today == 0:
        return {
            "status": "daily_target_reached",
            "already_today": already_today,
            "daily_target": daily_target,
            "newly_qualified": 0,
            "drafts_created": 0,
            "authorizes_sending": False,
        }

    goal = min(batch_target, remaining_today)
    plan = build_query_plan()
    cursor = int(workspace.get_setting("discovery.query_cursor", "0") or 0) % len(plan)
    exclusions = load_exclusions(operational_db=operational_db, source_db=source_db)
    existing_keys = workspace.find_existing_keys()
    # Also exclude any prospect already marked excluded in workspace itself
    for p in workspace.list_prospects(limit=1000):
        if p.get("exclusion_status") in {"suppressed", "prior_contact"} and p.get("contact_email"):
            exclusions["suppressed_emails"].add(p["contact_email"].lower())

    template = workspace.get_template("orvion-website-t1")
    if not template:
        raise ValueError("Template 'orvion-website-t1' missing from workspace")
    settings = workspace.get_settings()
    mx_agg = EmailCandidateAggregator(verify_mx=True) if check_mx else None

    owns_search = search_client is None
    owns_site = site_client is None
    if owns_search:
        search_client = httpx.AsyncClient(headers=SEARCH_HEADERS, timeout=12.0, follow_redirects=True, verify=True)
    if owns_site:
        site_client = httpx.AsyncClient(headers=SITE_HEADERS, timeout=8.0, follow_redirects=True, verify=True)

    processed: List[Dict[str, Any]] = []
    queries_run: List[Dict[str, Any]] = []
    counts = {
        "candidates_seen": 0,
        "staged": 0,
        "drafts_created": 0,
        "skipped_duplicate": 0,
        "skipped_no_email": 0,
        "skipped_no_local_evidence": 0,
        "skipped_bad_mx": 0,
        "excluded": 0,
        "site_errors": 0,
    }
    search_status = "ok"
    total_discovery_s = 0.0
    total_enrich_s = 0.0
    total_lm_s = 0.0

    # Prepare persistent HTTP client for LM if enabled
    created_lm_client: Optional[httpx.Client] = None
    adapter = lm_adapter
    if use_lm and adapter is None:
        base = LocalLMAdapter.from_settings(settings)
        created_lm_client = httpx.Client(timeout=base.timeout_seconds, trust_env=False)
        adapter = LocalLMAdapter(
            provider=base.provider,
            base_url=base.base_url,
            model=base.model,
            timeout_seconds=base.timeout_seconds,
            temperature=base.temperature,
            client=created_lm_client,
        )

    try:
        for qi in range(max_queries):
            if counts["staged"] >= goal:
                break
            area, city, raw_category = plan[(cursor + qi) % len(plan)]
            category = _category_phrase(raw_category)
            if qi > 0 and query_delay_seconds > 0:
                await asyncio.sleep(query_delay_seconds)
            disc = await search_public_manufacturers(area, city, raw_category, limit=15, client=search_client)
            total_discovery_s += disc["seconds"]
            queries_run.append({
                "area": area,
                "city": city,
                "category": category,
                "status": disc["status"],
                "results": len(disc["results"]),
                "seconds": disc["seconds"],
                "error": disc.get("error"),
            })
            if disc["status"] == "blocked":
                search_status = "blocked"
                break
            for item in disc["results"]:
                if counts["staged"] >= goal:
                    break
                counts["candidates_seen"] += 1
                domain = item["domain"]
                if domain in existing_keys["domains"]:
                    counts["skipped_duplicate"] += 1
                    continue

                p_t0 = time.monotonic()
                enr = await fetch_and_analyze_official_site(
                    item["url"],
                    fallback_title=item["title"],
                    check_mx=check_mx,
                    mx_aggregator=mx_agg,
                    client=site_client,
                )
                total_enrich_s += enr["seconds"]
                if enr["status"] != "ok":
                    counts["site_errors"] += 1
                    continue
                if not enr["best_email"]:
                    counts["skipped_no_email"] += 1
                    continue
                if not enr["has_local_evidence"]:
                    counts["skipped_no_local_evidence"] += 1
                    continue
                if check_mx and enr["domain_mx_status"] not in {"DOMAIN_MX_VALID", DOMAIN_MX_NOT_CHECKED}:
                    counts["skipped_bad_mx"] += 1
                    continue

                company_name = enr["identity"]["company_name"]
                norm_name = normalize_business_name_key(company_name)
                if norm_name in existing_keys["normalized_names"] or enr["best_email"] in existing_keys["emails"]:
                    counts["skipped_duplicate"] += 1
                    continue

                address = enr["identity"]["address_hint"] or f"{area}, {city}"
                raw_record = {
                    "name": company_name,
                    "normalized_name": norm_name,
                    "category": category,
                    "products": [category],
                    "city": city,
                    "area": area,
                    "address": address,
                    "website_url": item["url"],
                    "website_domain": domain,
                    "contact_email": enr["best_email"],
                    "source_provider": "duckduckgo_public_search",
                    "source_url": item["result_url"],
                    "source_type": "official_site_search",
                    "evidence_snippet": f"{item['title']} — {item['snippet']}"[:300],
                    "discovered_at_utc": utc_now(),
                    # Always default to held_provider_policy for cold public-search leads
                    "eligibility_status": "held_provider_policy",
                    "eligibility_basis": "Published contact does not establish recipient permission under Gmail policy",
                }
                prospect, outcome = qualify_and_stage_prospect(
                    workspace,
                    raw_record,
                    exclusions=exclusions,
                    existing_keys=existing_keys,
                    enrichment=enr,
                )
                if outcome == "excluded":
                    counts["excluded"] += 1
                    continue
                if outcome != "staged":
                    counts["skipped_duplicate"] += 1
                    continue

                counts["staged"] += 1
                workspace.set_prospect_review(
                    prospect["id"],
                    "APPROVED_FOR_DRAFT",
                    "Auto-qualified from permitted public search & official website (does not authorize sending)",
                )
                prospect_full = workspace.get_prospect(prospect["id"]) or prospect

                lm_t0 = time.monotonic()
                draft_data = generate_draft(
                    prospect=prospect_full,
                    template=template,
                    settings=settings,
                    lm_adapter=adapter,
                    use_lm=use_lm,
                    exclusions=exclusions,
                )
                lm_dt = round(time.monotonic() - lm_t0, 4)
                total_lm_s += lm_dt

                saved_draft = workspace.save_draft(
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
                if saved_draft["validation_valid"]:
                    saved_draft = workspace.set_draft_status(
                        saved_draft["id"],
                        "APPROVED",
                        "Auto-validated free portfolio draft (held for provider policy; does not authorize sending)",
                    )
                counts["drafts_created"] += 1
                total_dt = round(time.monotonic() - p_t0, 4)
                processed.append({
                    "prospect_id": prospect["id"],
                    "business_id": prospect["business_id"],
                    "company_name": company_name,
                    "area": area,
                    "city": city,
                    "category": category,
                    "website_domain": domain,
                    "recipient_email": enr["best_email"],
                    "domain_mx_status": enr["domain_mx_status"],
                    "eligibility_status": prospect_full["eligibility_status"],
                    "draft_id": saved_draft["id"],
                    "subject": saved_draft["subject"],
                    "draft_valid": saved_draft["validation_valid"],
                    "lm_status": draft_data["lm_status"],
                    "enrichment_seconds": enr["seconds"],
                    "lm_seconds": lm_dt,
                    "total_seconds": total_dt,
                })

        next_cursor = (cursor + max(1, len(queries_run))) % len(plan)
        workspace.set_setting("discovery.query_cursor", str(next_cursor))
    finally:
        if created_lm_client is not None:
            created_lm_client.close()
        if owns_search and search_client is not None:
            await search_client.aclose()
        if owns_site and site_client is not None:
            await site_client.aclose()

    wall_seconds = round(time.monotonic() - cycle_started, 4)
    summary = {
        "ts_utc": utc_now(),
        "status": search_status if search_status == "blocked" else "ok",
        "already_today_before": already_today,
        "daily_target": daily_target,
        "newly_qualified": counts["staged"],
        "drafts_created": counts["drafts_created"],
        "counts": counts,
        "queries": queries_run,
        "timings": {
            "wall_seconds": wall_seconds,
            "discovery_seconds": round(total_discovery_s, 4),
            "enrichment_seconds": round(total_enrich_s, 4),
            "lm_seconds": round(total_lm_s, 4),
            "avg_seconds_per_qualified": round(wall_seconds / counts["staged"], 4) if counts["staged"] else None,
        },
        "processed": processed,
        "authorizes_sending": False,
    }
    workspace.set_setting("discovery.last_run_utc", summary["ts_utc"])
    workspace.set_setting("discovery.last_status", summary["status"])
    workspace.log_activity(
        "autonomous_discovery",
        f"Autonomous cycle: {counts['staged']} newly qualified, {counts['drafts_created']} drafts ({wall_seconds}s)",
        level="warning" if search_status == "blocked" else "info",
        details={"status": summary["status"], "counts": counts, "timings": summary["timings"]},
    )
    if metrics_path:
        mp = Path(metrics_path)
        mp.parent.mkdir(parents=True, exist_ok=True)
        with mp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
    return summary
