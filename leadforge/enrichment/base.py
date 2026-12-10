"""Base classes and value objects for the LeadForge Business Enrichment Layer."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

EXTRACTOR_VERSION = "leadforge-v2.0"

FABRICATION_MARKERS = frozenset(
    {"fabricated", "guessed", "pattern_inferred", "synthesized", "synthetic"}
)


# Domains that host many businesses' pages rather than belonging to one.
# Crawling these harvests the *platform's* contact details, not the lead's —
# three businesses whose website_domain was "linktr.ee" all came back with
# Linktree's own press address.
NON_BUSINESS_HOST_DOMAINS = {
    "linktr.ee", "linktree.com", "bit.ly", "tinyurl.com", "rb.gy", "cutt.ly",
    "instagram.com", "facebook.com", "fb.com", "m.facebook.com", "twitter.com",
    "x.com", "linkedin.com", "youtube.com", "youtu.be", "wa.me", "t.me",
    "pinterest.com", "threads.net", "sites.google.com", "business.site",
    "google.com", "maps.google.com", "g.page", "wixsite.com", "blogspot.com",
    "wordpress.com", "weebly.com", "justdial.com", "indiamart.com",
    "tradeindia.com", "exportersindia.com", "sulekha.com",
}


def is_non_business_host(domain: str) -> bool:
    """True when the domain is a platform/aggregator rather than one business's own site."""
    host = (domain or "").strip().lower()
    host = host.split("//")[-1].split("/")[0].split(":")[0].rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return False
    if host in NON_BUSINESS_HOST_DOMAINS:
        return True
    # Subdomains of a blocked host (m.facebook.com, foo.wixsite.com).
    return any(host.endswith("." + blocked) for blocked in NON_BUSINESS_HOST_DOMAINS)


@dataclass(frozen=True)
class EnrichmentResult:
    """Normalized value object produced by enrichment providers."""

    email: str
    source_provider: str
    source_url: str
    confidence_score: float
    discovery_context: str = "general"
    metadata: Optional[Dict[str, Any]] = None
    source_type: str = ""
    discovered_at_utc: str = ""
    extractor_version: str = EXTRACTOR_VERSION

    def with_provenance(
        self,
        *,
        source_type: str | None = None,
        discovered_at_utc: str | None = None,
        extractor_version: str | None = None,
        metadata_updates: Optional[Dict[str, Any]] = None,
    ) -> "EnrichmentResult":
        """Return a copy with explicit provenance and merged metadata."""
        merged_meta = dict(self.metadata or {})
        if metadata_updates:
            merged_meta.update(metadata_updates)
        return EnrichmentResult(
            email=self.email,
            source_provider=self.source_provider,
            source_url=self.source_url,
            confidence_score=self.confidence_score,
            discovery_context=self.discovery_context,
            metadata=merged_meta,
            source_type=source_type if source_type is not None else (self.source_type or self.source_provider),
            discovered_at_utc=discovered_at_utc
            if discovered_at_utc is not None
            else (self.discovered_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
            extractor_version=extractor_version if extractor_version is not None else self.extractor_version,
        )


class BaseEnrichmentProvider(ABC):
    """Abstract base class for all modular business enrichment providers."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique identifier string for the provider (e.g. 'official_website')."""
        pass

    @property
    @abstractmethod
    def priority_weight(self) -> float:
        """Provider priority weight between 0.0 and 1.0 (e.g. 1.0 for official website)."""
        pass

    def is_enabled(self) -> bool:
        """Determines whether the provider is active. Defaults to True."""
        return True

    @abstractmethod
    async def enrich(
        self, business_profile: Dict[str, Any]
    ) -> List[EnrichmentResult]:
        """Asynchronously discovers email candidates for a given business profile.

        Args:
            business_profile: Business metadata dict (name, phone, website_domain, city, etc.)

        Returns:
            List of normalized EnrichmentResult objects.
        """
        pass
