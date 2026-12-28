"""Transaction API for local operational persistence."""

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Lock
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from .database import connect, initialize, publish_new, require_schema, schema_inputs, transaction
from .deliverability import classify_failure, sender_ready, sender_state
from .validation import HEX, MESSAGE_ID, PERMANENT, email, suppression_key

IST = ZoneInfo("Asia/Kolkata")
REQUIRED_FOLDERS = frozenset({"sent", "inbox", "spam", "all_mail"})
MAX_INSPECTION_AGE = 300


class Denied(ValueError):
    """An operational precondition failed."""


def require(condition, reason):
    if not condition:
        raise Denied(reason)


def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def owner_paused(control):
    return control["mode"] == "owner" and bool(control["stopped"] and control["launch_epoch"])


def _require_authentication(db):
    require(sender_ready(sender_state(db)[0]), "Review recipient authentication evidence before release.")


def _now():
    return int(time.time())


@dataclass(frozen=True)
class Campaign:
    id: str
    sender: str
    list_sha256: str
    daily_cap: int
    t1_cap: int
    start_minute: int
    end_minute: int
    weekdays: int
    pacing_seconds: int
    max_reconcile_age: int


@dataclass(frozen=True)
class Launch:
    id: str
    campaign: str
    step: int
    batch: str
    batch_cap: int
    daily_cap: int
    expires_at: int
    start_minute: int
    end_minute: int
    approval: str


@dataclass(frozen=True)
class Message:
    id: str
    business: str
    recipient: str
    sender: str
    template_sha256: str
    payload_sha256: str
    subject: str
    body_sha256: str
    in_reply_to: str | None = None


@dataclass
class _Handoff:
    attempt: str
    pid: int
    used: bool = False
    handed_off: bool = False
    in_progress: bool = False


