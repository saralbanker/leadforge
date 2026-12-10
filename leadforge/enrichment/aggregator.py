"""Email Candidate Aggregator module for LeadForge Business Enrichment Layer.

Handles deduplication, syntax validation, generic ignore-list filtering,
authoritative dnspython MX verification (no A-record fallback), separated
domain vs mailbox validation (BQ-4), provenance & no-fabrication checks
(BQ-1, BQ-2), and source-weighted confidence scoring.
"""

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Set
from leadforge.enrichment.base import (
    EXTRACTOR_VERSION,
    FABRICATION_MARKERS,
    EnrichmentResult,
    is_non_business_host,
)
from leadforge.utils import get_logger

logger = get_logger()

# Generic / boilerplate emails and domains ignored across all providers
GENERIC_EMAILS_IGNORE = {
    "sentry@example.com",
    "wix-code@example.com",
    "domain@example.com",
    "sentry-io@example.com",
    "noreply@example.com",
    "no-reply@example.com",
    "test@example.com",
    "example@example.com",
    "email@example.com",
    "info@example.com",
    "office@example.com",
    "support@wix.com",
    "info@wix.com",
    "feedback@justdial.com",
    "investor@justdial.com",
    "helpdesk@justdial.com",
    "support@indiamart.com",
    "customercare@indiamart.com",
    "helpdesk@tradeindia.com",
    "support@tradeindia.com",
}

IGNORED_EMAIL_DOMAINS = {
    "example.com",
    "justdial.com",
    "jdmagicbox.com",
    "indiamart.com",
    "tradeindia.com",
    "sentry.io",
    "w3.org",
    "schema.org",
    "cloudflare.com",
    "google.com",
    "facebook.com",
    "instagram.com",
    "twitter.com",
    "linkedin.com",
    "youtube.com",
    "wixpress.com",
    "wordpress.org",
    "gravatar.com",
}

_INVALID_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".css",
    ".js",
    ".pdf",
)
# Local parts that reach a shared tray nobody owns, or an automated sink.
_ROLE_UNMONITORED = {
    "noreply", "no-reply", "donotreply", "do-not-reply", "postmaster",
    "mailer-daemon", "bounce", "bounces", "abuse", "webmaster", "hostmaster",
    "privacy", "legal", "careers", "jobs", "hr", "recruitment", "unsubscribe",
}
# Shared but genuinely read by someone.
_ROLE_GENERIC = {"info", "office", "admin", "mail", "general", "reception", "care"}
# Shared, and read by someone who wants to hear from a supplier.
_ROLE_PREFERRED = {"sales", "enquiry", "enquiries", "inquiry", "contact", "marketing", "export", "purchase"}

# Fallback trust per provider when a result carries no priority_weight.
# Mirrors BaseEnrichmentProvider.priority_weight on each provider class.
_PROVIDER_WEIGHTS = {
    "official_website": 1.00,
    "indiamart": 0.85,
    "tradeindia": 0.80,
    "justdial": 0.75,
}

_EMAIL_SYNTAX_REGEX = re.compile(
    r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
)

_FREEMAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "yahoo.com",
        "yahoo.co.in",
        "yahoo.in",
        "hotmail.com",
        "outlook.com",
        "live.com",
        "rediffmail.com",
        "icloud.com",
        "proton.me",
        "protonmail.com",
        "aol.com",
    }
)

DOMAIN_MX_VALID = "DOMAIN_MX_VALID"
DOMAIN_NO_MX = "DOMAIN_NO_MX"
DOMAIN_NULL_MX = "DOMAIN_NULL_MX"
DOMAIN_NXDOMAIN = "DOMAIN_NXDOMAIN"
DOMAIN_DNS_ERROR = "DOMAIN_DNS_ERROR"
DOMAIN_MX_NOT_CHECKED = "DOMAIN_MX_NOT_CHECKED"

MAILBOX_DELIVERABILITY_UNKNOWN = "MAILBOX_DELIVERABILITY_UNKNOWN"
MAILBOX_SYNTAX_INVALID = "MAILBOX_SYNTAX_INVALID"
MAILBOX_ROLE_UNMONITORED = "MAILBOX_ROLE_UNMONITORED"
MAILBOX_FREEMAIL = "MAILBOX_FREEMAIL"
MAILBOX_CONFIRMED_BOUNCE = "MAILBOX_CONFIRMED_BOUNCE"


@dataclass(frozen=True)
class DomainValidationResult:
    """Result of domain-level DNS/MX validation (distinct from mailbox checks)."""

    domain: str
    status: str
    has_mx: bool
    mx_records: tuple[str, ...] = ()
    error: str = ""


@dataclass(frozen=True)
class MailboxValidationResult:
    """Result of mailbox-level checks (distinct from domain MX validity)."""

    email: str
    status: str
    syntax_valid: bool
    role_category: str
    is_freemail: bool
    confirmed_bounce: bool = False


