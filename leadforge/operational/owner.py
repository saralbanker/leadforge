"""Local, foreground first-touch batches. No mailbox reads or background activation."""

from base64 import b64decode
from contextlib import closing, nullcontext
import csv
import io
import json
import re
from datetime import datetime
from urllib.parse import urlsplit
import os
from pathlib import Path
import time
from uuid import uuid4

from leadforge.pipeline.first_touch import contact_first_name, first_touch_subject, has_contact_names, render_first_touch

from . import scheduler, store as persistence
from .database import (
    connect, initialize, migrate_owner_control, publish_new, require_schema, schema_inputs, transaction,
)
from .provider import Provider, SPACEMAIL_HOST, SPACEMAIL_QUOTAS, account_address, google_submission, spacemail_submission
from .store import Message, OperationalStore, canonical_json, require
from .synthetic import decode, digest, encode, parse_mail, write_artifact
from .validation import DOMAIN


MAX_DAILY_CAP = 2**53 - 1  # Largest integer the browser can represent exactly.


def _import_exclusions(db, source):
    """Take a conservative snapshot. Include even frozen historical members of uncertain outcome."""
    with closing(connect(source, readonly=True)) as old:
        require_schema(old)
        old.execute("BEGIN")
        control = old.execute("SELECT * FROM control WHERE id=1").fetchone()
        require(control["stopped"] and control["mode"] in ("candidate", "sandbox", "owner"),
                "Exclusions require a stopped historical, sandbox, or owner database")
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
        preserved = {}
        if control["mode"] == "owner":
            # Retain the prior provider's campaign history, SMTP acceptances, and DSNs immutably
            # without sharing the previous mailbox identity.
            for table in ("campaigns", "campaign_steps", "campaign_members", "messages", "attempts", "acceptances"):
                rows = old.execute(f"SELECT * FROM {table}").fetchall()
                if rows:
                    placeholders = ",".join("?" for _ in range(len(rows[0])))
                    db.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)
                preserved[table] = len(rows)
            mb_rows = old.execute("SELECT * FROM mailbox_events").fetchall()
            if mb_rows:
                placeholders = ",".join("?" for _ in range(len(mb_rows[0])))
                db.executemany(f"INSERT INTO mailbox_events VALUES ({placeholders})", mb_rows)
            preserved["mailbox_events"] = len(mb_rows)
        return dict(source=str(Path(source).resolve()), source_revision=control["revision"],
                    source_mode=control["mode"],
                    exclusions=db.execute("SELECT count(*) FROM prior_contacts").fetchone()[0],
                    suppressions=db.execute("SELECT count(*) FROM permanent_suppressions").fetchone()[0],
                    preserved=preserved)


def _validate_daily_cap(daily_cap):
    require(type(daily_cap) is int and 1 <= daily_cap <= MAX_DAILY_CAP,
            "Choose a positive whole number for the daily email limit")


def set_daily_cap(store, daily_cap):
    _validate_daily_cap(daily_cap)
    _settings(store)
    details = {"daily_cap": daily_cap}
    with store._write("OWNER_DAILY_CAP_CHANGED", details) as (db, control, _, _):
        migrate_owner_control(db)
        details["previous_daily_cap"] = control["daily_cap"]
        db.execute(
            "UPDATE control SET daily_cap=?, launch_epoch=launch_epoch+(stopped=0) WHERE id=1", (daily_cap,),
        )


def create(path, *, draft_db, sender, login, daily_cap, exclusions_from, smtp_host):
    _validate_daily_cap(daily_cap)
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
        review = db.execute("""SELECT json_extract(details,'$.sender') FROM operational_events
                               WHERE kind='OWNER_AUTH_REVIEW' ORDER BY revision DESC LIMIT 1""").fetchone()
        settings["visible_from"] = review[0] if review else settings["sender"]
        require(settings["visible_from"] in (settings["sender"], settings["login"]), "Unexpected reviewed identity")
        return settings