class OperationalStore:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self._handoffs = {}
        self._handoff_lock = Lock()

    @classmethod
    def create_sandbox(cls, path, *, daily_cap, pacing_seconds):
        require(type(daily_cap) is int and type(pacing_seconds) is int, "Integer sandbox limits required")
        with publish_new(path) as staged:
            with closing(connect(staged)) as conn:
                initialize(conn, schema_inputs(), mode="sandbox", invalidated_through=0,
                           daily_cap=daily_cap, pacing_seconds=pacing_seconds)
        return cls(path)

    @contextmanager
    def _write(self, kind, details):
        with closing(connect(self.path)) as conn:
            require_schema(conn)
            with transaction(conn):
                control = conn.execute("SELECT * FROM control WHERE id=1").fetchone()
                now = _now()
                latest = conn.execute("SELECT MAX(ts) FROM operational_events").fetchone()[0]
                revision = control["revision"] + 1
                yield conn, control, now, revision
                conn.execute("UPDATE control SET revision=? WHERE id=1", (revision,))
                conn.execute(
                    "INSERT INTO operational_events VALUES (?, ?, ?, ?)",
                    (revision, kind, max(now, latest or now), canonical_json(details)),
                )

    def status(self):
        with closing(connect(self.path, readonly=True)) as conn:
            require_schema(conn)
            return dict(conn.execute("SELECT * FROM control WHERE id=1").fetchone())

    @staticmethod
    def _stop_auth_failure(db, now):
        db.execute("""UPDATE control SET stopped=1, launch_epoch=launch_epoch+1,
                      invalidated_through=MAX(invalidated_through,?) WHERE mode='owner'""", (now,))

    def set_stop(self, stopped: bool, *, decision: str):
        require(isinstance(stopped, bool) and decision.strip(), "Explicit STOP decision required")
        with self._write("STOP" if stopped else "RESUME", {"decision": decision}) as (db, ctl, now, _):
            require(stopped or ctl["mode"] in ("sandbox", "owner"), "Candidate is held inactive")
            if not stopped and ctl["mode"] == "owner":
                _require_authentication(db)
                require(not db.execute(
                    "SELECT 1 FROM attempts WHERE state IN ('reserved','armed','ambiguous','quarantined') LIMIT 1"
                ).fetchone(), "Resolve outstanding delivery attempts before resuming")
            db.execute(
                """UPDATE control SET stopped=?, launch_epoch=launch_epoch+?,
                       invalidated_through=MAX(invalidated_through, ?) WHERE id=1""",
                (stopped, stopped, now if stopped else ctl["invalidated_through"]),
            )

    def register_campaign(self, campaign: Campaign, *, steps, members):
        """Register frozen scope. Steps are (step, template digest, offset seconds)."""
        step_rows = tuple(steps)
        member_rows = tuple(members)
        require(email(campaign.sender) == campaign.sender and HEX.fullmatch(campaign.list_sha256)
                and campaign.id.strip(), "Invalid campaign identity")
        require(step_rows and [s[0] for s in step_rows] == list(range(1, len(step_rows) + 1))
                and all(HEX.fullmatch(s[1]) for s in step_rows), "Invalid campaign steps")
        require(member_rows and all(b.strip() and email(r) == r for b, r in member_rows),
                "Invalid campaign members")
        with self._write("CAMPAIGN_REGISTERED", {"campaign": campaign.id}) as (db, ctl, _, _):
            require(ctl["mode"] in ("sandbox", "owner"), "Candidate is held inactive")
            db.execute("INSERT INTO campaigns VALUES (?,?,?,?,?,?,?,?,?,?)", tuple(asdict(campaign).values()))
            db.executemany("INSERT INTO campaign_steps VALUES (?,?,?,?)",
                           ((campaign.id, *row) for row in step_rows))
            db.executemany("INSERT INTO campaign_members VALUES (?,?,?)",
                           ((campaign.id, *row) for row in member_rows))

    def approve_reconciliation(self, *, expected_revision, approved_sha256, inspected_at, decision):
        """Record the scratch operator's approval as a separate auditable write."""
        require(type(expected_revision) is int and isinstance(approved_sha256, str)
                and HEX.fullmatch(approved_sha256) and type(inspected_at) is int
                and isinstance(decision, str) and 0 < len(decision.strip()) <= 1024,
                "Explicit reconciliation approval required")
        details = dict(base_revision=expected_revision, approved_sha256=approved_sha256,
                       inspected_at=inspected_at, decision=decision, operator_uid=os.getuid())
        with self._write("RECONCILIATION_APPROVED", details) as (_, ctl, now, revision):
            require(ctl["mode"] == "sandbox" and ctl["revision"] == expected_revision,
                    "Stale reconciliation review or candidate is held inactive")
            require(0 <= now - inspected_at <= MAX_INSPECTION_AGE, "Inspection has expired")
        return revision

    @staticmethod
    def _reconciliation_approval(db, base_revision, approved_sha256, approval):
        require(type(base_revision) is int and type(approval) is int and approval == base_revision + 1,
                "No matching reconciliation approval")
        row = db.execute("SELECT details FROM operational_events WHERE revision=? AND kind='RECONCILIATION_APPROVED'",
                         (approval,)).fetchone()
        require(row, "No matching reconciliation approval")
        grant = json.loads(row["details"])
        require(grant["base_revision"] == base_revision and grant["approved_sha256"] == approved_sha256,
                "No matching reconciliation approval")
        return grant

    def begin_reconciliation(self, *, expected_revision=None, approved_sha256=None, approval=None):
        require(all(value is None for value in (expected_revision, approved_sha256, approval))
                or all(value is not None for value in (expected_revision, approved_sha256, approval)),
                "Reviewed apply requires base revision, digest and approval")
        if approved_sha256 is not None:
            require(type(expected_revision) is int and HEX.fullmatch(approved_sha256),
                    "Invalid reviewed apply identity")
        scan = uuid4().hex if approved_sha256 is None else f"phase2-{approved_sha256}"
        details = {"scan": scan}
        if approved_sha256 is not None:
            details.update(base_revision=expected_revision, approved_sha256=approved_sha256, approval=approval)
        with self._write("RECONCILIATION_STARTED", details) as (db, ctl, now, rev):
            require(ctl["mode"] == "sandbox", "Candidate is held inactive")
            if approved_sha256 is not None:
                grant = self._reconciliation_approval(db, expected_revision, approved_sha256, approval)
                require(ctl["revision"] == approval, "Stale reconciliation approval")
                require(0 <= now - grant["inspected_at"] <= MAX_INSPECTION_AGE, "Inspection has expired")
            db.execute("UPDATE reconciliations SET status='superseded' WHERE status='scanning'")
            db.execute(
                "INSERT INTO reconciliations(id, start_revision, started_at, status) VALUES (?,?,?,'scanning')",
                (scan, rev, now),
            )
            db.execute("UPDATE control SET current_reconciliation=? WHERE id=1", (scan,))
        return scan, rev

    def finish_reconciliation(self, scan, revision, *, snapshot, snapshot_sha256, coverage, review,
                              quarantines=(), dispositions=None, resolutions=(), adoptions=(),
                              suppressions=(), sequence_blocks=(), observations=(), mailbox_events=()):
        """Publish a reviewed snapshot and its effects using the scan's exact base revision."""
        require(type(snapshot) is bytes and snapshot and sha256(snapshot).hexdigest() == snapshot_sha256
                and review.strip(), "Reviewed snapshot digest mismatch or missing approval")
        require(isinstance(coverage, dict) and coverage.keys() >= REQUIRED_FOLDERS
                and all(type(v) is bool for v in coverage.values()), "Explicit folder coverage required")
        dispositions = {} if dispositions is None else dispositions
        observations = tuple(observations)
        evidence = {"coverage": coverage, "review": review, "observations": [key for key, _ in observations]}
        effects = {
            "quarantines": list(quarantines), "dispositions": dispositions,
            "resolutions": list(resolutions), "suppressions": list(suppressions),
            "sequence_blocks": list(sequence_blocks), "adoptions": list(adoptions),
        }
        if mailbox_events:
            effects["mailbox_events"] = list(mailbox_events)
        if scan.startswith("phase2-"):
            reviewed = json.loads(snapshot)
            require(reviewed["format"] == "leadforge-review-v1" and reviewed["coverage"] == coverage
                    and reviewed["inspection"]["base_revision"] == revision - 2
                    and canonical_json({key: value for key, value in reviewed["effects"].items()
                                        if key != "mailbox_events" or value}) == canonical_json({**effects, "observations": observations}),
                    "Apply effects differ from the approved proposal")
            mailbox = reviewed["inspection"]["mailbox"]
            evidence["account"] = mailbox["account"]
            evidence["mailbox_login"] = mailbox.get("login", mailbox["account"])
            if mailbox["format"] == "leadforge-imap-capture-v2":
                evidence["mailbox_format"] = mailbox["format"]
                evidence["mailbox_hostname"] = mailbox["tls_hostname"]
                evidence["mailbox_folders"] = {
                    role: {key: folder[key] for key in ("id", "uidvalidity", "uidnext")}
                    for role, folder in mailbox["folders"].items() if coverage[role]
                }
        with self._write("RECONCILIATION_APPLIED", {"scan": scan, **effects}) as (db, ctl, now, rev):
            row = db.execute("SELECT * FROM reconciliations WHERE id=?", (scan,)).fetchone()
            require(row and row["status"] == "scanning" and row["start_revision"] == revision
                    and ctl["current_reconciliation"] == scan and ctl["revision"] == revision,
                    "Stale reconciliation snapshot")
            require(now >= row["started_at"], "Clock precedes reconciliation start")
            if scan.startswith("phase2-"):
                require(scan == f"phase2-{snapshot_sha256}", "Approved review digest differs from scan")
                grant = self._reconciliation_approval(db, revision - 2, snapshot_sha256, revision - 1)
                require(review == grant["decision"] and 0 <= now - grant["inspected_at"] <= MAX_INSPECTION_AGE,
                        "Reconciliation approval does not match or inspection has expired")
            for key, data in observations:
                require(key.strip(), "Observation identity required")
                encoded = canonical_json(data)
                db.execute("INSERT OR IGNORE INTO reconciliation_observations VALUES (?,?,?)", (key, scan, encoded))
                existing = db.execute("SELECT evidence FROM reconciliation_observations WHERE id=?", (key,)).fetchone()
                require(existing["evidence"] == encoded, "Conflicting reconciliation observation")
            for key, detail, source in effects["quarantines"]:
                require(all(s.strip() for s in (key, detail, source)), "Quarantine evidence required")
                db.execute(
                    """INSERT INTO quarantine(id,detail,source) VALUES (?,?,?)
                       ON CONFLICT(id) DO UPDATE SET detail=excluded.detail, source=excluded.source,
                       resolution=NULL, resolved_revision=NULL""", (key, detail, source),
                )
            complete = all(coverage.values())
            if not complete:
                require(not any(effects[k] for k in ("dispositions", "resolutions", "suppressions",
                                                     "sequence_blocks", "adoptions")) and not mailbox_events,
                        "Incomplete scan cannot apply evidence dispositions")
            for key, proof in dispositions.items():
                require(proof.strip(), "Quarantine disposition evidence required")
                changed = db.execute(
                    """UPDATE quarantine SET resolution=?, resolved_revision=?
                       WHERE id=? AND resolution IS NULL""", (proof, rev, key),
                )
                require(changed.rowcount == 1, "Quarantine is absent or already resolved")
            for attempt, state, proof, *sent_times in effects["resolutions"]:
                require(state in {"accepted", "rejected", "quarantined"}
                        and len(sent_times) <= 1 and (not sent_times or state == "accepted"),
                        "Invalid reconciliation disposition")
                self._outcome(db, attempt, state, proof, now, allowed={"reserved", "armed", "ambiguous", "quarantined"},
                              accepted_at=sent_times[0] if sent_times else None)
                if state in {"accepted", "rejected"}:
                    db.execute(
                        """UPDATE quarantine SET resolution=?, resolved_revision=?
                           WHERE id=? AND resolution IS NULL""", (proof, rev, f"attempt:{attempt}"),
                    )
            for mid, recipient, sender, accepted_at, proof in effects["adoptions"]:
                self._adopt(db, now, mid, recipient, sender, accepted_at, proof)
            for kind, value, classification, proof in effects["suppressions"]:
                self._suppress(db, kind, value, classification, proof, now)
            for campaign, business, recipient, proof in effects["sequence_blocks"]:
                require(proof.strip(), "Sequence block evidence required")
                db.execute("INSERT OR IGNORE INTO sequence_blocks VALUES (?,?,?,?)",
                           (campaign, business, recipient, proof))
            for event in mailbox_events:
                db.execute(
                    """INSERT INTO mailbox_events (
                       event_id,ts_utc,event_type,business_id,recipient,matched_message_id,matched_by,
                       dsn_action,dsn_status,subject,note)
                       VALUES (:event_id,strftime('%Y-%m-%dT%H:%M:%SZ',:timestamp,'unixepoch'),
                       :event_type,:business_id,:recipient,:matched_message_id,'message_id',
                       :dsn_action,:dsn_status,:subject,:note) ON CONFLICT(event_id) DO NOTHING""", event,
                )
            blocked = db.execute("SELECT 1 FROM quarantine WHERE resolution IS NULL LIMIT 1").fetchone()
            unresolved = db.execute(
                "SELECT 1 FROM attempts WHERE state IN ('reserved','armed','ambiguous','quarantined') LIMIT 1"
            ).fetchone()
            status = "clean" if complete and not blocked and not unresolved else "blocked"
            db.execute(
                """UPDATE reconciliations SET status=?, completed_at=?, snapshot_sha256=?, snapshot_bytes=?, evidence=?
                   WHERE id=?""", (status, now, snapshot_sha256, snapshot, canonical_json(evidence), scan),
            )
        return status

    @staticmethod
    def _adopt(db, now, mid, recipient, sender, accepted_at, proof):
        require(MESSAGE_ID.fullmatch(mid) and email(recipient) == recipient and email(sender) == sender
                and type(accepted_at) is int and 0 < accepted_at <= now and proof.strip(), "Invalid Sent adoption")
        # Existing attempt identities must use the exact-attempt reconciliation path.
        require(not db.execute("SELECT 1 FROM attempts WHERE message_id=?", (mid,)).fetchone(),
                "Sent adoption belongs to an existing attempt")
        known = db.execute(
            """SELECT m.recipient,m.sender,a.accepted_at FROM messages m
               LEFT JOIN acceptances a ON m.id=a.message_id WHERE m.id=?""", (mid,),
        ).fetchone()
        if known:
            require(tuple(known) == (recipient, sender, accepted_at), "Sent adoption identity conflict")
            return
        db.execute("INSERT INTO messages(id,recipient,sender,historical) VALUES (?,?,?,1)", (mid, recipient, sender))
        db.execute("INSERT INTO acceptances VALUES (?,?,?)", (mid, accepted_at, proof))

    @staticmethod
    def _reconciliation(db, ctl, now, age, *, sender, require_reviewed=False, mailbox_format=None, mailbox_login=None):
        row = db.execute("SELECT * FROM reconciliations WHERE id=?", (ctl["current_reconciliation"],)).fetchone()
        require(row and row["status"] == "clean" and 0 <= now - row["completed_at"] <= age,
                "Reconciliation missing, blocked or stale")
        reviewed = row["id"].startswith("phase2-")
        require(reviewed or not (require_reviewed or mailbox_format), "Dispatch requires an approved Phase 2 reconciliation")
        if reviewed:
            evidence = json.loads(row["evidence"])
            require(evidence["account"] == sender,
                    "Reconciliation mailbox differs from the authorized sender")
            require(mailbox_login is None or evidence.get("mailbox_login", sender) == mailbox_login,
                    "Reconciliation login differs from the SMTP login")
            require(mailbox_format is None
                    or evidence.get("mailbox_format", "leadforge-imap-capture-v1") == mailbox_format,
                    "Reconciliation transport differs from the dispatch profile")
        return row

    def authorize(self, launch: Launch, *, reviewed_batch=None, expected_revision=None, owner_review=None, resume_owner=False):
        require(all(s.strip() for s in (launch.id, launch.batch, launch.approval)), "Launch scope required")
        details = {"launch": asdict(launch)}
        if reviewed_batch is not None:
            details["reviewed_batch"] = reviewed_batch
        with self._write("LAUNCH_AUTHORIZED", details) as (db, ctl, now, rev):
            require(expected_revision is None or expected_revision == ctl["revision"], "Stale launch review")
            if resume_owner:
                require(ctl["mode"] == "owner" and type(expected_revision) is int, "Owner review required")
                if ctl["stopped"]:
                    db.execute("UPDATE control SET stopped=0 WHERE id=1")
                    details["owner_resumed"] = True
            else:
                require(ctl["mode"] in ("sandbox", "owner") and not ctl["stopped"], "STOP or candidate hold is active")
            require(now > ctl["invalidated_through"], "Launch must postdate invalidation")
            policy = db.execute("SELECT * FROM campaigns WHERE id=?", (launch.campaign,)).fetchone()
            require(policy, "Unknown frozen campaign")
            if ctl["mode"] == "owner":
                _require_authentication(db)
                require(reviewed_batch is not None and isinstance(owner_review, dict)
                        and isinstance(owner_review.get("history"), str)
                        and 0 < len(owner_review["history"].strip()) <= 1024
                        and isinstance(owner_review.get("provider_basis"), str), "Owner history review required")
                review = canonical_json(owner_review)
                details.update(owner_review=owner_review, operator_uid=os.geteuid())
            else:
                require(owner_review is None, "Owner review requires an owner database")
                rec = self._reconciliation(db, ctl, now, policy["max_reconcile_age"], sender=policy["sender"],
                                           require_reviewed=reviewed_batch is not None,
                                           mailbox_format="leadforge-imap-capture-v2" if reviewed_batch is not None else None)
                review = rec["id"]
            if reviewed_batch is not None:
                self._check_reviewed_batch(db, ctl, now, launch, policy, reviewed_batch, expected_revision)
            db.execute(
                "INSERT INTO launch_authorizations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (launch.id, launch.campaign, launch.step, launch.batch, launch.batch_cap,
                 launch.daily_cap, now, launch.expires_at, launch.start_minute, launch.end_minute,
                 ctl["launch_epoch"], review, launch.approval, rev),
            )

    @staticmethod
    def _check_reviewed_batch(db, ctl, now, launch, policy, batch, expected_revision):
        local = datetime.fromtimestamp(now, IST)
        close = local.replace(hour=17, minute=0, second=0, microsecond=0).timestamp()
        limit = min(ctl["daily_cap"], policy["t1_cap"])
        if ctl["mode"] != "owner":
            from .scheduler import MAX_CAP
            limit = min(limit, MAX_CAP)
        require(type(expected_revision) is int and launch.step == 1 and local.weekday() < 5
                and now < launch.expires_at <= close
                and policy["start_minute"] == launch.start_minute == 600
                and policy["end_minute"] == launch.end_minute == 1020 and policy["weekdays"] == 31
                and 0 < launch.batch_cap == len(batch["messages"]) <= launch.daily_cap
                <= limit
                and min(ctl["pacing_seconds"], policy["pacing_seconds"]) >= 120,
                "Reviewed launch exceeds the first-touch schedule or limits")
        scope = db.execute("SELECT template_sha256 FROM campaign_steps WHERE campaign=? AND step=1",
                           (launch.campaign,)).fetchone()
        for item in batch["messages"]:
            message = Message(**item["identity"])
            require(message.sender == policy["sender"] and message.template_sha256 == scope[0]
                    and db.execute("SELECT 1 FROM campaign_members WHERE campaign=? AND business=? AND recipient=?",
                                   (launch.campaign, message.business, message.recipient)).fetchone(),
                    "Reviewed message outside frozen scope")
            require(not db.execute("SELECT 1 FROM messages WHERE id=?", (message.id,)).fetchone(),
                    "A reviewed Message-ID was already used")
            OperationalStore._check_exclusions(db, message, launch.campaign, 1, None, now, 0)
        require(not db.execute("SELECT 1 FROM attempts WHERE state='reserved' LIMIT 1").fetchone(),
                "Unresolved reservation")

    @staticmethod
    def _suppress(db, kind, value, classification, proof, now, *, reason=None):
        require(suppression_key(kind, value) == value and classification in PERMANENT
                and proof.strip(), "Invalid permanent suppression")
        db.execute(
            """INSERT INTO permanent_suppressions(kind,value,classification,raw_reason,source,added_utc)
               VALUES (?,?,?,?,?,?) ON CONFLICT(kind,value,classification) DO NOTHING""",
            (kind, value, classification, reason or classification, proof,
             datetime.fromtimestamp(now, timezone.utc).isoformat()),
        )

    def suppress(self, kind, value, classification, *, evidence):
        with self._write("PERMANENT_SUPPRESSION", {
            "kind": kind, "value": value, "classification": classification, "evidence": evidence,
        }) as (db, ctl, now, _rev):
            require(ctl["mode"] in ("sandbox", "owner"), "Candidate is held inactive")
            self._suppress(db, kind, value, classification, evidence, now)

    def record_owner_dsn(self, *, event_id, message_id, recipient, received_at, action, status,
                         subject, diagnostic, remote_mta, evidence_ref):
        failure = classify_failure(status, diagnostic)
        details = dict(diagnostic=diagnostic, remote_mta=remote_mta, source=evidence_ref, failure_class=failure)
        proof = canonical_json(details)
        event = dict(details, event_id=event_id, message_id=message_id)
        with self._write("OWNER_DSN", event) as (db, ctl, now, _):
            require(ctl["mode"] == "owner", "Owner store required for campaign DSN")
            row = db.execute(
                "SELECT business FROM messages JOIN acceptances ON messages.id=acceptances.message_id "
                "WHERE messages.id=? AND recipient=? AND historical=0", (message_id, recipient),
            ).fetchone()
            require(row, "DSN does not match an accepted campaign message")
            inserted = db.execute(
                """INSERT INTO mailbox_events(event_id,ts_utc,event_type,business_id,recipient,
                       matched_message_id,matched_by,dsn_action,dsn_status,subject,note)
                   VALUES (?,?,?,?,?,?,'message_id',?,?,?,?) ON CONFLICT(event_id) DO NOTHING""",
                (event_id, received_at, f"DSN_{action.upper()}", row["business"], recipient, message_id,
                 action, status, subject, proof),
            )
            if not inserted.rowcount:
                event["duplicate"] = True
                return
            if failure == "authentication_rejection":
                self._stop_auth_failure(db, now)
            if action == "failed" and status.startswith("5.") and failure not in (
                    "authentication_rejection", "rate_limit"):
                self._suppress(db, "email", recipient, "HARD_BOUNCE_5XX", f"mailbox_events:{event_id}",
                               now, reason=diagnostic or status)

    def exclude_prior_contact(self, recipient, *, evidence, business=None):
        require(email(recipient) == recipient and evidence.strip(), "Prior contact evidence required")
        with self._write(
            "PRIOR_CONTACT", {"recipient": recipient, "business": business, "evidence": evidence},
        ) as (db, ctl, _, rev):
            require(ctl["mode"] in ("sandbox", "owner"), "Candidate is held inactive")
            db.execute(
                "INSERT INTO prior_contacts(business_id,recipient,domain,source) VALUES (?,?,?,?)",
                (business, recipient, recipient.rsplit("@", 1)[1], f"operational_events:{rev}"),
            )

    def _gate(self, db, ctl, now, launch_id, message, *, own=None, armed=False, require_reviewed=False,
              mailbox_format=None, mailbox_login=None):
        require(ctl["mode"] in ("sandbox", "owner") and not ctl["stopped"], "STOP or candidate hold is active")
        most_recent = db.execute("SELECT MAX(ts) FROM operational_events").fetchone()[0]
        require(most_recent is None or now >= most_recent, "Clock moved backwards")
        launch = db.execute("SELECT * FROM launch_authorizations WHERE id=?", (launch_id,)).fetchone()
        require(launch and launch["launch_epoch"] == ctl["launch_epoch"]
                and ctl["invalidated_through"] < launch["issued_at"] <= now < launch["expires_at"],
                "Launch absent, invalidated or expired")
        campaign, step = launch["campaign"], launch["step"]
        latest_launch = db.execute(
            "SELECT id FROM launch_authorizations WHERE campaign=? AND step=? ORDER BY revision DESC LIMIT 1",
            (campaign, step),
        ).fetchone()
        require(latest_launch["id"] == launch_id, "Launch superseded")
        event = db.execute("SELECT json_extract(details, '$.reviewed_batch.messages') FROM operational_events "
                           "WHERE revision=?", (launch["revision"],)).fetchone()
        if event[0] is not None:
            batch = json.loads(event[0])
            latest_batch = db.execute("""SELECT MAX(revision) FROM operational_events WHERE kind='LAUNCH_AUTHORIZED'
                                         AND json_type(details, '$.reviewed_batch') IS NOT NULL""").fetchone()[0]
            require(latest_batch == launch["revision"], "Reviewed launch superseded")
            for item in batch:
                if item["identity"] == asdict(message):
                    break
                prior = db.execute("""SELECT a.state FROM attempts a JOIN reservations r ON r.attempt_id=a.id
                                      WHERE a.message_id=? AND r.launch_id=?""",
                                   (item["identity"]["id"], launch_id)).fetchone()
                require(prior and prior[0] == "accepted", "Earlier reviewed batch item is not accepted")
            else:
                raise Denied("Message differs from the reviewed launch batch")
            require(not db.execute("SELECT 1 FROM attempts WHERE id IS NOT ? AND state='reserved' LIMIT 1",
                                   (own,)).fetchone(), "Unresolved reservation")
            require(mailbox_format in (None, "leadforge-imap-capture-v2"), "Reviewed batches require TCP SMTP")
            require_reviewed = True
            mailbox_format = "leadforge-imap-capture-v2"
        policy = db.execute("SELECT * FROM campaigns WHERE id=?", (campaign,)).fetchone()
        if ctl["mode"] == "owner":
            _require_authentication(db)
            require(event[0] is not None and launch["step"] == 1 and launch["owner_review"],
                    "Owner dispatch requires a reviewed first-touch batch")
        else:
            rec = self._reconciliation(db, ctl, now, policy["max_reconcile_age"], sender=policy["sender"],
                                       require_reviewed=require_reviewed, mailbox_format=mailbox_format,
                                       mailbox_login=mailbox_login)
            require(rec["id"] == launch["reconciliation"], "Reconciliation changed since launch approval")
        local = datetime.fromtimestamp(now, IST)
        minute = local.hour * 60 + local.minute
        require(policy["weekdays"] & (1 << local.weekday())
                and policy["start_minute"] <= minute < policy["end_minute"]
                and launch["start_minute"] <= minute < launch["end_minute"], "Outside IST sending window")
        scope = db.execute("SELECT * FROM campaign_steps WHERE campaign=? AND step=?", (campaign, step)).fetchone()
        require(message.sender == policy["sender"] and message.template_sha256 == scope["template_sha256"]
                and db.execute("SELECT 1 FROM campaign_members WHERE campaign=? AND business=? AND recipient=?",
                               (campaign, message.business, message.recipient)).fetchone(), "Message outside frozen scope")
        self._check_exclusions(db, message, campaign, step, own, now, scope["offset_seconds"])
        self._check_limits(db, ctl, now, local, launch, policy, own, armed)
        return launch

    @staticmethod
    def _check_exclusions(db, message, campaign, step, own, now, offset):
        recipient, business = message.recipient, message.business
        require(not db.execute(
            """SELECT 1 FROM permanent_suppressions
               WHERE (kind='email' AND value=?) OR (kind='domain' AND value=?)""",
            (recipient, recipient.rsplit("@", 1)[1]),
        ).fetchone(), "Permanent suppression")
        require(not db.execute(
            """SELECT 1 FROM attempts WHERE id IS NOT ? AND (
                 state IN ('armed','ambiguous','quarantined') OR
                 state='reserved' AND (business=? OR recipient=?) OR
                 state='accepted' AND cohort=? AND step=? AND (business=? OR recipient=?))""",
            (own, business, recipient, campaign, step, business, recipient),
        ).fetchone(), "Conflicting attempt or unresolved transmission")
        require(not db.execute("SELECT 1 FROM quarantine WHERE resolution IS NULL").fetchone(),
                "Unresolved quarantine")
        require(not db.execute(
            "SELECT 1 FROM sequence_blocks WHERE campaign=? AND (business=? OR recipient=?)",
            (campaign, business, recipient),
        ).fetchone(), "Sequence blocked")
        if step == 1:
            require(message.in_reply_to is None, "First touch cannot be threaded")
            require(not db.execute(
                """SELECT 1 FROM prior_contacts WHERE business_id=? OR recipient=?
                   UNION ALL
                   SELECT 1 FROM messages JOIN acceptances ON messages.id=acceptances.message_id
                   WHERE business=? OR recipient=?""",
                (business, recipient, business, recipient),
            ).fetchone(), "Prior contact blocks first touch")
        else:
            previous = db.execute(
                """SELECT a.message_id, a.accepted_at FROM acceptances a JOIN messages m ON m.id=a.message_id
                   WHERE m.campaign=? AND m.business=? AND m.recipient=? AND m.step=?""",
                (campaign, business, recipient, step - 1),
            ).fetchone()
            require(previous and previous["message_id"] == message.in_reply_to
                    and now - previous["accepted_at"] >= offset, "Follow-up is not due or thread does not match")

    @staticmethod
    def _check_limits(db, ctl, now, local, launch, policy, own, armed):
        day = int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        usage = db.execute(
            """SELECT
                   COUNT(*) FILTER (WHERE r.launch_id=l.id) AS batch,
                   COUNT(*) FILTER (WHERE r.created_at>=:day OR r.consumed_at>=:day) AS daily,
                   COUNT(*) FILTER (WHERE (r.created_at>=:day OR r.consumed_at>=:day)
                                      AND a.cohort=l.campaign) AS cohort_daily,
                   COUNT(*) FILTER (WHERE (r.created_at>=:day OR r.consumed_at>=:day)
                                      AND a.cohort=l.campaign AND a.step=1) AS cohort_t1,
                   COUNT(*) FILTER (WHERE (r.created_at>=:day OR r.consumed_at>=:day)
                                      AND r.launch_id=l.id) AS launch_daily
               FROM reservations r JOIN attempts a ON a.id=r.attempt_id
               CROSS JOIN launch_authorizations l
               WHERE l.id=:launch AND r.attempt_id IS NOT :own""",
            {"day": day, "own": own, "launch": launch["id"]},
        ).fetchone()
        historical = db.execute(
            """SELECT COUNT(*) FROM acceptances a JOIN messages m ON m.id=a.message_id
               WHERE m.historical=1 AND a.accepted_at>=?""", (day,),
        ).fetchone()[0]
        require(usage["batch"] < launch["batch_cap"] and usage["launch_daily"] < launch["daily_cap"]
                and usage["daily"] + historical < ctl["daily_cap"]
                and usage["cohort_daily"] < policy["daily_cap"]
                and (launch["step"] != 1 or usage["cohort_t1"] < policy["t1_cap"]), "Sending cap reached")
        last = ctl["last_armed_at"]
        require(armed or last is None or now - last >= max(ctl["pacing_seconds"], ctl["last_pacing_seconds"], policy["pacing_seconds"]),
                "Persistent pacing interval")

    def reserve(self, launch_id, message: Message, *, require_reviewed=False, mailbox_format=None,
                mailbox_login=None):
        require(MESSAGE_ID.fullmatch(message.id) and HEX.fullmatch(message.payload_sha256)
                and HEX.fullmatch(message.body_sha256) and message.subject.strip()
                and "\r" not in message.subject and "\n" not in message.subject,
                "Message identity, subject and payload digests required")
        attempt = uuid4().hex
        with self._write("ATTEMPT_RESERVED", {"attempt": attempt, "launch": launch_id}) as (db, ctl, now, _):
            launch = self._gate(db, ctl, now, launch_id, message, require_reviewed=require_reviewed,
                                mailbox_format=mailbox_format, mailbox_login=mailbox_login)
            require(not db.execute("SELECT 1 FROM messages WHERE id=?", (message.id,)).fetchone(),
                    "Message-ID already used")
            campaign, step = launch["campaign"], launch["step"]
            db.execute(
                "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,0)",
                (message.id, campaign, message.business, message.recipient, step, message.sender,
                 message.template_sha256, message.payload_sha256, message.in_reply_to, message.subject, message.body_sha256),
            )
            db.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?,?,'reserved',?,?,0)",
                (attempt, message.id, campaign, message.business, message.recipient, step, now, now),
            )
            db.execute("INSERT INTO reservations VALUES (?,?,?,NULL)", (attempt, launch_id, now))
        return attempt

    @staticmethod
    def _reserved_message(db, attempt):
        row = db.execute(
            """SELECT a.state, r.launch_id, r.consumed_at, m.id, m.business, m.recipient,
                      m.sender, m.template_sha256, m.payload_sha256, m.subject, m.body_sha256, m.in_reply_to
               FROM reservations r JOIN attempts a ON a.id=r.attempt_id
               JOIN messages m ON m.id=a.message_id WHERE a.id=?""", (attempt,),
        ).fetchone()
        require(row, "Unknown reservation")
        return row, Message(*(row[key] for key in Message.__dataclass_fields__))

    def arm(self, attempt):
        """Commit one-use consumption before the irreversible payload handoff."""
        with self._write("RESERVATION_CONSUMED", {"attempt": attempt}) as (db, ctl, now, _):
            row, message = self._reserved_message(db, attempt)
            require(row["state"] == "reserved" and row["consumed_at"] is None, "Reservation already used")
            self._gate(db, ctl, now, row["launch_id"], message, own=attempt)
            db.execute("UPDATE reservations SET consumed_at=? WHERE attempt_id=?", (now, attempt))
            db.execute("UPDATE attempts SET state='armed', updated_at=? WHERE id=?", (now, attempt))
            db.execute(
                """UPDATE control SET last_armed_at=?, last_pacing_seconds=(
                       SELECT pacing_seconds FROM campaigns WHERE id=(SELECT cohort FROM attempts WHERE id=?))
                   WHERE id=1""", (now, attempt),
            )
        handoff = _Handoff(attempt, os.getpid())
        with self._handoff_lock:
            self._handoffs[attempt] = handoff
        return handoff

    @contextmanager
    def payload_fence(self, handoff, *, payload: bytes, envelope_sender: str, recipients: tuple[str, ...]):
        """Serialize one bounded payload handoff with STOP and other authority writes."""
        with self._handoff_lock:
            require(handoff.pid == os.getpid() and self._handoffs.get(handoff.attempt) is handoff
                    and not handoff.used, "Handoff already used or owned by another process")
            handoff.used = handoff.in_progress = True
        try:
            with self._write("PAYLOAD_HANDOFF", {"attempt": handoff.attempt}) as (db, ctl, now, _):
                row, message = self._reserved_message(db, handoff.attempt)
                require(row["state"] == "armed" and row["consumed_at"] is not None, "Attempt is not armed")
                require(type(payload) is bytes and sha256(payload).hexdigest() == message.payload_sha256
                        and envelope_sender == message.sender and recipients == (message.recipient,),
                        "Payload or envelope differs from reservation")
                self._gate(db, ctl, now, row["launch_id"], message, own=handoff.attempt, armed=True)
                require(0 <= now - row["consumed_at"] <= 60
                        and datetime.fromtimestamp(now, IST).date()
                        == datetime.fromtimestamp(row["consumed_at"], IST).date(),
                        "Handoff expired or crossed the IST day")
                db.execute("UPDATE control SET last_armed_at=? WHERE id=1", (now,))
                handoff.handed_off = True
                yield
        finally:
            with self._handoff_lock:
                handoff.in_progress = False

    @staticmethod
    def _outcome(db, attempt, state, proof, now, *, allowed, accepted_at=None):
        require(proof.strip(), "Outcome evidence required")
        row = db.execute("SELECT * FROM attempts WHERE id=?", (attempt,)).fetchone()
        require(row and row["state"] in allowed, "Attempt is absent or terminal")
        if state == "accepted":
            require(row["message_id"] is not None and row["state"] != "reserved",
                    "Acceptance requires exact message identity and transmission evidence")
            accepted_at = now if accepted_at is None else accepted_at
            require(type(accepted_at) is int and row["started_at"] <= accepted_at <= now,
                    "Acceptance time is outside the attempt interval")
            db.execute("INSERT INTO acceptances VALUES (?,?,?)", (row["message_id"], accepted_at, proof))
        db.execute("UPDATE attempts SET state=?, updated_at=? WHERE id=?", (state, now, attempt))

    def cancel(self, attempt, *, evidence, permanent_rejection=None):
        with self._write("ATTEMPT_CANCELLED", {"attempt": attempt, "evidence": evidence}) as (db, _, now, revision):
            self._outcome(db, attempt, "rejected", evidence, now, allowed={"reserved"})
            self._suppress_rejection(db, attempt, permanent_rejection, now, revision)

    @staticmethod
    def _suppress_rejection(db, attempt, diagnostic, now, revision):
        if diagnostic:
            owner_mode = db.execute("SELECT mode FROM control").fetchone()[0] == "owner"
            failure = classify_failure("", diagnostic) if owner_mode else None
            if failure == "authentication_rejection":
                OperationalStore._stop_auth_failure(db, now)
                return
            if failure == "rate_limit":
                return
            recipient = db.execute("SELECT recipient FROM attempts WHERE id=?", (attempt,)).fetchone()[0]
            OperationalStore._suppress(db, "email", recipient, "HARD_BOUNCE_5XX",
                                       f"operational_events:{revision}", now, reason=diagnostic)

    def record_result(self, handoff, state, *, evidence, permanent_rejection=None):
        with self._handoff_lock:
            require(handoff.pid == os.getpid() and self._handoffs.get(handoff.attempt) is handoff
                    and not handoff.in_progress and state in {"accepted", "rejected", "ambiguous"}
                    and (handoff.handed_off or state == "rejected"), "Result has no matching handoff")
            # A definitive pre-payload failure can retire an armed handle before fence entry.
            handoff.used = True
            details = {"attempt": handoff.attempt, "state": state, "evidence": evidence}
            with self._write("TRANSMISSION_RESULT", details) as (db, _, now, revision):
                require(permanent_rejection is None or state == "rejected", "Suppression requires rejection")
                self._outcome(db, handoff.attempt, state, evidence, now, allowed={"armed"})
                self._suppress_rejection(db, handoff.attempt, permanent_rejection, now, revision)
            del self._handoffs[handoff.attempt]
