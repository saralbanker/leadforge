"""Phase R3 unit & integration tests for ETL reproducibility, discovery grounding, BQ-6, and test isolation (D12-D19)."""

from __future__ import annotations

import asyncio
import json
import socket
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dns.asyncresolver
import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import e1_build_list as B  # noqa: E402
import e1_lib as L  # noqa: E402
import e1_reconcile as R  # noqa: E402
from leadforge.enrichment import http_fetch  # noqa: E402
from leadforge.enrichment.aggregator import DOMAIN_MX_VALID, EmailCandidateAggregator  # noqa: E402
from leadforge.enrichment.website import WebsiteProvider  # noqa: E402
from scripts.reconstruct_db_from_truth import DEFAULT_BACKUP_DB, build_lean_database  # noqa: E402
from test_discovery_to_draft import BIZ, FORM, _page  # noqa: E402
from test_dispatch_safety import _init_truth_repo  # noqa: E402
from test_reconcile_readonly import _FakeReadOnlyImapClient, _init_truth, _make_reply_msg, _make_sent_msg  # noqa: E402

NOW = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)


def test_r3_etl_is_deterministic_across_repeated_runs_and_excludes_unresolved_attempts(tmp_path):
    truth, _ = _init_truth_repo(
        tmp_path / "t",
        now=NOW,
        prior_attempts=[[
            "att_unres_1", "2026-12-10T09:50:00Z", "E1_TEST", "biz-1",
            "sales@acmepumps.in", "1", "initiated", "<pre@orviontech.xyz>", "", "",
        ]],
    )
    db1 = tmp_path / "one.db"
    db2 = tmp_path / "two.db"
    extract_tmp = tmp_path / "extract"

    c1 = build_lean_database(backup_db=DEFAULT_BACKUP_DB, truth_dir=truth, extract_tmp_dir=extract_tmp, output_db=db1)
    c2 = build_lean_database(backup_db=DEFAULT_BACKUP_DB, truth_dir=truth, extract_tmp_dir=extract_tmp, output_db=db2)
    assert c1 == c2

    with sqlite3.connect(db1) as conn1, sqlite3.connect(db2) as conn2:
        dump1 = list(conn1.iterdump())
        dump2 = list(conn2.iterdump())
        assert dump1 == dump2
        # Unresolved attempt excluded in prior_contacts, zero fabricated business source URLs
        prior = conn1.execute("SELECT recipient, source FROM prior_contacts WHERE source='attempts.csv'").fetchall()
        assert prior == [("sales@acmepumps.in", "attempts.csv")]
        urls = conn1.execute("SELECT COUNT(*) FROM businesses WHERE source_url != ''").fetchone()[0]
        assert urls == 0


def test_r3_etl_rejects_mismatched_freeze_hash_and_preserves_existing_db(tmp_path):
    truth, _ = _init_truth_repo(tmp_path / "t", now=NOW)
    out = tmp_path / "valid.db"
    out.write_bytes(b"VALID_MIRROR_BYTES")
    # Corrupt cohort list after freeze
    with (truth / "cohorts" / "E1_TEST.list.csv").open("a", encoding="utf-8") as f:
        f.write("biz-extra,Extra,p,a,Hello,,e@x.in,role,https://x.in,,obs,https://x.in,0,0\n")
    with pytest.raises(ValueError, match="header|sha256|column"):
        build_lean_database(backup_db=DEFAULT_BACKUP_DB, truth_dir=truth, extract_tmp_dir=tmp_path / "ext", output_db=out)
    assert out.read_bytes() == b"VALID_MIRROR_BYTES"


