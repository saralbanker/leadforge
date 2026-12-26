"""Manual prospect exports backed by the existing operational SQLite store."""

from contextlib import closing
import csv
from datetime import datetime, timezone
from io import StringIO
from uuid import uuid4

from leadforge.enrichment.aggregator import (
    DOMAIN_NO_MX, DOMAIN_NULL_MX, DOMAIN_NXDOMAIN,
    MAILBOX_CONFIRMED_BOUNCE, MAILBOX_ROLE_UNMONITORED, MAILBOX_SYNTAX_INVALID,
    validate_mailbox_candidate,
)
from leadforge.normalizer import is_valid_recipient_email
from leadforge.operational.database import connect, require_schema, transaction

_BAD_MAILBOX = (MAILBOX_CONFIRMED_BOUNCE, MAILBOX_ROLE_UNMONITORED, MAILBOX_SYNTAX_INVALID)
_BAD_DOMAIN = (DOMAIN_NO_MX, DOMAIN_NULL_MX, DOMAIN_NXDOMAIN)

_BATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS prospect_export_batches (
    id TEXT PRIMARY KEY,
    exported_at_utc TEXT NOT NULL,
    requested_count INTEGER NOT NULL CHECK(requested_count > 0),
    actual_count INTEGER NOT NULL CHECK(actual_count = requested_count),
    filename TEXT NOT NULL,
    csv_utf8 BLOB NOT NULL
)
"""
_ITEM_SCHEMA = """
CREATE TABLE IF NOT EXISTS prospect_export_items (
    batch_id TEXT NOT NULL REFERENCES prospect_export_batches(id),
    prospect_id TEXT NOT NULL,
    email TEXT NOT NULL,
    PRIMARY KEY (batch_id, email)
)
"""


def _key(value):
    return (value or "").strip().lower()


def _cell(value):
    value = value or ""
    if value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(
        ("=", "+", "-", "@", "＝", "＋", "－", "＠")
    ):
        return "'" + value
    return value


def _csv(rows):
    stream = StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(["Email address", "Business name", "Contact first name", "Website", "City", "Industry"])
    for email, row in rows:
        writer.writerow(map(_cell, (email, row["name"], "", row["website_url"], row["city"], row["category"])))
    return stream.getvalue().encode("utf-8")


def _tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _recorded_exclusions(db, emails, businesses, domains):
    tables = _tables(db)
    if "permanent_suppressions" in tables:
        for kind, value in db.execute("SELECT kind, value FROM permanent_suppressions"):
            (emails if kind == "email" else domains).add(_key(value))

    queries = {
        "prior_contacts": "SELECT business_id, recipient FROM prior_contacts",
        "attempts": "SELECT business, recipient FROM attempts",
        "dispatch_sends": "SELECT business_id, recipient FROM dispatch_sends",
        "mailbox_events": """SELECT business_id, recipient FROM mailbox_events
            WHERE recipient <> '' OR business_id <> ''""",
    }
    for table, sql in queries.items():
        if table in tables:
            for biz, email in db.execute(sql):
                if biz:
                    businesses.add(biz)
                emails.add(_key(email))

    if "validation_checks" in tables:
        seen = set()
        for email, mailbox, mx in db.execute("""
            SELECT contact_email, mailbox_status, domain_mx_status
            FROM validation_checks ORDER BY checked_at_utc DESC, id DESC
        """):
            email = _key(email)
            if mailbox == MAILBOX_CONFIRMED_BOUNCE or (
                email not in seen and (mailbox in _BAD_MAILBOX or mx in _BAD_DOMAIN)
            ):
                emails.add(email)
            seen.add(email)


class ProspectExports:
    def __init__(self, workspace, operational, source=None):
        self.workspace = workspace
        self.operational = operational
        self.source = source

    def _eligible(self, db):
        blocked, businesses, domains = set(), set(), set()
        _recorded_exclusions(db, blocked, businesses, domains)
        if self.source and self.source.resolve() != self.operational.resolve():
            with closing(connect(self.source, readonly=True)) as source:
                source.execute("BEGIN")
                _recorded_exclusions(source, blocked, businesses, domains)

        with closing(connect(self.workspace, readonly=True)) as ws:
            ws.execute("BEGIN")
            for biz, email in ws.execute("""
                SELECT o.business_id, d.recipient_email FROM email_drafts d
                JOIN opportunities o ON o.id=d.opportunity_id WHERE d.sent_at IS NOT NULL
            """):
                businesses.add(biz)
                blocked.add(_key(email))
            rows = ws.execute("""
                SELECT * FROM prospects WHERE trim(contact_email) <> ''
                ORDER BY (review_status = 'APPROVED_FOR_DRAFT') DESC,
                         updated_at_utc DESC, name ASC, id ASC
            """).fetchall()

        for row in rows:
            if (row["exclusion_status"] in ("suppressed", "prior_contact")
                or row["review_status"] == "EXCLUDED" or row["eligibility_status"] == "excluded"
                or row["response_status"] != "none" or row["mailbox_status"] in _BAD_MAILBOX
                or row["domain_mx_status"] in _BAD_DOMAIN):
                blocked.add(_key(row["contact_email"]))

        for row in rows:
            email = _key(row["contact_email"])
            if (row["eligibility_status"] != "eligible_permission" or not row["eligibility_evidence"].strip()
                or row["review_status"] == "HELD" or row["exclusion_status"] != "clear"
                or email in blocked or row["business_id"] in businesses
                or not is_valid_recipient_email(email)[0]
                or email.rsplit("@", 1)[1] in domains or _key(row["website_domain"]) in domains
                or validate_mailbox_candidate(email).role_category == "unmonitored"):
                continue
            yield email, row

    def _available(self, db):
        available = {}
        for email, row in self._eligible(db):
            available.setdefault(email, row)
        exported = set()
        if "prospect_export_items" in _tables(db):
            exported = {r[0] for r in db.execute("SELECT DISTINCT email FROM prospect_export_items")}
        return available, exported

    def summary(self):
        with closing(connect(self.operational, readonly=True)) as db:
            require_schema(db)
            db.execute("BEGIN")
            available, exported = self._available(db)
            history = []
            if "prospect_export_batches" in _tables(db):
                history = [dict(row) for row in db.execute("""
                    SELECT id, exported_at_utc, actual_count, filename FROM prospect_export_batches
                    ORDER BY exported_at_utc DESC, id DESC
                """)]
            previous = len(available.keys() & exported)
            return dict(total=len(available), previously_exported=previous,
                        new=len(available) - previous, history=history)

    def create(self, quantity, exclude_previous):
        with closing(connect(self.operational)) as db, transaction(db):
            require_schema(db)
            if db.execute("SELECT mode FROM control WHERE id=1").fetchone()[0] == "candidate":
                raise ExportUnavailable("The candidate operational database is read-only.")
            available, exported = self._available(db)
            eligible = [(email, row) for email, row in available.items() if not exclude_previous or email not in exported]
            count = len(eligible) if quantity == "all" else quantity
            if not 1 <= count <= len(eligible):
                raise ExportUnavailable(f"{len(eligible)} eligible addresses available for this selection.")
            selected = eligible[:count]
            batch_id = uuid4().hex
            now = datetime.now(timezone.utc)
            filename = f"leadforge-prospects-{now:%Y-%m-%d}-{batch_id[:12]}.csv"
            content = _csv(selected)
            db.execute(_BATCH_SCHEMA)
            db.execute(_ITEM_SCHEMA)
            db.execute("CREATE INDEX IF NOT EXISTS idx_prospect_export_email ON prospect_export_items(email)")
            db.execute("INSERT INTO prospect_export_batches VALUES (?, ?, ?, ?, ?, ?)",
                       (batch_id, now.isoformat(), count, len(selected), filename, content))
            db.executemany("INSERT INTO prospect_export_items VALUES (?, ?, ?)",
                           ((batch_id, row["id"], email) for email, row in selected))
            return filename, content

    def redownload(self, batch_id):
        with closing(connect(self.operational, readonly=True)) as db:
            require_schema(db)
            db.execute("BEGIN")
            if "prospect_export_batches" not in _tables(db):
                return None
            batch = db.execute(
                "SELECT filename, csv_utf8 FROM prospect_export_batches WHERE id=?", (batch_id,)
            ).fetchone()
            if batch is None:
                return None
            current = {(row["id"], email) for email, row in self._eligible(db)}
            members = db.execute(
                "SELECT prospect_id, email FROM prospect_export_items WHERE batch_id=?", (batch_id,)
            )
            if any(tuple(member) not in current for member in members):
                raise ExportUnavailable("This batch contains addresses that are no longer eligible.")
            return batch["filename"], batch["csv_utf8"]


class ExportUnavailable(ValueError):
    """Current eligibility prevents the requested download."""
