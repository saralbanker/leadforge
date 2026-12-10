"""Tests for LeadForge V2 P2-2: TLS verify=True, dnspython MX (no A fallback), BQ-1/BQ-2/BQ-4."""

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import patch

import dns.asyncresolver
import dns.resolver
import httpx
import pytest

from leadforge.enrichment import http_fetch
from leadforge.enrichment.aggregator import (
    DOMAIN_MX_VALID,
    DOMAIN_NO_MX,
    DOMAIN_NXDOMAIN,
    MAILBOX_CONFIRMED_BOUNCE,
    MAILBOX_DELIVERABILITY_UNKNOWN,
    MAILBOX_FREEMAIL,
    MAILBOX_ROLE_UNMONITORED,
    EmailCandidateAggregator,
    validate_mailbox_candidate,
)
from leadforge.enrichment.base import EnrichmentResult
from leadforge.enrichment.website import WebsiteProvider


def test_http_fetch_enforces_tls_verify_true():
    """http_fetch.py must enforce verify=True and fail closed on SSL errors."""
    src = inspect.getsource(http_fetch.fetch_page)
    assert "verify=True" in src
    assert "verify=False" not in src

    http_fetch.clear_cache()

    async def _raise_ssl(*args, **kwargs):
        raise httpx.ConnectError("certificate verify failed", request=None)

    async def _run():
        with patch.object(httpx.AsyncClient, "get", side_effect=_raise_ssl):
            with pytest.raises(httpx.ConnectError):
                await http_fetch.fetch_page("https://expired.badssl.local/", timeout=2.0)

    asyncio.run(_run())


def test_mx_validation_nxdomain_and_no_mx_no_a_record_fallback(monkeypatch):
    """NXDOMAIN and NoAnswer fail closed without falling back to A records."""

    async def _fake_resolve(domain, rdtype):
        assert rdtype == "MX"
        if domain == "valid-mx.in":
            return [SimpleNamespace(exchange="mx1.valid-mx.in.")]
        if domain == "no-mx.in":
            raise dns.resolver.NoAnswer()
        raise dns.resolver.NXDOMAIN()

    monkeypatch.setattr(dns.asyncresolver, "resolve", _fake_resolve)

    async def _run():
        agg = EmailCandidateAggregator(verify_mx=True)
        ok = await agg.validate_domain_mx("valid-mx.in")
        no_mx = await agg.validate_domain_mx("no-mx.in")
        nxd = await agg.validate_domain_mx("missing.invalid")

        assert ok.has_mx is True and ok.status == DOMAIN_MX_VALID and ok.mx_records == ("mx1.valid-mx.in",)
        assert no_mx.has_mx is False and no_mx.status == DOMAIN_NO_MX
        assert nxd.has_mx is False and nxd.status == DOMAIN_NXDOMAIN

    asyncio.run(_run())


def test_separate_domain_mx_vs_mailbox_validation_bq4(monkeypatch):
    """BQ-4: domain MX status and mailbox status are stored distinctly."""

    async def _fake_resolve(domain, rdtype):
        return [SimpleNamespace(exchange=f"mail.{domain}.")]

    monkeypatch.setattr(dns.asyncresolver, "resolve", _fake_resolve)

    mb_unknown = validate_mailbox_candidate("rajesh@acme.in")
    mb_bounce = validate_mailbox_candidate("info@jiyaenterprise.com", known_bounces={"info@jiyaenterprise.com"})
    mb_free = validate_mailbox_candidate("owner@gmail.com")
    mb_role = validate_mailbox_candidate("noreply@acme.in")

    assert mb_unknown.status == MAILBOX_DELIVERABILITY_UNKNOWN
    assert mb_bounce.status == MAILBOX_CONFIRMED_BOUNCE
    assert mb_free.status == MAILBOX_FREEMAIL
    assert mb_role.status == MAILBOX_ROLE_UNMONITORED

    async def _run():
        agg = EmailCandidateAggregator(verify_mx=True, require_provenance=True)
        cands = [
            EnrichmentResult(
                email="rajesh@acme.in",
                source_provider="official_website",
                source_url="https://acme.in/contact",
                confidence_score=0.95,
                source_type="website_mailto",
            ),
            EnrichmentResult(
                email="info@jiyaenterprise.com",
                source_provider="official_website",
                source_url="https://jiyaenterprise.com/contact",
                confidence_score=0.95,
                source_type="website_mailto",
            ),
        ]
        top, ranked = await agg.aggregate(cands, known_bounces={"info@jiyaenterprise.com"})
        assert top is not None
        assert top.email == "rajesh@acme.in"
        assert len(ranked) == 1
        assert top.metadata["domain_mx_status"] == DOMAIN_MX_VALID
        assert top.metadata["mailbox_status"] == MAILBOX_DELIVERABILITY_UNKNOWN
        assert top.source_url == "https://acme.in/contact"
        assert top.discovered_at_utc

    asyncio.run(_run())


def test_rejects_fabricated_and_ungrounded_candidates_bq1_bq2():
    """BQ-1 & BQ-2: fabricated/guessed or un-sourced candidates are rejected."""
    async def _run():
        agg = EmailCandidateAggregator(verify_mx=False, require_provenance=True)
        cands = [
            EnrichmentResult(
                email="sales@guessedco.in",
                source_provider="pattern_inferred",
                source_url="https://guessedco.in",
                confidence_score=0.9,
                discovery_context="guessed",
            ),
            EnrichmentResult(
                email="info@nosource.in",
                source_provider="official_website",
                source_url="",
                confidence_score=0.9,
            ),
            EnrichmentResult(
                email="contact@realco.in",
                source_provider="official_website",
                source_url="https://realco.in/contact",
                confidence_score=0.85,
                metadata={"fabricated": True},
            ),
        ]
        top, ranked = await agg.aggregate(cands)
        assert top is None and ranked == []

    asyncio.run(_run())


def test_website_provider_records_subpage_provenance_correctly():
    """WebsiteProvider attaches the subpage URL (not a stale loop variable) and BQ-1 metadata."""
    async def _run():
        http_fetch.clear_cache()
        provider = WebsiteProvider(timeout_seconds=2.0, max_subpages=2)

        async def _fake_fetch(url, timeout):
            if url == "https://acme.in":
                return '<html><body><a href="/contact">Contact</a><a href="/about">About</a></body></html>'
            if url == "https://acme.in/contact":
                return '<html><body><a href="mailto:sales@acme.in">Mail</a></body></html>'
            return "<html><body>No email here</body></html>"

        with patch("leadforge.enrichment.website.fetch_page", side_effect=_fake_fetch):
            results = await provider.enrich({"name": "Acme", "website_domain": "acme.in"})

        assert len(results) >= 1
        assert results[0].email == "sales@acme.in"
        assert results[0].source_url == "https://acme.in/contact"
        assert results[0].source_type == "website_mailto"
        assert results[0].discovered_at_utc
        assert results[0].extractor_version

    asyncio.run(_run())