def test_r3_website_provider_redirect_attribution_and_cross_domain_rejection():
    http_fetch.clear_cache()

    async def _run():
        provider = WebsiteProvider(timeout_seconds=2.0, max_subpages=1)

        # 1. Same-business redirect (acme.example -> www.acme.example/contact-new) preserves final URL
        resp_home = MagicMock(status_code=200, url="https://www.acme.example/home", text='<a href="/contact-new">Contact</a>')
        resp_contact = MagicMock(status_code=200, url="https://www.acme.example/contact-new", text='<p>Email rajesh@acme.example</p>')

        async def _same_dom_get(url, *args, **kwargs):
            return resp_home if url.rstrip("/") == "https://acme.example" else resp_contact

        with patch.object(httpx.AsyncClient, "get", side_effect=_same_dom_get):
            res = await provider.enrich({"name": "Acme", "website_domain": "acme.example"})
        assert res and res[0].source_url == "https://www.acme.example/contact-new"
        assert res[0].metadata["evidence_snippet"] and res[0].metadata["evidence_ref"].startswith("sha256:")

        # 2. Cross-domain redirect (acme.example -> thirdparty.example) is rejected
        http_fetch.clear_cache()
        resp_cross = MagicMock(status_code=200, url="https://thirdparty.example/contact", text="<p>sales@acme.example</p>")
        with patch.object(httpx.AsyncClient, "get", return_value=resp_cross):
            res_cross = await provider.enrich({"name": "Acme", "website_domain": "acme.example"})
        assert res_cross == []

    asyncio.run(_run())


def test_r3_discovery_validates_selected_mailbox_domain_and_persists_evidence(tmp_path, monkeypatch):
    # Website domain acme.example has MX, but selected mailbox is on nomail.example (Null MX) -> rejected!
    async def _fake_resolve(domain, rdtype):
        assert rdtype == "MX"
        if domain == "acme.example":
            return [SimpleNamespace(exchange="mx.acme.example.")]
        if domain == "nomail.example":
            return [SimpleNamespace(exchange=".")]
        raise AssertionError(f"unexpected domain {domain}")

    monkeypatch.setattr(dns.asyncresolver, "resolve", _fake_resolve)

    biz_cross_mail = dict(BIZ, contact_email="sales@nomail.example", website_domain="acme.example")
    pages = [("https://acme.example/contact", _page(FORM + "<p>Email sales@nomail.example for quotes.</p>"))]
    agg = EmailCandidateAggregator(verify_mx=True, require_provenance=True)
    row_bad, why_bad = asyncio.run(B.run_website_discovery_and_validate(biz_cross_mail, "Vatva", aggregator=agg, pages=pages))
    assert row_bad is None and "DOMAIN_NULL_MX" in (why_bad or "")

    # Valid selected mailbox domain passes, includes evidence snippet/ref, validates full rendered draft, and persists to SQLite
    biz_ok = dict(BIZ, contact_email="sales@acme.example", website_domain="acme.example")
    pages_ok = [("https://acme.example/contact", _page(FORM + "<p>Email sales@acme.example for quotes.</p>"))]
    row_ok, why_ok = asyncio.run(B.run_website_discovery_and_validate(biz_ok, "Vatva", aggregator=agg, pages=pages_ok))
    assert why_ok is None and row_ok is not None
    assert row_ok["domain_mx_status"] == DOMAIN_MX_VALID
    assert row_ok["evidence_snippet"] and row_ok["evidence_ref"].startswith("sha256:")

    # Render and validate final draft
    tpl_good = "Subject: {Company} check\n\n{greeting}\nSaw {observation} while checking {product} in {area}.\n"
    rendered, issues = B.render_and_validate_draft(tpl_good, row_ok)
    assert not issues and "Acme Valves" in rendered

    tpl_bad = "Subject: {Company}\n\n{greeting}\nMost manufacturers lose 2-3 quote requests a month.\n"
    with pytest.raises(ValueError, match="BQ-3"):
        B.render_and_validate_draft(tpl_bad, row_ok)

    # Integrated WebsiteProvider path (pages=None) with mocked HTTP & DNS MX
    http_fetch.clear_cache()
    resp_wp = MagicMock(status_code=200, url="https://acme.example/contact", text=_page(FORM + '<a href="mailto:sales@acme.example">Email</a>'))
    with patch.object(httpx.AsyncClient, "get", return_value=resp_wp):
        row_wp, why_wp = asyncio.run(B.run_website_discovery_and_validate(dict(BIZ, contact_email=""), "Vatva", aggregator=agg, pages=None))
    assert why_wp is None and row_wp is not None and row_wp["email"] == "sales@acme.example"

    # Persist into lean SQLite DB
    truth, _ = _init_truth_repo(tmp_path / "t", now=NOW)
    db_path = tmp_path / "v2.db"
    build_lean_database(backup_db=DEFAULT_BACKUP_DB, truth_dir=truth, extract_tmp_dir=tmp_path / "ext", output_db=db_path)
    B.persist_validation_records(db_path, [row_ok])
    with sqlite3.connect(db_path) as conn:
        vc = conn.execute("SELECT domain_mx_status, mailbox_status FROM validation_checks WHERE contact_email=?", ("sales@acme.example",)).fetchall()
        assert vc == [(DOMAIN_MX_VALID, row_ok["mailbox_status"])]