def is_fabricated_candidate(item: EnrichmentResult) -> bool:
    """Return True if candidate carries fabrication/pattern-guessing markers (BQ-2)."""
    ctx = (item.discovery_context or "").strip().lower()
    src_type = (item.source_type or "").strip().lower()
    prov = (item.source_provider or "").strip().lower()
    meta = item.metadata or {}
    if meta.get("fabricated") or meta.get("is_fabricated") or meta.get("guessed"):
        return True
    for marker in FABRICATION_MARKERS:
        if marker in ctx or marker in src_type or marker in prov:
            return True
    return False


def has_valid_provenance(item: EnrichmentResult) -> bool:
    """Verify BQ-1 provenance fields (authentic HTTP(S) source_url and source_type)."""
    url = (item.source_url or "").strip()
    if not re.match(r"^https?://\S+$", url, re.IGNORECASE):
        return False
    if not (item.source_type or item.source_provider or "").strip():
        return False
    return True


def classify_role_category(email: str) -> str:
    """Classify local-part role without fabricating addresses."""
    local = email.split("@")[0].strip().lower()
    base = re.sub(r"[._-]?\d+$", "", local)
    if base in _ROLE_UNMONITORED:
        return "unmonitored"
    if base in _ROLE_GENERIC:
        return "generic"
    if base in _ROLE_PREFERRED:
        return "preferred"
    if re.fullmatch(r"[a-z]+([._-][a-z]+)?", base) and len(base) >= 3:
        return "person"
    return "other"


def validate_mailbox_candidate(
    email: str,
    known_bounces: Optional[Set[str]] = None,
) -> MailboxValidationResult:
    """Perform mailbox-level validation separately from domain/MX checks (BQ-4)."""
    cleaned = (email or "").strip().lower()
    if not _EMAIL_SYNTAX_REGEX.match(cleaned):
        return MailboxValidationResult(
            email=cleaned,
            status=MAILBOX_SYNTAX_INVALID,
            syntax_valid=False,
            role_category="invalid",
            is_freemail=False,
        )
    domain = cleaned.split("@")[-1]
    is_free = domain in _FREEMAIL_DOMAINS
    role_cat = classify_role_category(cleaned)
    bounced = bool(known_bounces and cleaned in {b.strip().lower() for b in known_bounces})
    if bounced:
        status = MAILBOX_CONFIRMED_BOUNCE
    elif role_cat == "unmonitored":
        status = MAILBOX_ROLE_UNMONITORED
    elif is_free:
        status = MAILBOX_FREEMAIL
    else:
        # Without SMTP RCPT/DSN evidence, mailbox deliverability is honestly unknown
        status = MAILBOX_DELIVERABILITY_UNKNOWN
    return MailboxValidationResult(
        email=cleaned,
        status=status,
        syntax_valid=True,
        role_category=role_cat,
        is_freemail=is_free,
        confirmed_bounce=bounced,
    )


