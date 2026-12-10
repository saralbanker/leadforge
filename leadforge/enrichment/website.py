"""Website enrichment provider executing async multi-page crawling."""

import asyncio
import hashlib
import re
import urllib.parse
from datetime import datetime, timezone
from typing import Dict, Any, List, Set, Optional
from bs4 import BeautifulSoup

from leadforge.enrichment.base import (
    BaseEnrichmentProvider,
    EXTRACTOR_VERSION,
    EnrichmentResult,
    is_non_business_host,
)
from leadforge.enrichment.http_fetch import fetch_page as _default_fetch_page, fetch_page_with_url
from leadforge.normalizer import normalize_email, is_valid_recipient_email
from leadforge.outreach.discovery import GENERIC_EMAILS_IGNORE
from leadforge.utils import get_logger

fetch_page = _default_fetch_page
_EMAIL_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9._%+'-])([A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)(?![A-Za-z0-9._%+'-])"
)


def _hosts_match_same_business(requested_url: str, final_url: str) -> bool:
    req_host = (urllib.parse.urlparse(requested_url).netloc or "").split(":")[0].lower().removeprefix("www.")
    fin_host = (urllib.parse.urlparse(final_url).netloc or "").split(":")[0].lower().removeprefix("www.")
    if not req_host or not fin_host or is_non_business_host(fin_host):
        return False
    return fin_host == req_host or fin_host.endswith("." + req_host) or req_host.endswith("." + fin_host)

logger = get_logger()

# Disallow internal / private IP ranges to prevent SSRF vulnerabilities
_BLOCKED_IP_PATTERNS = re.compile(
    r"^(127\.|10\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.168\.|0\.|localhost|::1)",
    re.IGNORECASE,
)

_CONTACT_PAGE_REGEX = re.compile(
    r"/(contact|contact-us|about|about-us|reach-us|connect|footer)",
    re.IGNORECASE,
)


