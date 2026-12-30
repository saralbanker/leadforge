"""One first-touch scheduler backed by reviewed SQLite launch events."""

from base64 import b64decode, b64encode
from contextlib import closing, nullcontext
import csv
from dataclasses import asdict
from datetime import date, datetime, timezone
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime
import io
from uuid import uuid4

from . import store as persistence
from .database import connect, require_schema
from .deliverability import delivery_summary
from .dispatch import _validated_wire_payload, dispatch
from .store import IST, Campaign, Denied, Launch, Message, require
from .synthetic import decode, digest, encode

START_MINUTE = 10 * 60
END_MINUTE = 17 * 60
DEFAULT_CAP = 5
MAX_CAP = 30
PACING_SECONDS = 120
WEEKDAYS = 31


def create_sandbox(path, *, daily_cap):
    require(1 <= daily_cap <= MAX_CAP, "Daily cap must be between 1 and 30")
    return persistence.OperationalStore.create_sandbox(path, daily_cap=daily_cap, pacing_seconds=PACING_SECONDS)


def register_campaign(store, *, campaign_id, sender, frozen_list, template, daily_cap):
    control = store.status()
    cap = control["daily_cap"] if control["mode"] == "owner" else MAX_CAP
    require(1 <= daily_cap <= cap and template.strip(), "Campaign cap and reviewed template required")
    rows = csv.DictReader(io.StringIO(frozen_list.decode("utf-8-sig"), newline=""), strict=True)
    require(rows.fieldnames and len(set(rows.fieldnames)) == len(rows.fieldnames)
            and {"business_id", "email"} <= set(rows.fieldnames), "Frozen CSV requires business_id and email columns")
    members = []
    for row in rows:
        require(None not in row and all(value is not None for value in row.values()), "Malformed frozen CSV row")
        members.append((row["business_id"], row["email"]))
    campaign = Campaign(campaign_id, sender, digest(frozen_list), daily_cap, daily_cap,
                        START_MINUTE, END_MINUTE, WEEKDAYS, PACING_SECONDS, 86400)
    store.register_campaign(campaign, steps=[(1, digest(template), 0)], members=members)
    return {"campaign": campaign.id, "members": len(members), "list_sha256": campaign.list_sha256,
            "template_sha256": digest(template)}


def prepare(store, *, draft_db, draft_ids, campaign, launch, daily_cap, send_date=None, reply_to=None, owner_copy=None):
    """Read selected approved drafts as input and serialize a private review artifact."""
    require(1 <= len(draft_ids) <= daily_cap and len(set(draft_ids)) == len(draft_ids),
            "Choose distinct approved draft IDs within the requested cap")
    with closing(connect(store.path, readonly=True)) as db:
        require_schema(db)
        control = db.execute("SELECT mode, daily_cap FROM control WHERE id=1").fetchone()
        cap = control["daily_cap"] if control["mode"] == "owner" else MAX_CAP
        require(daily_cap <= cap and (owner_copy is None or control["mode"] == "owner"),
                "Requested cap or copy exceeds the scheduler scope")
        policy = db.execute("""SELECT c.sender, c.daily_cap, s.template_sha256 FROM campaigns c
                               JOIN campaign_steps s ON s.campaign=c.id AND s.step=1 WHERE c.id=?""",
                            (campaign,)).fetchone()
        require(policy, "Unknown frozen campaign")
        require(daily_cap <= policy["daily_cap"], "Requested cap exceeds frozen campaign cap")
        members = set(map(tuple, db.execute(
            "SELECT business, recipient FROM campaign_members WHERE campaign=?", (campaign,)
        )))
    now = datetime.fromtimestamp(persistence._now(), timezone.utc)
    today = now.astimezone(IST).date()
    batch_date = today if send_date is None else date.fromisoformat(send_date)
    if send_date is not None:
        require(batch_date >= today and batch_date.weekday() < 5,
                "Proposed send date must be an upcoming IST weekday")
    messages = []
    with closing(connect(draft_db, readonly=True)) as drafts:
        drafts.execute("BEGIN")
        for draft_id in draft_ids:
            draft = drafts.execute("""SELECT o.business_id, d.recipient_email, d.subject, d.body
                                      FROM email_drafts d JOIN opportunities o ON o.id=d.opportunity_id
                                      WHERE d.id=? AND d.status='APPROVED' AND d.sent_at IS NULL""",
                                   (draft_id,)).fetchone()
            require(draft and draft["subject"].strip() and draft["body"].strip(),
                    "Selected draft is missing, already sent or lacks approved copy")
            require((draft["business_id"], draft["recipient_email"]) in members,
                    "Selected draft does not match the frozen business and recipient")
            sender = policy["sender"]
            mid = f"{uuid4().hex}@{sender.rsplit('@', 1)[1]}"
            subject, body = owner_copy[draft_id] if owner_copy is not None else (draft["subject"], draft["body"])
            mail = EmailMessage(policy=SMTP)
            mail["From"], mail["To"], mail["Subject"] = sender, draft["recipient_email"], subject
            mail["Reply-To"] = reply_to or sender
            mail["Message-ID"], mail["Date"] = f"<{mid}>", format_datetime(now)
            mail.set_content(body, cte="quoted-printable")
            payload = mail.as_bytes()
            identity = Message(mid, draft["business_id"], draft["recipient_email"], sender, policy["template_sha256"],
                               digest(payload), subject, digest(payload.split(b"\r\n\r\n", 1)[1]))
            _validated_wire_payload(identity, payload, synthetic=False, reply_to=reply_to)
            messages.append(dict(identity=asdict(identity), payload_b64=b64encode(payload).decode(), draft_ref=draft_id))
    return encode(dict(format="leadforge-first-touch-batch-v1", campaign=campaign, launch=launch,
                       date=batch_date.isoformat(), daily_cap=daily_cap, messages=messages))