_DRAFTS = """
    SELECT d.id, p.name, o.business_id, d.recipient_email, d.subject, d.body, p.eligibility_status,
           p.eligibility_evidence, p.website_domain, p.website_url, p.domain_mx_status,
           p.mx_records_json, p.mailbox_status, p.enriched_at_utc, p.id AS prospect_id
    FROM email_drafts d JOIN opportunities o ON o.id=d.opportunity_id
    JOIN prospects p ON p.business_id=o.business_id AND p.contact_email=d.recipient_email
    WHERE d.status='APPROVED' AND d.sent_at IS NULL AND d.validation_valid=1
      AND p.review_status='APPROVED_FOR_DRAFT' AND p.exclusion_status='clear'
      AND p.response_status='none' AND p.eligibility_status!='excluded'
      AND NOT EXISTS (SELECT 1 FROM email_drafts prev JOIN opportunities po ON po.id=prev.opportunity_id
          WHERE prev.sent_at IS NOT NULL AND (po.business_id=o.business_id OR prev.recipient_email=d.recipient_email))
"""


def _qualified(ws, row):
    """Require recent, independent site and routing evidence. Never infer mailbox existence."""
    from leadforge.normalizer import is_valid_recipient_email, normalize_domain
    from leadforge.enrichment.aggregator import (
        DOMAIN_MX_VALID, MAILBOX_DELIVERABILITY_UNKNOWN, MAILBOX_FREEMAIL, validate_mailbox_candidate,
    )

    def recent(value):
        try:
            stamp = datetime.fromisoformat(value)
            return stamp.tzinfo is not None and 0 <= persistence._now() - stamp.timestamp() <= 30 * 86400
        except (TypeError, ValueError, OverflowError):
            return False

    def official(url):
        try:
            parsed = urlsplit(url)
            return (parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username
                    and normalize_domain(parsed.hostname) == domain)
        except ValueError:
            return False

    address = row["recipient_email"]
    domain = row["website_domain"]
    if (not is_valid_recipient_email(address)[0] or address != address.lower()
            or not DOMAIN.fullmatch(domain) or not official(row["website_url"])
            or row["domain_mx_status"] != DOMAIN_MX_VALID or not recent(row["enriched_at_utc"])
            or row["mailbox_status"] not in (MAILBOX_DELIVERABILITY_UNKNOWN, MAILBOX_FREEMAIL)):
        return False
    mailbox = validate_mailbox_candidate(address)
    if (not mailbox.syntax_valid or mailbox.role_category == "unmonitored"
            or (not mailbox.is_freemail and address.split("@")[1] != domain)):
        return False
    try:
        hosts = json.loads(row["mx_records_json"])
    except (ValueError, TypeError):
        return False
    if not isinstance(hosts, list) or not hosts or not all(
            isinstance(h, str) and DOMAIN.fullmatch(h.lower().removesuffix(".")) for h in hosts):
        return False

    brand = re.sub("[^a-z0-9]", "", row["name"].lower().split()[0]) if row["name"].strip() else ""
    identified = bool(len(brand) >= 3 and brand in domain.split(".")[0])
    published = False
    for evidence in ws.execute("""SELECT * FROM prospect_evidence WHERE prospect_id=?
            AND source_provider='official_website' AND kind IN ('website_observation','email_provenance')""",
            (row["prospect_id"],)):
        if (not official(evidence["source_url"]) or not recent(evidence["observed_at_utc"])
                or not evidence["evidence_ref"]):
            continue
        if evidence["kind"] == "website_observation":
            if row["name"].strip() and row["name"].lower() in evidence["snippet"].lower():
                identified = True
            continue
        try:
            meta = json.loads(evidence["metadata_json"])
        except (ValueError, TypeError):
            continue
        if isinstance(meta, dict) and meta.get("email") == address and (
                meta.get("source_type") == "website_mailto" or (
                    meta.get("source_type") in ("website_body_text", "website_verified")
                    and re.search(r"(?<![\w.%+@-])" + re.escape(address) + r"(?![\w.%+@-])",
                                  evidence["snippet"].lower()))):
            published = True
    return identified and published


def _eligible(row, basis, settings, *, batch_permission=False, require_basis=True):
    if row["eligibility_status"] == "held_provider_policy":
        if batch_permission:
            return True
        if google_submission(settings["smtp_host"]):
            return False
        return bool(basis.strip()) if require_basis else True
    return row["eligibility_status"] in ("eligible_permission", "eligible_self_test") and bool(
        row["eligibility_evidence"].strip())


