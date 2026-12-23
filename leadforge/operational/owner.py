"""Local, foreground first-touch batches. No mailbox reads or background activation."""

from base64 import b64decode
from contextlib import closing, nullcontext
import csv
import io
import os
from pathlib import Path
import time
from uuid import uuid4

from . import scheduler, store as persistence
from .database import connect, initialize, publish_new, require_schema, schema_inputs, transaction
from .provider import Provider, account_address, google_submission
from .store import Message, OperationalStore, canonical_json, require
from .synthetic import decode, digest, encode, parse_mail, write_artifact
from .validation import DOMAIN


def _import_exclusions(db, source):
    """Take a conservative snapshot. Include even frozen historical members of uncertain outcome."""
    with closing(connect(source, readonly=True)) as old:
        require_schema(old)
        old.execute("BEGIN")
        control = old.execute("SELECT * FROM control WHERE id=1").fetchone()
        require(control["stopped"] and control["mode"] in ("candidate", "sandbox"),
                "Exclusions require a stopped historical or sandbox database")
        db.executemany("INSERT INTO permanent_suppressions VALUES (?,?,?,?,?,?,?,?)",
                       old.execute("SELECT * FROM permanent_suppressions"))
        pairs = old.execute("""
            SELECT business_id,recipient FROM prior_contacts
            UNION SELECT business,recipient FROM attempts
            UNION SELECT business,recipient FROM messages
            UNION SELECT business_id,email FROM cohort_members
            UNION SELECT business,recipient FROM campaign_members
        """)
        db.executemany("INSERT INTO prior_contacts(business_id,recipient,domain,source) VALUES (?,?,?,?)",
                       ((biz, address, address.rsplit("@", 1)[-1], f"import:{i}")
                        for i, (biz, address) in enumerate(pairs)))
        return dict(source=str(Path(source).resolve()), source_revision=control["revision"],
                    exclusions=db.execute("SELECT count(*) FROM prior_contacts").fetchone()[0],
                    suppressions=db.execute("SELECT count(*) FROM permanent_suppressions").fetchone()[0])


def create(path, *, draft_db, sender, login, daily_cap, exclusions_from, smtp_host):
    require(1 <= daily_cap <= 20, "Choose an owner daily cap from 1 through 20")
    require(DOMAIN.fullmatch(smtp_host) and smtp_host == smtp_host.lower(), "Canonical SMTP hostname required")
    settings = dict(smtp_host=smtp_host, sender=account_address(sender), login=account_address(login or sender),
                    workspace=str(Path(draft_db).resolve(strict=True)), path=str(Path(path).resolve()))
    with closing(connect(settings["workspace"], readonly=True)) as workspace:
        workspace.execute(_DRAFTS + " LIMIT 0")
    with publish_new(path) as staged:
        with closing(connect(staged)) as db:
            initialize(db, schema_inputs(), mode="owner", invalidated_through=0,
                       daily_cap=daily_cap, pacing_seconds=scheduler.PACING_SECONDS)
            with transaction(db):
                settings.update(_import_exclusions(db, exclusions_from))
                db.execute("INSERT INTO operational_events VALUES (1,'OWNER_INITIALIZED',?,?)",
                           (persistence._now(), canonical_json(settings)))
                db.execute("UPDATE control SET revision=1")
    return dict(scheduler.status(OperationalStore(path)), exclusions=settings["exclusions"],
                suppressions=settings["suppressions"])


def _settings(store):
    require(store.status()["mode"] == "owner", "A separate owner database is required")
    info = store.path.stat()
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "Private owner database required")
    with closing(connect(store.path, readonly=True)) as db:
        row = db.execute("SELECT details FROM operational_events WHERE revision=1 AND kind='OWNER_INITIALIZED'").fetchone()
        require(row, "Owner setup is missing")
        settings = decode(row[0].encode())
        require(settings["path"] == str(store.path), "Use the original owner database, not a snapshot")
        return settings


_DRAFTS = """
    SELECT d.id, p.name, o.business_id, d.recipient_email, d.subject, d.body, p.eligibility_status,
           p.eligibility_evidence
    FROM email_drafts d JOIN opportunities o ON o.id=d.opportunity_id
    JOIN prospects p ON p.business_id=o.business_id AND p.contact_email=d.recipient_email
    WHERE d.status='APPROVED' AND d.sent_at IS NULL AND d.validation_valid=1
      AND p.review_status='APPROVED_FOR_DRAFT' AND p.exclusion_status='clear'
      AND p.response_status='none' AND p.eligibility_status!='excluded'
      AND NOT EXISTS (SELECT 1 FROM email_drafts prev JOIN opportunities po ON po.id=prev.opportunity_id
          WHERE prev.sent_at IS NOT NULL AND (po.business_id=o.business_id OR prev.recipient_email=d.recipient_email))
"""