def authorize(store, raw, *, reviewed_sha256, expected_revision, decision, owner_review=None, resume_owner=False):
    """Freeze the ordered identities and exact draft bytes in the SQLite launch transaction."""
    require(digest(raw) == reviewed_sha256, "Reviewed batch digest differs from supplied bytes")
    batch = decode(raw)
    require(isinstance(batch, dict) and set(batch) == {"format", "campaign", "launch", "date", "daily_cap", "messages"}
            and batch["format"] == "leadforge-first-touch-batch-v1", "Invalid first-touch batch")
    now = datetime.fromtimestamp(persistence._now(), IST)
    require(batch["date"] == now.date().isoformat(), "Reviewed batch must name today's IST date")
    control = store.status()
    cap = control["daily_cap"] if control["mode"] == "owner" else MAX_CAP
    require(type(batch["daily_cap"]) is int and isinstance(batch["messages"], list)
            and 1 <= len(batch["messages"]) <= batch["daily_cap"] <= cap
            and isinstance(decision, str) and 0 < len(decision.strip()) <= 1024, "Invalid batch cap or decision")
    reply_to = None
    if control["mode"] == "owner":
        from .owner import _settings
        reply_to = _settings(store)["sender"]
    identities = []
    for item in batch["messages"]:
        require(isinstance(item, dict) and set(item) == {"identity", "payload_b64", "draft_ref"}
                and isinstance(item["draft_ref"], str) and 0 < len(item["draft_ref"].strip()) <= 256,
                "Reviewed draft reference and exact wire bytes required")
        identity = Message(**item["identity"])
        payload = b64decode(item["payload_b64"], validate=True)
        _validated_wire_payload(identity, payload, synthetic=False, reply_to=reply_to)
        identities.append(identity)
    for field in ("id", "business", "recipient"):
        require(len({getattr(item, field) for item in identities}) == len(identities),
                f"Duplicate {field} in reviewed batch")
    close = int(now.replace(hour=17, minute=0, second=0, microsecond=0).timestamp())
    launch = Launch(batch["launch"], batch["campaign"], 1, batch["launch"], len(identities),
                    batch["daily_cap"], close, START_MINUTE, END_MINUTE, decision)
    store.authorize(launch, reviewed_batch={**batch, "sha256": reviewed_sha256},
                    expected_revision=expected_revision, owner_review=owner_review, resume_owner=resume_owner)
    return {"launch": launch.id, "reviewed_sha256": reviewed_sha256}