def _copy(row, body):
    return dict(draft_ref=row["id"], business=row["business_id"], recipient=row["recipient_email"],
                subject=row["subject"], body=body, eligibility=row["eligibility_status"])


def candidates(workspace, store=None):
    """Read the same deduplicated draft queue for selection and preparation."""
    businesses, addresses = set(), set()
    with closing(connect(workspace, readonly=True)) as ws, (
            closing(connect(store.path, readonly=True)) if store else nullcontext()) as db:
        if db:
            db.execute("BEGIN")
        ws.execute("BEGIN")
        subject = first_touch_subject(ws)
        named_contacts = has_contact_names(ws)
        for row in ws.execute(_DRAFTS + " ORDER BY d.created_at_utc,d.id"):
            biz, addr = row["business_id"], row["recipient_email"]
            if biz in businesses or addr in addresses or not _qualified(ws, row):
                continue
            if db and db.execute("""SELECT 1 FROM prior_contacts WHERE business_id=? OR recipient=?
                          UNION ALL SELECT 1 FROM attempts WHERE business=? OR recipient=?
                          UNION ALL SELECT 1 FROM permanent_suppressions WHERE (kind='email' AND value=?)
                          OR (kind='domain' AND value=?) LIMIT 1""",
                          (biz, addr, biz, addr, addr, addr.rsplit("@", 1)[-1])).fetchone():
                continue
            businesses.add(biz)
            addresses.add(addr)
            first_name = contact_first_name(ws, biz, addr) if named_contacts else ""
            yield dict(row, first_name=first_name, subject=subject or row["subject"])


def _scope(selected, provider_basis, batch_permission, source_hashes):
    scope = dict(copy=selected, provider_basis=provider_basis, source_hashes=source_hashes)
    if batch_permission:
        scope["permission_scope"] = "selected_drafts_only"
    return encode(scope)


def prepare(store, *, count, output, provider_basis, draft_ids=None, batch_permission=False, require_basis=True):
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
    source_hashes = {}
    order = {draft_id: index for index, draft_id in enumerate(draft_ids or ())}
    for row in candidates(settings["workspace"], store):
        if draft_ids is not None and row["id"] not in order:
            continue
        if _eligible(row, provider_basis, settings, batch_permission=batch_permission, require_basis=require_basis):
            selected.append(_copy(row, render_first_touch(row["first_name"])))
            source_hashes[row["id"]] = digest(row["body"].encode())
        if len(selected) == count:
            break
    if draft_ids is not None:
        selected.sort(key=lambda item: order[item["draft_ref"]])
    require(len(selected) == count, f"Only {len(selected)} eligible unsent drafts for requested {count}; no batch created")
    frozen = io.StringIO()
    writer = csv.writer(frozen)
    writer.writerow(["business_id", "email"])
    writer.writerows((item["business"], item["recipient"]) for item in selected)
    campaign = "owner-" + uuid4().hex
    scope = _scope(selected, provider_basis, batch_permission, source_hashes)
    scheduler.register_campaign(store, campaign_id=campaign, sender=settings["visible_from"],
                                frozen_list=frozen.getvalue().encode(), template=scope, daily_cap=count)
    raw = scheduler.prepare(store, draft_db=settings["workspace"], draft_ids=[item["draft_ref"] for item in selected],
                            campaign=campaign, launch=campaign, daily_cap=count, reply_to=settings["sender"],
                            owner_copy={item["draft_ref"]: (item["subject"], item["body"]) for item in selected})
    batch = decode(raw)
    require([_check_draft(settings, item, provider_basis, batch_permission, require_basis=require_basis)
             for item in batch["messages"]] == [(item, source_hashes[item["draft_ref"]]) for item in selected],
            "Draft changed during preparation")
    write_artifact(output, raw)
    return dict(smtp_host=settings["smtp_host"], launch=campaign, reviewed_sha256=digest(raw), revision=store.status()["revision"],
                sender=settings["visible_from"], reply_to=settings["sender"], date=batch["date"], messages=selected, provider_basis=provider_basis,
                batch_permission=batch_permission)