class WebsiteProvider(BaseEnrichmentProvider):
    """Asynchronous multi-page website email extraction provider."""

    def __init__(self, timeout_seconds: float = 8.0, max_subpages: int = 3):
        self._timeout = timeout_seconds
        self._max_subpages = max_subpages

    @property
    def name(self) -> str:
        return "official_website"

    @property
    def priority_weight(self) -> float:
        return 1.0

    async def enrich(
        self, business_profile: Dict[str, Any]
    ) -> List[EnrichmentResult]:
        domain = (
            business_profile.get("website_domain")
            or business_profile.get("website")
            or ""
        ).strip()
        if not domain:
            return []

        # A link-aggregator or social profile hosts many businesses; crawling it
        # yields the platform's own contact address, not this lead's.
        if is_non_business_host(domain):
            logger.info(
                f"[WebsiteProvider] Skipping '{domain}' — a platform/aggregator host, "
                f"not {business_profile.get('name', 'this business')}'s own site."
            )
            return []

        # Ensure scheme
        if not domain.startswith("http://") and not domain.startswith("https://"):
            target_url = "https://" + domain
        else:
            target_url = domain

        # SSRF Protection: validate host
        parsed = urllib.parse.urlparse(target_url)
        host = (parsed.netloc or "").split(":")[0]
        if _BLOCKED_IP_PATTERNS.match(host):
            logger.warning(f"[WebsiteProvider] Blocked local/private target: {host}")
            return []

        results: List[EnrichmentResult] = []
        visited_urls: Set[str] = set()

        # 1. Crawl Homepage
        homepage_html, home_final_url, subpage_links = await self._fetch_and_parse(target_url, visited_urls)
        if homepage_html:
            results.extend(
                self._extract_emails_from_html(
                    homepage_html, home_final_url, context="homepage", requested_url=target_url
                )
            )

        # 2. Crawl shallow subpages concurrently (depth-1: contact/about links)
        sub_targets = subpage_links[: self._max_subpages]
        tasks = [self._fetch_and_parse(sub_link, visited_urls) for sub_link in sub_targets]

        if tasks:
            sub_results = await asyncio.gather(*tasks, return_exceptions=True)
            for sub_link, res in zip(sub_targets, sub_results):
                if isinstance(res, tuple):
                    sub_html, sub_final_url, _ = res
                    if sub_html:
                        results.extend(
                            self._extract_emails_from_html(
                                sub_html, sub_final_url, context="contact_subpage", requested_url=sub_link
                            )
                        )

        return results

    async def _fetch_and_parse(
        self, url: str, visited: Set[str]
    ) -> tuple[Optional[str], str, List[str]]:
        if url in visited:
            return None, url, []
        visited.add(url)

        try:
            if fetch_page is not _default_fetch_page:
                html = await fetch_page(url, self._timeout)
                final_url = url
            else:
                html, final_url = await fetch_page_with_url(url, self._timeout)
            if not html:
                return None, final_url, []
            if not _hosts_match_same_business(url, final_url):
                logger.warning(f"[WebsiteProvider] Rejected cross-domain redirect {url} -> {final_url}")
                return None, final_url, []

            soup = BeautifulSoup(html, "html.parser")

            subpage_links: List[str] = []
            base_parsed = urllib.parse.urlparse(final_url)

            for a_tag in soup.find_all("a", href=True):
                href = str(a_tag["href"]).strip()
                if _CONTACT_PAGE_REGEX.search(href):
                    full_url = urllib.parse.urljoin(final_url, href)
                    sub_parsed = urllib.parse.urlparse(full_url)
                    # Stay on same domain
                    if sub_parsed.netloc == base_parsed.netloc and full_url not in visited:
                        if full_url not in subpage_links:
                            subpage_links.append(full_url)

            return html, final_url, subpage_links
        except Exception as e:
            logger.debug(f"[WebsiteProvider] Fetch error on {url}: {e}")
            return None, url, []

    def _extract_emails_from_html(
        self, html: str, url: str, context: str, *, requested_url: str | None = None
    ) -> List[EnrichmentResult]:
        found: List[EnrichmentResult] = []
        soup = BeautifulSoup(html, "html.parser")
        raw_text = soup.get_text(separator=" ", strip=True)

        def _snippet_for(needle: str) -> tuple[str, str]:
            idx = raw_text.lower().find(needle.lower())
            if idx >= 0:
                lo = max(0, idx - 60)
                hi = min(len(raw_text), idx + len(needle) + 60)
                snip = " ".join(raw_text[lo:hi].split())
            else:
                snip = " ".join(raw_text[:160].split())
            ref = "sha256:" + hashlib.sha256(snip.encode("utf-8")).hexdigest()[:16]
            return snip, ref

        # Extract mailto links (highest confidence context)
        for link in soup.find_all("a", href=re.compile(r"^mailto:", re.IGNORECASE)):
            href = str(link.get("href", ""))
            match = re.search(
                r"mailto:([A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)",
                href,
                re.IGNORECASE,
            )
            if match:
                email = normalize_email(match.group(1))
                if not is_valid_recipient_email(email)[0] or email in GENERIC_EMAILS_IGNORE:
                    continue
                snip, ref = _snippet_for(email)
                found.append(
                    EnrichmentResult(
                        email=email,
                        source_provider=self.name,
                        source_url=url,
                        confidence_score=0.95 if context == "homepage" else 0.90,
                        discovery_context=f"{context}_mailto",
                        metadata={
                            "requested_url": requested_url or url,
                            "final_url": url,
                            "evidence_snippet": snip,
                            "evidence_ref": ref,
                        },
                        source_type="website_mailto",
                        discovered_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        extractor_version=EXTRACTOR_VERSION,
                    )
                )

        # Regex scan text body with strict token boundaries
        for match in _EMAIL_TOKEN_RE.findall(raw_text):
            email = normalize_email(match)
            if not is_valid_recipient_email(email)[0] or email in GENERIC_EMAILS_IGNORE:
                continue
            snip, ref = _snippet_for(email)
            found.append(
                EnrichmentResult(
                    email=email,
                    source_provider=self.name,
                    source_url=url,
                    confidence_score=0.85 if context == "homepage" else 0.80,
                    discovery_context=f"{context}_body_text",
                    metadata={
                        "requested_url": requested_url or url,
                        "final_url": url,
                        "evidence_snippet": snip,
                        "evidence_ref": ref,
                    },
                    source_type="website_body_text",
                    discovered_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    extractor_version=EXTRACTOR_VERSION,
                )
            )

        return found
