"""Single supported automated pipeline entry point for OrvionTech LeadForge.

Stages orchestrated without manual per-stage scripts:
  1. Permitted official-website qualification (with project-capacity pause check)
  2. Official website & contact extraction + MX check (distinct from mailbox validity)
  3. Historical exclusion & permanent suppression checks
  4. Persistent local Qwen3-4B factual extraction (optional; zero rewriting)
  5. Deterministic template rendering, grammatical agreement & draft validation
  6. Outreach eligibility separation (`eligible_*` vs `held_provider_policy`)
  7. Optional batch preparation for ONLY policy-eligible approved drafts (never authorizes sending)
  8. Response classification & project-capacity inspection

Never bypasses STOP, CMP-34, provider eligibility, or exact-batch authorization.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Sequence

import httpx

from leadforge.operational import scheduler
from leadforge.operational.provider import preflight_smtp_auth
from leadforge.operational.store import OperationalStore
from leadforge.operational.synthetic import digest, write_artifact

from .autonomous_discovery import run_autonomous_cycle
from .discovery import load_exclusions, run_official_site_pipeline
from .drafting import LocalLMAdapter, generate_draft
from .responses import apply_response_event
from .workspace import WorkspaceStore


async def run_pipeline(
    workspace: WorkspaceStore,
    *,
    candidates: Optional[Sequence[Dict[str, Any]]] = None,
    operational_db: Optional[str | Path] = None,
    source_db: Optional[str | Path] = None,
    template_id: str = "orvion-website-t1",
    use_lm: bool = True,
    lm_adapter: Optional[LocalLMAdapter] = None,
    check_mx: bool = False,
    enrich_websites: bool = True,
    http_client: Optional[httpx.AsyncClient] = None,
    approve_valid_drafts: bool = False,
) -> Dict[str, Any]:
    """Run the automated qualify -> extract -> draft -> eligibility-check pipeline."""
    capacity = workspace.campaign_capacity_status()
    if capacity["intake_paused"]:
        return {
            "status": "intake_paused",
            "reason": f"Project capacity reached ({capacity['occupied_slots']}/{capacity['capacity_max']}).",
            "capacity": capacity,
            "discovery": None,
            "drafts": [],
            "eligible_draft_ids": [],
            "held_policy_draft_ids": [],
            "authorizes_sending": False,
        }

    discovery_result = None
    if candidates:
        discovery_result = await run_official_site_pipeline(
            workspace,
            candidates,
            enrich_websites=enrich_websites,
            check_mx=check_mx,
            operational_db=operational_db,
            source_db=source_db,
            http_client=http_client,
        )

    template = workspace.get_template(template_id)
    if not template:
        raise ValueError(f"Template '{template_id}' not found")

    exclusions = load_exclusions(operational_db=operational_db, source_db=source_db)
    settings = workspace.get_settings()

    # Reuse one persistent httpx.Client across all LM calls when talking to llama-server.
    created_client: Optional[httpx.Client] = None
    adapter = lm_adapter
    if use_lm and adapter is None:
        base_adapter = LocalLMAdapter.from_settings(settings)
        created_client = httpx.Client(timeout=base_adapter.timeout_seconds)
        adapter = LocalLMAdapter(
            provider=base_adapter.provider,
            base_url=base_adapter.base_url,
            model=base_adapter.model,
            timeout_seconds=base_adapter.timeout_seconds,
            temperature=base_adapter.temperature,
            client=created_client,
        )

    draft_summaries: List[Dict[str, Any]] = []
    eligible_draft_ids: List[str] = []
    held_policy_draft_ids: List[str] = []
    try:
        target_ids = set(discovery_result["prospect_ids"]) if discovery_result else None
        for prospect in workspace.list_prospects(limit=200):
            if target_ids is not None and prospect["id"] not in target_ids:
                continue
            if prospect["exclusion_status"] != "clear" or prospect["geo_status"] == "outside_ahmedabad":
                continue
            if not prospect["contact_email"]:
                continue
            # Ensure prospect has a draft using the verified template + grounded LM extraction.
            draft_data = generate_draft(
                prospect=prospect,
                template=template,
                settings=settings,
                lm_adapter=adapter,
                use_lm=use_lm,
                exclusions=exclusions,
            )
            saved = workspace.save_draft(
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
            if approve_valid_drafts and saved["validation_valid"]:
                saved = workspace.set_draft_status(
                    saved["id"], "APPROVED", "Auto-validated draft copy (does not authorize sending)"
                )
            if prospect["eligibility_status"] in {"eligible_permission", "eligible_self_test"} and prospect.get("eligibility_evidence"):
                eligible_draft_ids.append(saved["id"])
            else:
                held_policy_draft_ids.append(saved["id"])
            draft_summaries.append({
                "draft_id": saved["id"],
                "business_id": prospect["business_id"],
                "company_name": prospect["name"],
                "recipient_email": saved["recipient_email"],
                "subject": saved["subject"],
                "generation_mode": saved["generation_mode"],
                "lm_status": saved["lm_status"],
                "validation_valid": saved["validation_valid"],
                "eligibility_status": prospect["eligibility_status"],
                "status": saved["status"],
            })
    finally:
        if created_client is not None:
            created_client.close()

    workspace.log_activity(
        "pipeline_run",
        f"Pipeline generated {len(draft_summaries)} drafts "
        f"({len(eligible_draft_ids)} eligible, {len(held_policy_draft_ids)} held for provider policy).",
    )
    return {
        "status": "ok",
        "capacity": workspace.campaign_capacity_status(),
        "discovery": discovery_result,
        "drafts": draft_summaries,
        "eligible_draft_ids": eligible_draft_ids,
        "held_policy_draft_ids": held_policy_draft_ids,
        "authorizes_sending": False,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--workspace-db", required=True, help="Workspace SQLite DB path")
    parser.add_argument("--operational-db", help="Operational SQLite DB path (read-only for exclusions unless sandbox)")
    parser.add_argument("--source-db", help="Legacy source SQLite DB for read-only exclusion checks")
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser("run", help="Run qualify -> extract -> draft -> eligibility pipeline")
    run_cmd.add_argument("--candidates", help="JSON file of permitted public-search official-site candidates")
    run_cmd.add_argument("--template-id", default="orvion-website-t1")
    run_cmd.add_argument("--no-lm", action="store_true")
    run_cmd.add_argument("--check-mx", action="store_true")
    run_cmd.add_argument("--no-enrich", action="store_true")
    run_cmd.add_argument("--approve-valid", action="store_true", help="Mark validated drafts APPROVED (never authorizes sending)")

    cap_cmd = sub.add_parser("status", help="Inspect campaign capacity, eligibility counts, and operational hold state")

    smtp_cmd = sub.add_parser("smtp-preflight", help="Run TLS + EHLO + AUTH-only preflight using private 0600 .env")
    smtp_cmd.add_argument("--host", default="smtp.gmail.com")
    smtp_cmd.add_argument("--port", type=int, default=465)
    smtp_cmd.add_argument("--login", required=True)
    smtp_cmd.add_argument("--env-file", required=True)
    smtp_cmd.add_argument("--env-key", default="GMAIL_APP_PASSWORD")

    resp_cmd = sub.add_parser("classify-response", help="Classify one incoming reply and update workspace record")
    resp_cmd.add_argument("--sender", required=True)
    resp_cmd.add_argument("--subject", default="")
    resp_cmd.add_argument("--body", default="")
    resp_cmd.add_argument("--dsn", action="store_true")
    resp_cmd.add_argument("--evidence", default="")

    prep_cmd = sub.add_parser("prepare-eligible-batch", help="Prepare review artifact containing ONLY policy-eligible approved drafts")
    prep_cmd.add_argument("--campaign", required=True)
    prep_cmd.add_argument("--launch", required=True)
    prep_cmd.add_argument("--daily-cap", type=int, default=5)
    prep_cmd.add_argument("--send-date")
    prep_cmd.add_argument("--output", required=True)

    auto_cmd = sub.add_parser("discover-auto", help="Autonomous public-search discovery -> enrich -> Qwen3 -> draft cycle")
    auto_cmd.add_argument("--batch-target", type=int, default=6)
    auto_cmd.add_argument("--max-queries", type=int, default=4)
    auto_cmd.add_argument("--query-delay", type=float, default=2.0)
    auto_cmd.add_argument("--no-lm", action="store_true")
    auto_cmd.add_argument("--no-mx", action="store_true")
    auto_cmd.add_argument("--metrics-path")

    _ = cap_cmd
    args = parser.parse_args(argv)
    ws = WorkspaceStore(args.workspace_db)

    if args.command == "status":
        out: Dict[str, Any] = {
            "capacity": ws.campaign_capacity_status(),
            "workspace": ws.summary_counts(),
            "founder_alerts": ws.list_founder_alerts(limit=10),
        }
        if args.operational_db and Path(args.operational_db).exists():
            out["operational"] = scheduler.status(OperationalStore(args.operational_db))
        print(json.dumps(out, indent=2))
        return 0

    if args.command == "smtp-preflight":
        result = preflight_smtp_auth(
            hostname=args.host,
            port=args.port,
            login=args.login,
            secret_file=Path(args.env_file),
            secret_env_key=args.env_key,
        )
        print(json.dumps(result, indent=2))
        return 0 if result["outcome"] == "authenticated" else 2

    if args.command == "classify-response":
        op = OperationalStore(args.operational_db) if args.operational_db and Path(args.operational_db).exists() else None
        result = apply_response_event(
            ws,
            sender_email=args.sender,
            subject=args.subject,
            body=args.body,
            is_dsn=args.dsn,
            operational_store=op,
            evidence_ref=args.evidence,
        )
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "discover-auto":
        result = asyncio.run(
            run_autonomous_cycle(
                ws,
                batch_target=args.batch_target,
                max_queries=args.max_queries,
                query_delay_seconds=args.query_delay,
                operational_db=args.operational_db,
                source_db=args.source_db,
                check_mx=not args.no_mx,
                use_lm=not args.no_lm,
                metrics_path=args.metrics_path,
            )
        )
        print(json.dumps(result, indent=2))
        return 0 if result["status"] in {"ok", "daily_target_reached", "intake_paused"} else 1

    if args.command == "prepare-eligible-batch":
        if not args.operational_db or not Path(args.operational_db).exists():
            print("Operational DB required for prepare-eligible-batch", file=sys.stderr)
            return 2
        capacity = ws.campaign_capacity_status()
        if capacity["intake_paused"]:
            print(json.dumps({"status": "intake_paused", "capacity": capacity}, indent=2))
            return 2
        eligible_biz = {
            p["business_id"]
            for p in ws.list_prospects(limit=500)
            if p["eligibility_status"] in {"eligible_permission", "eligible_self_test"}
            and p.get("eligibility_evidence")
            and p["exclusion_status"] == "clear"
        }
        draft_ids = [
            d["id"]
            for d in ws.list_drafts(status="APPROVED", limit=500)
            if d.get("sent_at") is None and d["business_id"] in eligible_biz
        ][: args.daily_cap]
        if not draft_ids:
            print(json.dumps({"status": "no_eligible_drafts", "eligible_businesses": len(eligible_biz), "authorizes_sending": False}, indent=2))
            return 0
        raw = scheduler.prepare(
            OperationalStore(args.operational_db),
            draft_db=ws.path,
            draft_ids=draft_ids,
            campaign=args.campaign,
            launch=args.launch,
            daily_cap=args.daily_cap,
            send_date=args.send_date,
        )
        write_artifact(args.output, raw)
        print(json.dumps({"launch": args.launch, "draft_count": len(draft_ids), "reviewed_sha256": digest(raw), "authorizes_sending": False}, indent=2))
        return 0

    candidates = None
    if args.candidates:
        candidates = json.loads(Path(args.candidates).read_text(encoding="utf-8"))
    result = asyncio.run(
        run_pipeline(
            ws,
            candidates=candidates,
            operational_db=args.operational_db,
            source_db=args.source_db,
            template_id=args.template_id,
            use_lm=not args.no_lm,
            check_mx=args.check_mx,
            enrich_websites=not args.no_enrich,
            approve_valid_drafts=args.approve_valid,
        )
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