class EmailCandidateAggregator:
    """Aggregates, filters, ranks, and selects candidate emails from providers."""

    def __init__(self, verify_mx: bool = True, require_provenance: bool = False):
        self._verify_mx = verify_mx
        self._require_provenance = require_provenance
        self._mx_cache: Dict[str, DomainValidationResult] = {}

    async def validate_domain_mx(self, domain: str) -> DomainValidationResult:
        """Authoritative dnspython MX check with zero A-record fallback (BQ-4)."""
        dom = (domain or "").strip().lower().rstrip(".")
        if not dom or "." not in dom:
            return DomainValidationResult(dom, DOMAIN_NXDOMAIN, False, (), "invalid domain")
        if dom in self._mx_cache:
            return self._mx_cache[dom]

        try:
            import dns.asyncresolver
            import dns.resolver
        except ImportError as exc:
            res = DomainValidationResult(
                dom, DOMAIN_DNS_ERROR, False, (), f"dnspython missing: {exc}"
            )
            self._mx_cache[dom] = res
            return res

        try:
            answers = await dns.asyncresolver.resolve(dom, "MX")
            raw_exchanges = [str(rdata.exchange).strip().lower() for rdata in answers]
            mx_hosts = tuple(
                sorted(ex.rstrip(".") for ex in raw_exchanges if ex and ex != "." and "." in ex.rstrip("."))
            )
            if any(ex == "." for ex in raw_exchanges) and not mx_hosts:
                res = DomainValidationResult(dom, DOMAIN_NULL_MX, False, (), "RFC 7505 Null MX")
            elif mx_hosts:
                res = DomainValidationResult(dom, DOMAIN_MX_VALID, True, mx_hosts)
            else:
                res = DomainValidationResult(dom, DOMAIN_NO_MX, False, (), "empty MX answer")
        except dns.resolver.NXDOMAIN:
            res = DomainValidationResult(dom, DOMAIN_NXDOMAIN, False, (), "NXDOMAIN")
        except dns.resolver.NoAnswer:
            res = DomainValidationResult(dom, DOMAIN_NO_MX, False, (), "NoAnswer")
        except Exception as exc:
            logger.debug(f"[Aggregator] MX lookup error for {dom}: {type(exc).__name__}")
            res = DomainValidationResult(
                dom, DOMAIN_DNS_ERROR, False, (), f"{type(exc).__name__}: {exc}"
            )

        self._mx_cache[dom] = res
        return res

    async def aggregate(
        self,
        candidate_results: List[EnrichmentResult],
        *,
        known_bounces: Optional[Set[str]] = None,
        require_provenance: Optional[bool] = None,
    ) -> tuple[Optional[EnrichmentResult], List[EnrichmentResult]]:
        """Deduplicates, validates, ranks, and selects the top email candidate.

        Returns:
            Tuple of (top_selected_candidate, list_of_all_valid_candidates_ranked)
        """
        if not candidate_results:
            return None, []

        enforce_prov = self._require_provenance if require_provenance is None else require_provenance
        valid_map: Dict[str, EnrichmentResult] = {}

        for item in candidate_results:
            if is_fabricated_candidate(item):
                logger.warning(f"[Aggregator] Rejecting fabricated candidate: {item.email!r}")
                continue
            if enforce_prov and not has_valid_provenance(item):
                logger.warning(f"[Aggregator] Rejecting candidate without valid provenance URL: {item.email!r}")
                continue

            email_clean = item.email.strip().lower()

            # 1. Mailbox-level validation (separate from domain MX check)
            mbx = validate_mailbox_candidate(email_clean, known_bounces=known_bounces)
            if not mbx.syntax_valid or mbx.confirmed_bounce:
                continue

            # 2. Asset extension check
            if any(email_clean.endswith(ext) for ext in _INVALID_EXTENSIONS):
                continue

            # 3. Generic ignore-list & domain blacklist check
            domain = email_clean.split("@")[-1]
            if email_clean in GENERIC_EMAILS_IGNORE or domain in IGNORED_EMAIL_DOMAINS:
                continue

            # An address at a platform/aggregator domain belongs to that platform.
            if is_non_business_host(domain):
                logger.debug(f"[Aggregator] Discarding platform address {email_clean}")
                continue

            enriched_item = item.with_provenance(
                source_type=item.source_type or item.source_provider,
                extractor_version=item.extractor_version or EXTRACTOR_VERSION,
                metadata_updates={
                    "mailbox_status": mbx.status,
                    "role_category": mbx.role_category,
                    "is_freemail": mbx.is_freemail,
                    "domain_mx_status": DOMAIN_MX_NOT_CHECKED,
                },
            )

            # Deduplicate by email address, keeping the highest confidence score result
            if (
                email_clean not in valid_map
                or enriched_item.confidence_score > valid_map[email_clean].confidence_score
            ):
                valid_map[email_clean] = enriched_item

        candidates = list(valid_map.values())
        if not candidates:
            return None, []

        # 4. Separate Domain/MX verification check (dnspython only, no A-record fallback)
        if self._verify_mx:
            verified_candidates = []
            for cand in candidates:
                cand_domain = cand.email.split("@")[-1]
                has_mx = await self._check_domain_has_mx(cand_domain)
                dom_res = self._mx_cache.get(cand_domain.strip().lower().rstrip("."))
                dom_status = dom_res.status if dom_res else (DOMAIN_MX_VALID if has_mx else DOMAIN_NO_MX)
                if has_mx:
                    verified_candidates.append(
                        cand.with_provenance(
                            metadata_updates={
                                "domain_mx_status": dom_status,
                                "mx_records": list(dom_res.mx_records) if dom_res else [],
                            }
                        )
                    )
                else:
                    logger.debug(
                        f"[Aggregator] Domain {cand_domain} failed MX lookup ({dom_status}) for {cand.email}"
                    )
            candidates = verified_candidates

        if not candidates:
            return None, []

        # 5. Rank by effective score: provider trust x source quality x role.
        ranked = sorted(candidates, key=self._effective_score, reverse=True)
        top_candidate = ranked[0]

        return top_candidate, ranked

    @staticmethod
    def role_multiplier(email: str) -> float:
        """Scores the local part by how likely a human is to read and reply to it."""
        local = email.split("@")[0].strip().lower()
        base = re.sub(r"[._-]?\d+$", "", local)
        if base in _ROLE_UNMONITORED:
            return 0.55
        if base in _ROLE_GENERIC:
            return 0.80
        if base in _ROLE_PREFERRED:
            return 1.0
        # Looks like a person's name (rajesh@, r.patel@) — the best kind of hit.
        if re.fullmatch(r"[a-z]+([._-][a-z]+)?", base) and len(base) >= 3:
            return 1.10
        return 0.90

    def _effective_score(self, cand: EnrichmentResult) -> float:
        weight = getattr(cand, "priority_weight", None)
        if not weight:
            weight = _PROVIDER_WEIGHTS.get(cand.source_provider, 0.75)
        return cand.confidence_score * weight * self.role_multiplier(cand.email)

    async def _check_domain_has_mx(self, domain: str) -> bool:
        res = await self.validate_domain_mx(domain)
        return res.has_mx
