"""On-demand, industry-scoped lookup of published owner phone numbers."""

import asyncio
from contextlib import AsyncExitStack
from ipaddress import ip_address
import os
from pathlib import Path
import re
import socket

import httpx

from leadforge.enrichment.website import _hosts_match_same_business
from leadforge.normalizer import canonical_phone

from .autonomous_discovery import (
    INDUSTRIAL_CLUSTERS,
    SEARCH_HEADERS,
    SITE_HEADERS,
    fetch_and_analyze_official_site,
    search_public_manufacturers,
)
from .discovery import enrich_official_website, load_exclusions, qualify_and_stage_prospect
from .workspace import WorkspaceStore, normalize_business_name_key


class _PublicWebsiteTransport(httpx.AsyncHTTPTransport):
    """Connect to a resolved public address and preserve the site's TLS identity."""

    def __init__(self):
        # The underlying pool keys connections by the resolved address.
        super().__init__(trust_env=False, limits=httpx.Limits(max_keepalive_connections=0))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme not in {"http", "https"} or url.userinfo or url.port not in {None, 80, 443}:
            raise httpx.ConnectError("Unsupported public website URL", request=request)
        host = url.raw_host.decode("ascii")
        port = url.port or (443 if url.scheme == "https" else 80)
        addresses = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        public = []
        for family, _, _, _, sockaddr in addresses:
            address = ip_address(sockaddr[0])
            if address.is_global and not address.is_multicast:
                public.append((family, address))
        if not public:
            raise httpx.ConnectError("Website has no public address", request=request)
        _, address = min(public, key=lambda item: item[0] != socket.AF_INET)
        pinned = httpx.Request(
            request.method,
            url.copy_with(host=str(address)),
            headers=request.headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return await super().handle_async_request(pinned)


def _industry_terms(text: str) -> set[str]:
    return {
        word.removesuffix("s") if len(word) > 3 and not word.endswith("ss") else word
        for word in re.findall(r"[^\W_]+", text.lower())
    }


def _phone_evidence(enrichment: dict) -> list[dict]:
    return [
        evidence
        for page in enrichment.get("observations", [])
        for evidence in page.get("owner_phone_evidence", [])
    ]


def _same_website(website: str, source: str) -> bool:
    if not source.startswith(("http://", "https://")):
        return False
    website = website if website.startswith(("http://", "https://")) else f"https://{website}"
    return _hosts_match_same_business(website, source)


def _included(prospect: dict, exclusions: dict) -> bool:
    email = prospect["contact_email"]
    domain = prospect["website_domain"]
    return (
        prospect["exclusion_status"] == "clear"
        and prospect["review_status"] != "EXCLUDED"
        and prospect["eligibility_status"] != "excluded"
        and prospect["business_id"] not in exclusions["prior_businesses"]
        and email not in exclusions["prior_emails"]
        and email not in exclusions["suppressed_emails"]
        and domain not in exclusions["suppressed_domains"]
        and email.rpartition("@")[2] not in exclusions["suppressed_domains"]
    )


async def find_industry_owner_phones(
    store: WorkspaceStore,
    industry: str,
    count: int,
    *,
    operational_db: Path | None = None,
    source_db: Path | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict:
    """Reuse saved evidence and check official websites within a bounded search."""
    terms = _industry_terms(industry)
    exclusions = load_exclusions(operational_db=operational_db, source_db=source_db)
    results: dict[str, dict] = {}
    waiting = []
    checked = 0
    search_status = "not_needed"

    def collect(prospect: dict, evidence: list[dict]) -> None:
        for item in evidence:
            if len(results) >= count:
                break
            if item["kind"] != "owner_phone_provenance":
                continue
            if not _same_website(prospect["website_url"], item["source_url"]):
                continue
            phone = item["metadata"].get("phone", "")
            canonical = canonical_phone(phone)
            if canonical:
                results.setdefault(canonical, {
                    "prospect_id": prospect["id"],
                    "company": prospect["name"],
                    "phone": phone,
                    "source_url": item["source_url"],
                    "snippet": item["snippet"],
                })

    prospects = store.list_prospects(
        category=" ".join(sorted(terms)), exclusion_status="clear", limit=1000,
    ) if terms else []
    for prospect in prospects:
        if not terms <= _industry_terms(prospect["category"]) or not _included(prospect, exclusions):
            continue
        full = store.get_prospect(prospect["id"])
        if full is None or not _included(full, exclusions):
            continue
        evidence = [
            item for item in full["evidence"]
            if item["kind"] == "owner_phone_provenance" and _same_website(full["website_url"], item["source_url"])
        ]
        collect(full, evidence)
        if full["website_url"] and not evidence:
            waiting.append(full)
        if len(results) >= count:
            break

    if len(results) < count and terms:
        if client is None and os.getenv("LEADFORGE_STRICT_OFFLINE") == "1":
            search_status = "offline"
        else:
            try:
                async with asyncio.timeout(75), AsyncExitStack() as stack:
                    search_client = client or await stack.enter_async_context(httpx.AsyncClient(
                        headers=SEARCH_HEADERS, timeout=8, follow_redirects=True,
                        trust_env=False, transport=_PublicWebsiteTransport(),
                    ))
                    site_client = client or await stack.enter_async_context(httpx.AsyncClient(
                        headers=SITE_HEADERS, timeout=5, follow_redirects=True,
                        trust_env=False, transport=_PublicWebsiteTransport(),
                    ))

                    saved_limit = min(len(waiting), max(16, min(count, 48)))
                    for offset in range(0, saved_limit, 8):
                        batch = waiting[offset:min(offset + 8, saved_limit)]
                        enriched = await asyncio.gather(*(
                            enrich_official_website(p["website_url"], client=site_client) for p in batch
                        ), return_exceptions=True)
                        checked += len(batch)
                        for prospect, enrichment in zip(batch, enriched):
                            if isinstance(enrichment, BaseException):
                                continue
                            evidence = _phone_evidence(enrichment)
                            if evidence and store.record_owner_phone_evidence(
                                prospect["id"], prospect["website_url"], evidence,
                            ):
                                collect(prospect, evidence)
                        if len(results) >= count:
                            break

                    existing = store.find_existing_keys()
                    visited = set(existing["domains"])
                    locations = (("", "Ahmedabad"), ("", "Gandhinagar"), *INDUSTRIAL_CLUSTERS)
                    for index, (area, city) in enumerate(locations):
                        if len(results) >= count:
                            break
                        if index:
                            await asyncio.sleep(1)
                        found = await search_public_manufacturers(
                            area, city, industry, limit=15, business_type="", client=search_client,
                        )
                        search_status = found["status"]
                        if search_status in {"blocked", "error"}:
                            break
                        candidates = []
                        for item in found["results"]:
                            if item["domain"] not in visited:
                                candidates.append(item)
                                visited.add(item["domain"])
                        for offset in range(0, len(candidates), 8):
                            batch = candidates[offset:offset + 8]
                            enriched = await asyncio.gather(*(
                                fetch_and_analyze_official_site(
                                    item["url"], fallback_title=item["title"], check_mx=False, client=site_client,
                                ) for item in batch
                            ))
                            checked += len(batch)
                            for item, enrichment in zip(batch, enriched):
                                if len(results) >= count:
                                    break
                                evidence = _phone_evidence(enrichment)
                                if not evidence or not enrichment["has_local_evidence"]:
                                    continue
                                identity = enrichment["identity"]
                                site_text = " ".join(
                                    page["summary_text"] for page in enrichment["observations"]
                                ) + " " + identity["body_excerpt"]
                                if not terms <= _industry_terms(site_text):
                                    continue
                                name = identity["company_name"]
                                if normalize_business_name_key(name) in existing["normalized_names"]:
                                    continue
                                prospect, outcome = qualify_and_stage_prospect(
                                    store,
                                    {
                                        "name": name, "category": industry, "city": city,
                                        "address": identity["address_hint"], "website_url": item["url"],
                                        "source_url": item["result_url"], "source_provider": "duckduckgo_public_search",
                                        "source_type": "official_site_search",
                                        "evidence_snippet": f"{item['title']} — {item['snippet']}"[:300],
                                    },
                                    exclusions=exclusions, existing_keys=existing, enrichment=enrichment,
                                )
                                if outcome == "staged" and _included(prospect, exclusions):
                                    collect(prospect, evidence)
                            if len(results) >= count:
                                break
            except TimeoutError:
                search_status = "timed_out"

    return {
        "industry": industry,
        "requested": count,
        "found": len(results),
        "websites_checked": checked,
        "search_status": search_status,
        "results": list(results.values()),
        "authorizes_sending": False,
    }
