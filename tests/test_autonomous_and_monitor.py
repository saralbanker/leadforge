"""Focused tests for autonomous discovery, official-site identity extraction, and inbox monitoring."""

from __future__ import annotations

from email.message import EmailMessage
from email.policy import SMTP
import sqlite3

import httpx
import pytest

from leadforge.operational import scheduler
from leadforge.pipeline.autonomous_discovery import (
    _extract_official_identity,
    is_candidate_domain_allowed,
    parse_ddg_results,
    run_autonomous_cycle,
)
from leadforge.pipeline.drafting import LocalLMAdapter
from leadforge.pipeline.monitor import ensure_monitor_tables, process_raw_message
from leadforge.pipeline.workspace import WorkspaceStore


DDG_HTML = """
<html><body>
  <div class="result">
    <a class="result__a" href="https://www.indiamart.com/somepump/">IndiaMART Pump List</a>
    <a class="result__snippet">Directory listing</a>
  </div>
  <div class="result">
    <a class="result__a" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fgin-works.com%2Fdemos%2F05-catalog%2F">Demo Catalog</a>
    <a class="result__snippet">Demo</a>
  </div>
  <div class="result">
    <a class="result__a" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.veritoengineering.com%2Fcontact">Verito Engineering</a>
    <a class="result__snippet">Dosing pump manufacturer in Vatva GIDC, Ahmedabad.</a>
  </div>
</body></html>
"""

OFFICIAL_SITE_HTML = """
<html>
  <head>
    <title>Verito Engineering Pvt Ltd | Dosing Pump Manufacturer</title>
    <meta property="og:site_name" content="Verito Engineering" />
  </head>
  <body>
    <h1>Industrial Dosing Pumps</h1>
    <p>Plot 42, Phase 2, Vatva GIDC, Ahmedabad 382445, Gujarat.</p>
    <a href="mailto:sales@veritoengineering.com">sales@veritoengineering.com</a>
  </body>
</html>
"""


def test_ddg_parser_and_identity_extraction():
    results = parse_ddg_results(DDG_HTML)
    assert len(results) == 1
    assert results[0]["domain"] == "veritoengineering.com"
    assert results[0]["url"] == "https://www.veritoengineering.com/"
    assert is_candidate_domain_allowed("https://www.indiamart.com/foo/") is False
    assert is_candidate_domain_allowed("https://example.org/demos/01/") is False

    ident = _extract_official_identity(OFFICIAL_SITE_HTML, "Fallback", "veritoengineering.com")
    assert ident["company_name"] == "Verito Engineering"
    assert "382445" in ident["address_hint"]


@pytest.mark.anyio
async def test_autonomous_cycle_and_restart_dedup(tmp_path):
    ws = WorkspaceStore(tmp_path / "ws.db")

    class StubLM(LocalLMAdapter):
        def generate_observation(self, evidence):
            return {
                "ok": True,
                "status": "lm_ok",
                "opening_line": "Industrial Dosing Pumps",
                "product_focus": "industrial pumps",
                "raw_output": '{"company_name":"Short","product_focus":"industrial pumps","opening_line":"Industrial Dosing Pumps"}',
                "error": None,
            }

    search_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=DDG_HTML, request=req))
    )
    site_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=OFFICIAL_SITE_HTML, request=req))
    )
    async with search_client, site_client:
        res1 = await run_autonomous_cycle(
            ws, batch_target=3, max_queries=1, query_delay_seconds=0,
            check_mx=False, use_lm=True,
            lm_adapter=StubLM(provider="openai_compat", base_url="http://127.0.0.1:18094", model="qwen3-4b-q4-k-m"),
            search_client=search_client, site_client=site_client,
        )
        assert res1["status"] == "ok"
        assert res1["newly_qualified"] == 1
        assert res1["drafts_created"] == 1
        assert res1["processed"][0]["eligibility_status"] == "held_provider_policy"
        assert ws.get_setting("discovery.query_cursor") == "1"

        # Repeat cycle with same results must NOT duplicate
        res2 = await run_autonomous_cycle(
            ws, batch_target=3, max_queries=1, query_delay_seconds=0,
            check_mx=False, use_lm=False,
            search_client=search_client, site_client=site_client,
        )
        assert res2["newly_qualified"] == 0
        assert res2["counts"]["skipped_duplicate"] >= 1