def test_r3_stage1_template_line7_flagged_without_mutating_truth():
    stage1_tpl = Path("/home/virus/leadforge_truth/templates/E1_STAGE1_T1.txt")
    if not stage1_tpl.exists():
        pytest.skip("authoritative truth template unavailable")
    issues = B.audit_template_grounding(stage1_tpl)
    assert any("lose 2–3 quote requests" in i or "lose 2-3 quote requests" in i for i in issues)


def test_r3_bq6_denominators_and_persistent_bq5(tmp_path):
    truth = _init_truth(tmp_path)
    sent_msgs = [
        _make_sent_msg("mid-jiya@orviontech.xyz", "info@jiyaenterprise.com", "Jiya check", "Hello,\nSaw your site.\n", "Mon, 26 Oct 2026 04:42:30 +0000"),
        _make_sent_msg("mid-unsub@orviontech.xyz", "buyer@exampleco.in", "Example check", "Hello,\nChecking in.\n", "Mon, 26 Oct 2026 04:43:00 +0000"),
        _make_sent_msg("mid-pos@orviontech.xyz", "founder@goodco.in", "GoodCo check", "Hello,\nFinal note.\n", "Mon, 26 Oct 2026 04:44:00 +0000"),
    ]
    dsn_jiya = K_make_dsn("mid-jiya@orviontech.xyz", "info@jiyaenterprise.com")
    reply_unsub = _make_reply_msg("rep-unsub@exampleco.in", "buyer@exampleco.in", "mid-unsub@orviontech.xyz", "Re: Example check", "Please unsubscribe me.", "Tue, 27 Oct 2026 06:00:00 +0000")
    reply_pos = _make_reply_msg("rep-pos@goodco.in", "founder@goodco.in", "mid-pos@orviontech.xyz", "Re: GoodCo check", "Yes, please send details.", "Wed, 28 Oct 2026 07:00:00 +0000")

    folders = {
        "[Gmail]/Sent Mail": sent_msgs,
        "INBOX": [dsn_jiya],
        "[Gmail]/Spam": [reply_unsub],
        "[Gmail]/All Mail": [reply_pos],
    }
    rc1 = R.main([], source=L.ImapSource(client=_FakeReadOnlyImapClient(folders)), truth=truth, now=NOW, identity="orvionstudio.co@gmail.com")
    assert rc1 == 0
    # Run 2 with identical snapshot: BQ-5 & BQ-6 must persist historical counts!
    rc2 = R.main([], source=L.ImapSource(client=_FakeReadOnlyImapClient(folders)), truth=truth, now=NOW + timedelta(minutes=1), identity="orvionstudio.co@gmail.com")
    assert rc2 == 0
    st = json.loads((truth / "reconcile_state.json").read_text(encoding="utf-8"))
    assert st["bq5_summary"][R.BQ5_HARD_BOUNCE_5XX] == 1
    assert st["bq5_summary"][R.BQ5_UNSUBSCRIBE] == 1
    assert st["bq5_summary"][R.BQ5_REPLY_POSITIVE] == 1
    bq6 = st["bq6_summary"]
    assert bq6["eligible_verified"] == 3
    assert bq6["accepted"] == 3
    assert bq6["hard_bounces"] == 1
    assert bq6["unbounced_delivered"] == 2
    assert bq6["human_replies"] == 2
    assert bq6["unsubscribes"] == 1
    assert bq6["qualified_positive_responses"] == 0


def K_make_dsn(orig_mid: str, rcpt: str) -> bytes:
    import e1_testkit as K
    return K.make_dsn("failed", orig_mid, rcpt, status="5.7.1", dsn_id="dsn-jiya@google.com", date="Mon, 26 Oct 2026 04:42:32 +0000").as_bytes()


def test_r3_strict_offline_blocks_subprocess_external_egress():
    with pytest.raises(ConnectionRefusedError):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 53))
        finally:
            s.close()
    proc = subprocess.run(
        [sys.executable, "-c", "import socket; s=socket.socket(); s.connect(('1.1.1.1', 80))"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
