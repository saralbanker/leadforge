"""Tests for LeadForge V2 P3-5: deterministic grounded rendering, BQ-1..BQ-4, and Campaign B retirement."""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import e1_build_list as B  # noqa: E402
from leadforge.enrichment.aggregator import DOMAIN_MX_VALID, MAILBOX_DELIVERABILITY_UNKNOWN  # noqa: E402

FILL = "<p>" + "We manufacture industrial valves for process plants across India. " * 15 + "</p>"
FORM = '<form><input type="text"><input type="email"><textarea></textarea></form>'
BIZ = {
    "id": "b1",
    "name": "Acme Valves - Precision Suppliers",
    "contact_email": "sales@acme.example",
    "website_domain": "acme.example",
    "categories": '["Manufacturer"]',
}


def _page(body: str) -> str:
    return f"<html><body>{FILL}{body}</body></html>"


def test_campaign_b_is_retired_from_routing_yaml():
    data = yaml.safe_load((REPO_ROOT / "campaign_routing.yaml").read_text(encoding="utf-8"))
    names = [c["name"] for c in data["campaigns"]]
    assert names == ["Manufacturing - Inquiry & Lead Management"]


def test_deterministic_llm_disabled_and_grounded_observation_bq1_to_bq4():
    assert B.LLM_ENABLED is False
    home = ("https://acme.example/", _page(""))
    contact = (
        "https://acme.example/contact",
        _page(FORM + '<a href="mailto:sales@acme.example">mail</a> <a href="tel:+919876543210">call</a>'),
    )
    row, why = B.build_row(BIZ, "Vatva", [home, contact], domain_mx_status=DOMAIN_MX_VALID)
    assert why is None
    assert row["company"] == "Acme Valves"
    assert row["email"] == "sales@acme.example"
    assert row["email_provenance_url"] == "https://acme.example/contact"
    assert row["observation_url"] == "https://acme.example/contact"
    assert row["source_type"] == "website_html"
    assert row["discovered_at_utc"]
    assert row["extractor_version"]
    assert row["domain_mx_status"] == DOMAIN_MX_VALID
    assert row["mailbox_status"] == MAILBOX_DELIVERABILITY_UNKNOWN
    assert B.validate_observation_grounding(row["observation"], row["observation_url"]) is True


def test_bq2_rejects_unpublished_or_fabricated_email():
    home = ("https://acme.example/", _page(""))
    contact = ("https://acme.example/contact", _page(FORM))
    row, why = B.build_row(BIZ, "Vatva", [home, contact])
    assert row is None and why == "email not published on their own pages"


def test_bq3_rejects_unverified_quantitative_claims():
    assert B.validate_observation_grounding(
        "Most manufacturers lose 2-3 quote requests a month",
        "https://acme.example/contact",
    ) is False
    assert B.validate_observation_grounding(
        "Your contact page shows an enquiry form",
        "not-a-url",
    ) is False