def _snapshot(store, connection=None):
    now = persistence._now()
    local = datetime.fromtimestamp(now, IST)
    midnight = int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    with (nullcontext(connection) if connection is not None
          else closing(connect(store.path, readonly=True))) as db:
        if connection is None:
            require_schema(db)
            db.execute("BEGIN")
        control = db.execute("SELECT * FROM control WHERE id=1").fetchone()
        reconciliation = db.execute("SELECT status, completed_at FROM reconciliations WHERE id=?",
                                    (control["current_reconciliation"],)).fetchone()
        quarantine = [row[0] for row in db.execute("SELECT id FROM quarantine WHERE resolution IS NULL ORDER BY id")]
        unresolved = db.execute("""SELECT COUNT(*) FROM attempts
                                   WHERE state IN ('reserved','armed','ambiguous','quarantined')""").fetchone()[0]
        used = db.execute("""SELECT (SELECT COUNT(*) FROM reservations WHERE created_at>=? OR consumed_at>=?)
                                    + (SELECT COUNT(*) FROM acceptances a JOIN messages m ON a.message_id=m.id
                                       WHERE m.historical=1 AND a.accepted_at>=?)""",
                          (midnight, midnight, midnight)).fetchone()[0]
        event = db.execute("""SELECT json_extract(details, '$.reviewed_batch') FROM operational_events
                              WHERE kind='LAUNCH_AUTHORIZED' AND json_type(details, '$.reviewed_batch') IS NOT NULL
                              ORDER BY revision DESC LIMIT 1""").fetchone()
        batch = decode(event[0].encode()) if event else None
        result = dict(format="leadforge-scheduler-status-v1", mode=control["mode"], revision=control["revision"],
                      paused=persistence.owner_paused(control),
                      launch_epoch=control["launch_epoch"], stopped=bool(control["stopped"]),
                      production_enabled=control["mode"] == "owner" and not control["stopped"],
                      date_ist=local.date().isoformat(), window_ist=["10:00", "17:00"],
                      days=["Mon", "Tue", "Wed", "Thu", "Fri"], daily_cap=control["daily_cap"],
                      daily_used=used, max_daily_cap=None if control["mode"] == "owner" else MAX_CAP,
                      pacing_seconds=control["pacing_seconds"],
                      reconciliation=dict(reconciliation) if reconciliation else None, quarantine=quarantine,
                      unresolved_attempts=unresolved, launch=None, batch=None, next_eligible_at=None)
        next_item = None
        if batch is not None:
            result["launch"] = batch["launch"]
            states = dict.fromkeys(("pending", "reserved", "armed", "accepted", "rejected", "ambiguous", "quarantined"), 0)
            for item in batch["messages"]:
                attempt = db.execute("SELECT state FROM attempts WHERE message_id=?",
                                     (item["identity"]["id"],)).fetchone()
                if attempt is None and next_item is None:
                    next_item = item
                states[attempt["state"] if attempt else "pending"] += 1
            result["batch"] = {"sha256": batch["sha256"], "states": states, "date_ist": batch["date"]}
        if control["mode"] not in ("sandbox", "owner") or control["stopped"]:
            result.update(state="held", reason="STOP or candidate hold is active")
        elif quarantine or unresolved:
            result.update(state="blocked", reason="Unresolved quarantine or transmission")
        elif batch is None:
            result.update(state="idle", reason="No reviewed launch")
        elif states["rejected"]:
            result.update(state="blocked", reason="Reviewed batch has a rejected attempt")
        elif next_item is None:
            result.update(state="complete", reason=None)
        else:
            message = Message(**next_item["identity"])
            try:
                store._gate(db, control, now, batch["launch"], message, require_reviewed=True,
                            mailbox_format="leadforge-imap-capture-v2")
                result.update(state="ready", reason=None)
            except Denied as error:
                reason = str(error)
                opening = int(local.replace(hour=10, minute=0, second=0, microsecond=0).timestamp())
                if reason == "Persistent pacing interval":
                    next_time = control["last_armed_at"] + max(control["pacing_seconds"], control["last_pacing_seconds"])
                    result.update(state="waiting", next_eligible_at=next_time)
                elif reason == "Outside IST sending window" and batch["date"] == result["date_ist"] and now < opening:
                    result.update(state="waiting", next_eligible_at=opening)
                else:
                    result["state"] = "blocked"
                result["reason"] = reason
        if control["mode"] == "owner":
            delivery = delivery_summary(db)
            result.update(delivery=delivery)
            if result["paused"] and delivery["last_stop"]:
                result["reason"] = delivery["last_stop"]
            if not delivery["authentication_ready"]:
                result.update(production_enabled=False, state="held")
                if not result["paused"] or not delivery["last_stop"]:
                    result["reason"] = "Sender authentication requires recipient evidence."
        return result, next_item


def status(store, *, connection=None):
    return _snapshot(store, connection)[0]


def tick(store, provider):
    """Attempt at most one reviewed item. Every actual handoff rechecks authority."""
    snapshot, item = _snapshot(store)
    if snapshot["state"] != "ready":
        return {"status": snapshot, "dispatch": None}
    try:
        outcome = dispatch(store, snapshot["launch"], Message(**item["identity"]),
                           b64decode(item["payload_b64"], validate=True), provider=provider)
    except Denied as error:
        current = status(store)
        if current["state"] == "ready":
            current.update(state="blocked", reason=str(error))
        return {"status": current, "dispatch": None}
    return {"status": status(store), "dispatch": asdict(outcome)}
