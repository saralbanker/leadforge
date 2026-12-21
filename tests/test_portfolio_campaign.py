"""Focused tests for the portfolio free-website campaign, eligibility, response classification, and .env secrets."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from leadforge.control_room_api import create_control_room_router
from leadforge.operational import scheduler
from leadforge.operational.provider import load_env_secret
from leadforge.operational.synthetic import ProtocolError
from leadforge.pipeline import (
    DELIVERY_FAILURE,
    INFO_REQUEST,
    INTERESTED_FREE_WEBSITE,
    NOT_INTERESTED,
    OPT_OUT,
    UNRELATED_OR_UNCERTAIN,
    WorkspaceStore,
    agree_reflect_verb,
    apply_response_event,
    classify_campaign_response,
    possessive,
    render_template,
    run_discovery_pipeline,
    validate_template,
)
from leadforge.pipeline.drafting import LocalLMAdapter
from leadforge.pipeline.runner import run_pipeline


def test_free_portfolio_template_grammar_and_opt_out():
    assert possessive("Jay Mahakali Engineering & Fabricators") == "Jay Mahakali Engineering & Fabricators'"
    assert possessive("Pioneer Hydraulics") == "Pioneer Hydraulics'"
    assert possessive("Pump Engineering Co.") == "Pump Engineering Co.'s"
    assert possessive("Shivanta Corporation") == "Shivanta Corporation's"

    assert agree_reflect_verb("process machinery") == "reflects"
    assert agree_reflect_verb("industrial equipment") == "reflects"
    assert agree_reflect_verb("industrial pumps") == "reflect"
    assert agree_reflect_verb("boiler feed and hydraulic test pumps") == "reflect"
    assert agree_reflect_verb("hydraulic cylinders") == "reflect"
    assert agree_reflect_verb("precision-machined components") == "reflect"

    ws = WorkspaceStore(Path("/tmp") / "test_portfolio_tmpl_ws.db")
    try:
        tmpl = ws.get_template("orvion-website-t1")
        assert tmpl is not None
        assert validate_template(tmpl["subject_template"], tmpl["body_template"])["valid"] is True

        subj_s = render_template(tmpl["subject_template"], {"company_name": "Pioneer Hydraulics"})
        assert subj_s == "A thought about Pioneer Hydraulics' website"
        subj_co = render_template(tmpl["subject_template"], {"company_name": "Pump Engineering Co."})
        assert subj_co == "A thought about Pump Engineering Co.'s website"

        body_mach = render_template(tmpl["body_template"], {
            "product_category": "process machinery",
            "sender_name": "Saral Banker",
            "sender_company": "OrvionTech",
            "opt_out_line": "If you'd prefer not to receive further emails, please let me know.",
        })
        assert "Your process machinery reflects the engineering behind your business." in body_mach
        assert "free website redesign, with no payment or obligation." in body_mach

        body_pumps = render_template(tmpl["body_template"], {
            "product_category": "industrial pumps",
            "sender_name": "Saral Banker",
            "sender_company": "OrvionTech",
            "opt_out_line": "If you'd prefer not to receive further emails, please let me know.",
        })
        assert "Your industrial pumps reflect the engineering behind your business." in body_pumps
    finally:
        ws.path.unlink(missing_ok=True)


def test_response_classification_and_capacity_tracking(tmp_path):
    assert classify_campaign_response("Re: website", "Yes, we are interested! Let's discuss.").category == INTERESTED_FREE_WEBSITE
    assert classify_campaign_response("Re: website", "Can you share more details and examples of your portfolio?").category == INFO_REQUEST
    assert classify_campaign_response("Re: website", "Not interested, thanks.").category == NOT_INTERESTED
    opt = classify_campaign_response("Re: website", "Please remove me from your list.")
    assert opt.category == OPT_OUT and opt.requires_suppression is True
    assert classify_campaign_response("Delivery failed", "5.7.1 rejected", is_dsn=True).category == DELIVERY_FAILURE
    assert classify_campaign_response("Re: website", "Maybe next quarter when we finish moving.").category == UNRELATED_OR_UNCERTAIN

    ws = WorkspaceStore(tmp_path / "ws.db")
    op = scheduler.create_sandbox(tmp_path / "op.db", daily_cap=5)
    p1, _ = ws.upsert_prospect({
        "business_id": "biz_1", "name": "Pump Works", "contact_email": "info@pumpworks.example",
        "city": "Ahmedabad", "geo_status": "ahmedabad_confirmed", "category": "industrial pumps",
    })
    assert p1["eligibility_status"] == "held_provider_policy"

    # Interested triggers founder alert & updates prospect record
    res = apply_response_event(
        ws, sender_email="info@pumpworks.example", subject="Re: website",
        body="Yes, I'm interested in the free website redesign.", operational_store=op,
    )
    assert res["category"] == INTERESTED_FREE_WEBSITE
    assert res["notify_founder"] is True
    assert ws.get_prospect(p1["id"])["response_status"] == INTERESTED_FREE_WEBSITE
    assert len(ws.list_founder_alerts()) == 1

    # Opt-out suppresses permanently in both workspace and operational store
    p2, _ = ws.upsert_prospect({
        "business_id": "biz_2", "name": "No Mail Co", "contact_email": "stop@nomail.example",
        "city": "Ahmedabad", "geo_status": "ahmedabad_confirmed",
    })
    res2 = apply_response_event(
        ws, sender_email="stop@nomail.example", subject="Re: website",
        body="Please don't email us again.", operational_store=op,
    )
    assert res2["category"] == OPT_OUT and res2["suppressed_in_operational"] is True
    assert ws.get_prospect(p2["id"])["eligibility_status"] == "excluded"
    with sqlite3.connect(op.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM permanent_suppressions WHERE value='stop@nomail.example'").fetchone()[0] == 1

    # Project capacity ceiling (default max 5) pauses intake automatically
    ws.set_setting("campaign.project_capacity_max", "2")
    ws.set_prospect_project(p1["id"], project_status="active", domain_hosting_agreed=True)
    p3, _ = ws.upsert_prospect({"business_id": "biz_3", "name": "Third Co", "city": "Ahmedabad", "geo_status": "ahmedabad_confirmed"})
    ws.set_prospect_project(p3["id"], project_status="completed", testimonial_status="voluntary_approved")
    cap = ws.campaign_capacity_status()
    assert cap["occupied_slots"] == 2 and cap["intake_paused"] is True
    assert cap["voluntary_testimonials"] == 1
    with pytest.raises(ValueError, match="capacity"):
        p4, _ = ws.upsert_prospect({"business_id": "biz_4", "name": "Fourth Co", "city": "Ahmedabad", "geo_status": "ahmedabad_confirmed"})
        ws.set_prospect_project(p4["id"], project_status="active")


@pytest.mark.anyio
async def test_pipeline_runner_eligibility_and_indiamart_guard(tmp_path):
    ws = WorkspaceStore(tmp_path / "ws.db")
    # IndiaMART disabled by default
    blocked = await run_discovery_pipeline(ws, city="Ahmedabad", category="Industrial Boilers")
    assert blocked["status"] == "source_restricted"

    class StubLM(LocalLMAdapter):
        def generate_observation(self, evidence):
            return {
                "ok": True,
                "status": "lm_ok",
                "opening_line": "industrial pumps",
                "product_focus": "industrial pumps",
                "raw_output": '{"company_name":"Short","product_focus":"industrial pumps","opening_line":"industrial pumps"}',
                "error": None,
            }

    html = "<html><body><h1>Industrial Pumps</h1><a href='mailto:info@goodpump.example'>info@goodpump.example</a></body></html>"
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, text=html, request=req)
    ))
    async with client:
        out = await run_pipeline(
            ws,
            candidates=[{
                "name": "Good Pump Works",
                "city": "Ahmedabad",
                "area": "Odhav GIDC, Ahmedabad 382415",
                "category": "industrial pumps",
                "website_url": "https://goodpump.example",
            }],
            lm_adapter=StubLM(provider="openai_compat", base_url="http://127.0.0.1:18094", model="qwen3-4b-q4-k-m"),
            http_client=client,
            approve_valid_drafts=True,
        )
    assert out["status"] == "ok"
    assert len(out["drafts"]) == 1
    assert len(out["eligible_draft_ids"]) == 0
    assert len(out["held_policy_draft_ids"]) == 1
    assert out["drafts"][0]["subject"] == "A thought about Good Pump Works' website"
    assert out["authorizes_sending"] is False

    # Control Room API refuses require_eligible=True batch prep for policy-held draft
    op = scheduler.create_sandbox(tmp_path / "op.db", daily_cap=5)
    app = FastAPI()
    app.include_router(create_control_room_router(workspace_db=ws.path, operational_db=op.path))
    tc = TestClient(app)
    draft_id = out["held_policy_draft_ids"][0]
    resp = tc.post("/api/control-room/outreach/prepare-batch", json={
        "campaign": "test", "draft_ids": [draft_id], "require_eligible": True,
    })
    assert resp.status_code == 409

    # Marking eligible without evidence fails
    prospect_id = ws.list_prospects()[0]["id"]
    assert tc.post(f"/api/control-room/prospects/{prospect_id}/eligibility", json={
        "eligibility_status": "eligible_permission", "evidence": "",
    }).status_code == 400
    assert tc.post(f"/api/control-room/prospects/{prospect_id}/eligibility", json={
        "eligibility_status": "eligible_permission", "evidence": "optin-form:2026-12-21",
    }).status_code == 200


def test_env_secret_loader_permissions_and_redaction(tmp_path):
    secret = "fake-app-password-only"
    env_file = tmp_path / ".env"
    env_file.write_text(f'# comment\nGMAIL_APP_PASSWORD="{secret}"\n', encoding="utf-8")
    os.chmod(env_file, 0o644)
    with pytest.raises(ProtocolError) as exc:
        load_env_secret(env_file, "GMAIL_APP_PASSWORD")
    assert secret not in str(exc.value)

    os.chmod(env_file, 0o600)
    assert load_env_secret(env_file, "GMAIL_APP_PASSWORD") == secret.encode("ascii")
    with pytest.raises(ProtocolError) as exc2:
        load_env_secret(env_file, "MISSING_KEY")
    assert secret not in str(exc2.value)