def _check_draft(settings, item, basis, batch_permission=False, *, require_basis=True, templated=True):
    with closing(connect(settings["workspace"], readonly=True)) as ws:
        ws.execute("BEGIN")
        row = ws.execute(_DRAFTS + " AND d.id=?", (item["draft_ref"],)).fetchone()
        qualified = row and _qualified(ws, row)
        first_name = ""
        if qualified and templated and has_contact_names(ws):
            first_name = contact_first_name(ws, row["business_id"], row["recipient_email"])
        if row and templated:
            row = dict(row, subject=first_touch_subject(ws) or row["subject"])
    body = row["body"] if row else ""
    if templated:
        body = render_first_touch(first_name)
    identity = item["identity"]
    mail = parse_mail(b64decode(item["payload_b64"], validate=True))
    require(identity["sender"] == settings["visible_from"] and str(mail["Reply-To"]) == settings["sender"]
            and row and qualified and _eligible(row, basis, settings, batch_permission=batch_permission,
                                                require_basis=require_basis)
            and row["business_id"] == identity["business"]
            and row["recipient_email"] == identity["recipient"] and row["subject"] == identity["subject"]
            and mail.get_content().replace("\r\n", "\n") == _wire_text(body),
            "Draft, approval or prospect eligibility changed")
    return _copy(row, body), digest(row["body"].encode())


def _wire_text(body):
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    return normalized if normalized.endswith("\n") else normalized + "\n"


def authorize(store, raw, *, reviewed_sha256, expected_revision, decision, history_review, provider_basis,
              resume_owner=False, permission_note="", require_basis=True):
    settings = _settings(store)
    require(isinstance(permission_note, str) and len(permission_note) <= 1024, "Invalid permission note")
    batch_permission = bool(permission_note.strip())
    require(history_review and history_review.strip(), "Explicit owner history review required")
    require(digest(raw) == reviewed_sha256, "Reviewed batch digest differs from supplied bytes")
    batch = decode(raw)
    selected = []
    source_hashes = {}
    for item in batch["messages"]:
        copy, source_hash = _check_draft(settings, item, provider_basis, batch_permission, require_basis=require_basis)
        selected.append(copy)
        source_hashes[item["draft_ref"]] = source_hash
    scope = digest(_scope(selected, provider_basis, batch_permission, source_hashes))
    require(all(item["identity"]["template_sha256"] == scope for item in batch["messages"]),
            "Reviewed copy or provider basis differs from preparation")
    return scheduler.authorize(store, raw, reviewed_sha256=reviewed_sha256, expected_revision=expected_revision,
                               decision=decision, resume_owner=resume_owner, owner_review=dict(
                                   history=history_review, provider_basis=provider_basis,
                                   permission_note=permission_note, require_basis=require_basis,
                                   source_hashes=source_hashes))


def validate_submission(store, provider, launch_id, approved, reviewed_sha256):
    """Independently recheck the owner profile, reviewed identity and current workspace at handoff."""
    settings = _settings(store)
    require(approved.sender == settings["visible_from"], "Sender changed since review")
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
    source_hashes = review.get("source_hashes")
    _, source_hash = _check_draft(
        settings, item, review["provider_basis"], bool(review.get("permission_note", "").strip()),
        require_basis=bool(review.get("require_basis", True)), templated=source_hashes is not None,
    )
    if source_hashes is not None:
        require(source_hash == source_hashes.get(item["draft_ref"]), "Draft changed since review")
    return settings["sender"]


def provider_quota(smtp_host, *, trial=True):
    """Return applicable provider sending quotas (Spacemail trial=20/hr, paid=500/hr)."""
    if spacemail_submission(smtp_host):
        return {
            **SPACEMAIL_QUOTAS,
            "plan": "trial" if trial else "paid",
            "hourly_cap": SPACEMAIL_QUOTAS["trial_hourly_cap"] if trial else SPACEMAIL_QUOTAS["paid_hourly_cap"],
            "auto_fallback": False,
        }
    return {
        "provider": "Gmail" if google_submission(smtp_host) else (smtp_host or "unconfigured"),
        "plan": "standard",
        "hourly_cap": None,
        "max_recipients_per_message": 50,
        "auto_fallback": False,
    }