def test_inbox_monitor_correlation_suppression_and_dedup(tmp_path):
    ws = WorkspaceStore(tmp_path / "ws.db")
    op = scheduler.create_sandbox(tmp_path / "op.db", daily_cap=5)
    ensure_monitor_tables(ws)
    p1, _ = ws.upsert_prospect({
        "business_id": "p_int", "name": "Pump Co", "contact_email": "info@pumpco.example",
        "city": "Ahmedabad", "geo_status": "ahmedabad_confirmed",
    })
    p2, _ = ws.upsert_prospect({
        "business_id": "p_opt", "name": "OptOut Co", "contact_email": "bye@optout.example",
        "city": "Ahmedabad", "geo_status": "ahmedabad_confirmed",
    })

    # Seed diagnostic message
    with sqlite3.connect(ws.path) as conn:
        conn.execute(
            """INSERT INTO diagnostic_messages
               (id, message_id, recipient_email, sender_email, reply_to, subject, authorization_ref, smtp_code, sent_at_utc)
               VALUES ('d1', 'diag-abc@orviontech.xyz', 'founder@example.com', 'hello@orviontech.xyz',
                       'hello@orviontech.xyz', 'Diag', 'auth-1', 250, '2026-12-21T12:00:00Z')"""
        )

    # 1. Diagnostic reply correlation
    dmsg = EmailMessage(policy=SMTP)
    dmsg["From"] = "founder@example.com"
    dmsg["To"] = "hello@orviontech.xyz"
    dmsg["Subject"] = "Re: Diag"
    dmsg["Message-ID"] = "<reply-diag-1@example.com>"
    dmsg["In-Reply-To"] = "<diag-abc@orviontech.xyz>"
    dmsg.set_content("Received cleanly.")
    r1 = process_raw_message(ws, dmsg.as_bytes(), uidvalidity="10", uid="1", operational_store=op)
    assert r1["status"] == "matched_diagnostic"
    # Duplicate ignored on replay/restart
    assert process_raw_message(ws, dmsg.as_bytes(), uidvalidity="10", uid="1", operational_store=op)["status"] == "duplicate"

    # 2. Interested reply
    imsg = EmailMessage(policy=SMTP)
    imsg["From"] = "info@pumpco.example"
    imsg["To"] = "hello@orviontech.xyz"
    imsg["Subject"] = "Re: website"
    imsg["Message-ID"] = "<reply-int-1@pumpco.example>"
    imsg.set_content("Yes, we are interested in the free website redesign.")
    r2 = process_raw_message(ws, imsg.as_bytes(), uidvalidity="10", uid="2", operational_store=op)
    assert r2["status"] == "processed_reply"
    assert r2["result"]["category"] == "INTERESTED_FREE_WEBSITE"
    assert ws.get_prospect(p1["id"])["response_status"] == "INTERESTED_FREE_WEBSITE"

    # 3. Opt-out reply suppresses permanently
    omsg = EmailMessage(policy=SMTP)
    omsg["From"] = "bye@optout.example"
    omsg["To"] = "hello@orviontech.xyz"
    omsg["Subject"] = "Re: website"
    omsg["Message-ID"] = "<reply-opt-1@optout.example>"
    omsg.set_content("Please remove me from your list.")
    r3 = process_raw_message(ws, omsg.as_bytes(), uidvalidity="10", uid="3", operational_store=op)
    assert r3["status"] == "processed_reply"
    assert r3["result"]["category"] == "OPT_OUT"
    assert ws.get_prospect(p2["id"])["eligibility_status"] == "excluded"

    # 4. Unrelated mail ignored without alerting
    umsg = EmailMessage(policy=SMTP)
    umsg["From"] = "newsletter@random.example"
    umsg["To"] = "hello@orviontech.xyz"
    umsg["Subject"] = "Weekly news"
    umsg["Message-ID"] = "<news-1@random.example>"
    umsg.set_content("Random content.")
    r4 = process_raw_message(ws, umsg.as_bytes(), uidvalidity="10", uid="4", operational_store=op)
    assert r4["status"] == "ignored_unrelated"