def _eligible(row, basis, settings, *, batch_permission=False):
    if row["eligibility_status"] == "held_provider_policy":
        return batch_permission or (bool(basis.strip()) and not google_submission(settings["smtp_host"]))
    return row["eligibility_status"] in ("eligible_permission", "eligible_self_test") and bool(
        row["eligibility_evidence"].strip())


def _copy(row):
    return dict(draft_ref=row["id"], business=row["business_id"], recipient=row["recipient_email"],
                subject=row["subject"], body=row["body"], eligibility=row["eligibility_status"])


def candidates(workspace, store=None):
    """Read the same deduplicated draft queue for selection and preparation."""
    businesses, addresses = set(), set()
    with closing(connect(workspace, readonly=True)) as ws, (
            closing(connect(store.path, readonly=True)) if store else nullcontext()) as db:
        if db:
            db.execute("BEGIN")
        for row in ws.execute(_DRAFTS + " ORDER BY d.created_at_utc,d.id"):
            biz, addr = row["business_id"], row["recipient_email"]
            if biz in businesses or addr in addresses:
                continue
            if db and db.execute("""SELECT 1 FROM prior_contacts WHERE business_id=? OR recipient=?
                          UNION ALL SELECT 1 FROM attempts WHERE business=? OR recipient=?
                          UNION ALL SELECT 1 FROM permanent_suppressions WHERE (kind='email' AND value=?)
                          OR (kind='domain' AND value=?) LIMIT 1""",
                          (biz, addr, biz, addr, addr, addr.rsplit("@", 1)[-1])).fetchone():
                continue
            businesses.add(biz)
            addresses.add(addr)
            yield row


def _scope(selected, provider_basis, batch_permission):
    scope = dict(copy=selected, provider_basis=provider_basis)
    if batch_permission:
        scope["permission_scope"] = "selected_drafts_only"
    return encode(scope)


def prepare(store, *, count, output, provider_basis, draft_ids=None, batch_permission=False):
    """Choose oldest eligible first touches and freeze the exact drafts as one campaign."""
    settings = _settings(store)
    status = scheduler.status(store)
    require(type(batch_permission) is bool and (not batch_permission or (draft_ids and not provider_basis)),
            "Batch permission requires a specific selection without a provider override")
    require(not provider_basis or not google_submission(settings["smtp_host"]),
            "Gmail requires documented permission or self-test eligibility for this workflow")
    require(1 <= count <= status["daily_cap"] - status["daily_used"], "Requested count exceeds remaining daily cap")
    require(len(provider_basis) <= 1024, "Provider basis is too long")
    require(not Path(output).exists(), "Choose a new batch output path")
    if draft_ids is not None:
        require(len(set(draft_ids)) == len(draft_ids) == count, "Choose distinct drafts")
    selected = []
    for row in candidates(settings["workspace"], store):
        if draft_ids is not None and row["id"] not in draft_ids:
            continue
        if _eligible(row, provider_basis, settings, batch_permission=batch_permission):
            selected.append(_copy(row))
        if len(selected) == count:
            break
    if draft_ids is not None:
        selected.sort(key=lambda item: draft_ids.index(item["draft_ref"]))
    require(len(selected) == count, f"Only {len(selected)} eligible unsent drafts for requested {count}; no batch created")
    frozen = io.StringIO()
    writer = csv.writer(frozen)
    writer.writerow(["business_id", "email"])
    writer.writerows((item["business"], item["recipient"]) for item in selected)
    campaign = "owner-" + uuid4().hex
    scope = _scope(selected, provider_basis, batch_permission)
    scheduler.register_campaign(store, campaign_id=campaign, sender=settings["sender"],
                                frozen_list=frozen.getvalue().encode(), template=scope, daily_cap=count)
    raw = scheduler.prepare(store, draft_db=settings["workspace"], draft_ids=[item["draft_ref"] for item in selected],
                            campaign=campaign, launch=campaign, daily_cap=count)
    batch = decode(raw)
    require([_check_draft(settings, item, provider_basis, batch_permission) for item in batch["messages"]] == selected,
            "Draft changed during preparation")
    write_artifact(output, raw)
    return dict(smtp_host=settings["smtp_host"], launch=campaign, reviewed_sha256=digest(raw), revision=store.status()["revision"],
                sender=settings["sender"], date=batch["date"], messages=selected, provider_basis=provider_basis,
                batch_permission=batch_permission)