def _check_hourly_quota(store, smtp_host, *, now=None, trial=True):
    """Enforce Spacemail's 20 emails/hour trial quota over the trailing 60 minutes."""
    quota = provider_quota(smtp_host, trial=trial)
    cap = quota["hourly_cap"]
    if cap is None:
        return
    ts = persistence._now() if now is None else now
    with closing(connect(store.path, readonly=True)) as db:
        used = db.execute(
            """WITH recent_reservations AS (
                   SELECT a.message_id
                   FROM reservations r JOIN attempts a ON a.id = r.attempt_id
                   WHERE r.created_at >= :cutoff OR r.consumed_at >= :cutoff
               )
               SELECT (SELECT COUNT(*) FROM recent_reservations) +
                      (SELECT COUNT(*) FROM acceptances s
                       WHERE s.accepted_at >= :cutoff AND NOT EXISTS (
                           SELECT 1 FROM recent_reservations r WHERE r.message_id = s.message_id
                       ))""",
            {"cutoff": ts - 3600},
        ).fetchone()[0]
    require(used < cap, f"Provider hourly quota reached ({used}/{cap} in trailing 60 min)")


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
        _check_hourly_quota(store, settings["smtp_host"])
        outcome = dispatch(store, status["launch"], Message(**item["identity"]),
                           b64decode(item["payload_b64"], validate=True), provider=provider,
                           owner_digest=reviewed_sha256)
        if outcome.state != "accepted":
            return dict(scheduler.status(store), outcome=outcome.state, evidence=outcome.evidence)


def _spacemail_submission_trace(ws, diagnostic, mail, timestamp):
    """Correlate an original recipient export with a submission predating Sent archiving."""
    from email.utils import parsedate_to_datetime

    response = diagnostic["smtp_response"]
    queued = re.fullmatch(r"2\.0\.0 Ok: queued as ([A-Za-z0-9]{8,64})", response)
    require(queued, "No Sent confirmation or recorded SpaceMail queue ID.")
    # The same From address may have been used via another provider.
    require(ws.execute("""
        SELECT 1 FROM activity_log WHERE category='diagnostic_send' AND json_valid(details_json)
          AND json_extract(details_json,'$.smtp_host')=? AND json_extract(details_json,'$.smtp_code')=250
          AND json_extract(details_json,'$.message_id')=? AND json_extract(details_json,'$.smtp_response')=?
          AND json_extract(details_json,'$.sender_email')=? AND json_extract(details_json,'$.to')=?
    """, (SPACEMAIL_HOST, diagnostic["message_id"], response, diagnostic["sender_email"],
          diagnostic["recipient_email"])).fetchone(), "No matching SpaceMail submission record.")
    hops = [" ".join(str(h).split()) for h in mail.get_all("Received", [])]
    provider = [hop for hop in hops if f" by {SPACEMAIL_HOST} " in hop]
    require(len(provider) == 1 and provider[0] == hops[-1], "Expected one original SpaceMail submission.")
    trace, _, date = provider[0].rpartition(";")
    expected = (f" by {SPACEMAIL_HOST} (Postfix) with ESMTPSA id {queued[1]}"
                f" for <{diagnostic['recipient_email']}>")
    require(trace.startswith("from ") and trace.endswith(expected), "SpaceMail queue ID or recipient differs.")
    received = parsedate_to_datetime(date.strip())
    sent = datetime.fromisoformat(diagnostic["sent_at_utc"])
    require(received.tzinfo and sent.tzinfo and abs((sent - received).total_seconds()) <= 120
            and abs((sent - timestamp).total_seconds()) <= 120, "SpaceMail submission time differs.")


def review_authentication(store, raw, *, receiver, decision, use_gmail_from=False):
    """Record the owner's review of a trusted recipient export. Never send or resume."""
    from email.utils import parsedate_to_datetime

    from .synthetic import address_header, header, message_id

    settings = _settings(store)
    if use_gmail_from:
        require(settings["smtp_host"] == "smtp.gmail.com" and settings["login"].endswith("@gmail.com"),
                "Only the registered Gmail login can be selected")
    sender = settings["login"] if use_gmail_from else settings["sender"]
    domain = sender.split("@")[1]
    mail = parse_mail(raw)
    require(decision.strip() and DOMAIN.fullmatch(receiver), "Name the receiving authentication server and review")
    require(address_header(mail, "From", synthetic=False) == sender
            and address_header(mail, "Reply-To", synthetic=False) == settings["sender"], "Diagnostic sender differs")
    timestamp = parsedate_to_datetime(str(header(mail, "Date")))
    require(timestamp.tzinfo is not None, "Diagnostic date requires a timezone")
    # Restrict the import to a direct diagnostic with one receiver verdict. A file
    # cannot prove its origin. The owner must check the mailbox and trust boundary.
    verdict = str(header(mail, "Authentication-Results")).lower().split(";")
    require(verdict[0].strip() == receiver, "Wrong receiving authentication server")
    clauses = [re.sub(r"\([^()]*\)", "", item).strip() for item in verdict[1:] if item.strip()]

    def passed(method, field, value):
        results = [s for s in clauses if re.match(method + r"\s*=", s)]
        return (len(results) == 1 and re.match(method + r"=pass\s", results[0])
                and re.search(r"\s" + field + "=" + value + r"(?:\s|$)", results[0]))

    aligned = re.escape(domain)
    # Gmail can retain both submission and receiving Return-Path trace fields.
    # Accept a repeated identical value only, never choose between different senders.
    paths = mail.get_all("Return-Path", [])
    require(paths and all(not getattr(path, "defects", ()) for path in paths)
            and len({str(path).strip() for path in paths}) == 1, "Missing or conflicting Return-Path")
    envelope = str(paths[0]).strip().lower()
    require(re.fullmatch(r"<[^<>\s]+@[^<>\s]+>", envelope)
            and passed("spf", r"smtp\.mailfrom", re.escape(envelope[1:-1]))
            and passed("dkim", r"header\.(?:d|i)", r"(?:[^\s@]*@)?" + aligned)
            and any(re.search(r"(?:^|;)\s*d=" + aligned + r"\s*(?:;|$)", str(sig).lower())
                    for sig in mail.get_all("DKIM-Signature", []))
            and passed("dmarc", r"header\.from", aligned),
            "Require SPF pass and aligned DKIM and DMARC passes on a direct diagnostic")
    mid = message_id(mail)
    recipient = address_header(mail, "To", synthetic=False)
    with closing(connect(settings["workspace"], readonly=True)) as ws:
        diagnostic = ws.execute("""SELECT * FROM diagnostic_messages WHERE message_id=? AND sender_email=?
                AND recipient_email=? AND reply_to=? AND smtp_code=250
                AND trim(reply_received_at_utc)<>'' AND trim(authorization_ref)<>''""",
                (mid, sender, recipient, settings["sender"])).fetchone()
        require(diagnostic, "Match an authorized diagnostic and correlated reply")
        evidence = "sent_folder"
        if diagnostic["sent_folder_confirmed"] != 1:
            require(settings["smtp_host"] == SPACEMAIL_HOST, "Match a confirmed Sent copy")
            _spacemail_submission_trace(ws, diagnostic, mail, timestamp)
            evidence = "spacemail_queue_trace"
    details = dict(sender=sender, receiver=receiver, message_id=mid, sha256=digest(raw), decision=decision,
                   submission_evidence=evidence)
    with store._write("OWNER_AUTH_REVIEW", details) as (db, ctl, now, _):
        require(ctl["mode"] == "owner" and ctl["stopped"], "Pause before recording sender evidence")
        last_failure = db.execute("""SELECT max(ts) FROM operational_events WHERE kind IN
            ('OWNER_DSN','ATTEMPT_CANCELLED','TRANSMISSION_RESULT')""").fetchone()[0]
        require(max(now - 7 * 86400, last_failure or 0) < timestamp.timestamp() <= now,
                "Use a fresh recipient diagnostic after the last transmission or DSN")
        require(not db.execute("""SELECT 1 FROM operational_events WHERE kind='OWNER_AUTH_REVIEW'
            AND json_extract(details,'$.message_id')=?""", (details["message_id"],)).fetchone(),
            "Diagnostic already recorded")
    return details