def _check_draft(settings, item, basis, batch_permission=False):
    with closing(connect(settings["workspace"], readonly=True)) as ws:
        row = ws.execute(_DRAFTS + " AND d.id=?", (item["draft_ref"],)).fetchone()
    identity = item["identity"]
    mail = parse_mail(b64decode(item["payload_b64"], validate=True))
    require(row and _eligible(row, basis, settings, batch_permission=batch_permission)
            and row["business_id"] == identity["business"]
            and row["recipient_email"] == identity["recipient"] and row["subject"] == identity["subject"]
            and mail.get_content().replace("\r\n", "\n") == _wire_text(row["body"]),
            "Draft, approval or prospect eligibility changed")
    return _copy(row)


def _wire_text(body):
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    return normalized if normalized.endswith("\n") else normalized + "\n"


def authorize(store, raw, *, reviewed_sha256, expected_revision, decision, history_review, provider_basis,
              resume_owner=False, permission_note=""):
    settings = _settings(store)
    require(isinstance(permission_note, str) and len(permission_note) <= 1024, "Invalid permission note")
    batch_permission = bool(permission_note.strip())
    require(history_review and history_review.strip(), "Explicit owner history review required")
    require(digest(raw) == reviewed_sha256, "Reviewed batch digest differs from supplied bytes")
    batch = decode(raw)
    selected = [_check_draft(settings, item, provider_basis, batch_permission) for item in batch["messages"]]
    scope = digest(_scope(selected, provider_basis, batch_permission))
    require(all(item["identity"]["template_sha256"] == scope for item in batch["messages"]),
            "Reviewed copy or provider basis differs from preparation")
    return scheduler.authorize(store, raw, reviewed_sha256=reviewed_sha256, expected_revision=expected_revision,
                               decision=decision, resume_owner=resume_owner, owner_review=dict(
                                   history=history_review, provider_basis=provider_basis, permission_note=permission_note))


def validate_submission(store, provider, launch_id, approved, reviewed_sha256):
    """Independently recheck the owner profile, reviewed identity and current workspace at handoff."""
    settings = _settings(store)
    require(not provider.loopback and (provider.hostname, provider.account, provider.login_account)
            == (settings["smtp_host"], settings["sender"], settings["login"]), "Owner SMTP profile mismatch")
    with closing(connect(store.path, readonly=True)) as db:
        event = db.execute("SELECT details FROM operational_events WHERE kind='LAUNCH_AUTHORIZED' "
                           "ORDER BY revision DESC LIMIT 1").fetchone()
        require(event, "No authorized owner batch")
        grant = decode(event[0].encode())
    batch = grant["reviewed_batch"]
    require(batch["sha256"] == reviewed_sha256 and batch["launch"] == launch_id, "Owner launch changed")
    item = next((item for item in batch["messages"] if item["identity"]["id"] == approved.id), None)
    require(item and Message(**item["identity"]) == approved, "Message outside owner approval")
    review = grant["owner_review"]
    _check_draft(settings, item, review["provider_basis"], bool(review.get("permission_note", "").strip()))


def run(store, provider_config, *, reviewed_sha256):
    """Drain exactly one launch. A restart must name the same reviewed bytes."""
    from .dispatch import dispatch

    settings = _settings(store)
    provider = None
    require(os.environ.get("LEADFORGE_STRICT_OFFLINE") != "1", "Live provider connectivity is disabled")
    while True:
        status, item = scheduler._snapshot(store)
        require(status["batch"] and status["batch"]["sha256"] == reviewed_sha256,
                "Reviewed launch changed or digest mismatch")
        if status["state"] == "waiting":
            time.sleep(max(1, min(5, status["next_eligible_at"] - persistence._now())))
            continue
        if status["state"] != "ready":
            return status
        if provider is None:
            provider = Provider.load(provider_config, protocol="smtp", owner_hostname=settings["smtp_host"])
        outcome = dispatch(store, status["launch"], Message(**item["identity"]),
                           b64decode(item["payload_b64"], validate=True), provider=provider,
                           owner_digest=reviewed_sha256)
        if outcome.state != "accepted":
            return dict(scheduler.status(store), outcome=outcome.state, evidence=outcome.evidence)
