"""Continuous current-campaign inbox monitor & authorized diagnostic transport helper.

Design rules:
- Strictly scoped to current-campaign traffic (since `inbox.poll_since_date`, never historical reconstruction).
- Uses read-only IMAP (`EXAMINE`, `BODY.PEEK[]`) with TLS 1.2+ certificate & hostname verification.
- Never exposes credentials, never modifies mailbox flags, never sends automatic replies.
- Deduplicates processed messages persistently in SQLite (`processed_inbox_messages`).
- Supports a single founder-authorized non-solicitation diagnostic send (`send-diagnostic`).
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, parseaddr, parsedate_to_datetime
import imaplib
import json
import os
from pathlib import Path
import re
import smtplib
import sqlite3
import ssl
import time
from typing import Any, Dict, Optional, Sequence
from uuid import uuid4

from leadforge.operational import owner, reconcile
from leadforge.operational.deliverability import classify_failure
from leadforge.operational.database import connect
from leadforge.operational.provider import load_env_secret
from leadforge.operational.store import Denied, IST, OperationalStore
from leadforge.operational.synthetic import message_id
from leadforge.utils import clean_text

from .responses import apply_response_event
from .workspace import WorkspaceStore, utc_now

MONITOR_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS processed_inbox_messages (
    id TEXT PRIMARY KEY,
    folder TEXT NOT NULL,
    uidvalidity TEXT NOT NULL,
    uid TEXT NOT NULL,
    message_id TEXT NOT NULL DEFAULT '',
    sender_email TEXT NOT NULL DEFAULT '',
    matched_kind TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT '',
    processed_at_utc TEXT NOT NULL,
    UNIQUE(folder, uidvalidity, uid)
);

CREATE TABLE IF NOT EXISTS diagnostic_messages (
    id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL UNIQUE,
    recipient_email TEXT NOT NULL,
    sender_email TEXT NOT NULL,
    reply_to TEXT NOT NULL,
    subject TEXT NOT NULL,
    authorization_ref TEXT NOT NULL,
    smtp_code INTEGER,
    smtp_response TEXT NOT NULL DEFAULT '',
    sent_at_utc TEXT NOT NULL,
    sent_folder_confirmed INTEGER NOT NULL DEFAULT 0,
    reply_received_at_utc TEXT NOT NULL DEFAULT '',
    reply_headers_json TEXT NOT NULL DEFAULT '{}'
);
"""


def ensure_monitor_tables(ws: WorkspaceStore) -> None:
    with sqlite3.connect(str(ws.path), timeout=5.0) as conn:
        conn.executescript(MONITOR_SCHEMA_SQL)
        conn.commit()


def _extract_body_text(mail: EmailMessage) -> str:
    body_part = mail.get_body(preferencelist=("plain", "html"))
    if body_part is None:
        return ""
    try:
        text = body_part.get_content()
    except Exception:
        payload = body_part.get_payload(decode=True) or b""
        text = payload.decode("utf-8", errors="replace")
    if body_part.get_content_type() == "text/html":
        text = re.sub(r"<[^>]+>", " ", str(text))
    return clean_text(str(text))[:4000]


def _is_dsn_message(mail: EmailMessage) -> bool:
    ct = (mail.get_content_type() or "").lower()
    if ct == "multipart/report" and (mail.get_param("report-type") or "").lower() == "delivery-status":
        return True
    sender = parseaddr(str(mail.get("From") or ""))[1].lower()
    if sender.startswith(("mailer-daemon@", "postmaster@")):
        return True
    return any(p.get_content_type() in reconcile.DSN_PARTS for p in mail.walk())


def record_campaign_dsn(store: OperationalStore, mail: EmailMessage, *, evidence_ref: str):
    """Record an exact DSN match against the owner's durable SMTP acceptances."""
    settings = owner._settings(store)
    with closing(connect(store.path, readonly=True)) as db:
        accepted = reconcile._accepted_index(db, settings["sender"])
        if settings["login"] != settings["sender"]:
            accepted.update(reconcile._accepted_index(db, settings["login"]))
    try:
        event_id = message_id(mail)
        mid, identity, action, status, diagnostic, remote = reconcile._dsn_effect(
            mail, accepted, None, synthetic=False)
        received = parsedate_to_datetime(str(mail.get("Date", "")))
        if received.tzinfo is None:
            return None
    except (Denied, ValueError):
        return None
    store.record_owner_dsn(event_id=event_id, message_id=mid, recipient=identity["recipient"],
                           received_at=received.astimezone(timezone.utc).isoformat(), action=action,
                           status=status, subject=str(mail.get("Subject", "")), diagnostic=diagnostic,
                           remote_mta=remote, evidence_ref=evidence_ref)
    return dict(category=f"DSN_{action.upper()}", original_message_id=mid, status=status,
                failure_class=classify_failure(status, diagnostic))


def _known_targets(ws: WorkspaceStore) -> Dict[str, Any]:
    ensure_monitor_tables(ws)
    prospect_emails = {
        p["contact_email"].strip().lower(): p
        for p in ws.list_prospects(limit=2000)
        if p.get("contact_email")
    }
    with closing(sqlite3.connect(ws.path.as_uri() + "?mode=ro", uri=True, timeout=5.0)) as conn:
        conn.row_factory = sqlite3.Row
        diag_rows = conn.execute("SELECT * FROM diagnostic_messages").fetchall()
    diag_by_mid = {r["message_id"].strip("<>").lower(): dict(r) for r in diag_rows}
    diag_emails = {r["recipient_email"].strip().lower() for r in diag_rows}
    return {
        "prospect_emails": prospect_emails,
        "diag_by_mid": diag_by_mid,
        "diag_emails": diag_emails,
    }


def _already_processed(ws: WorkspaceStore, folder: str, uidvalidity: str, uid: str, mid: str) -> bool:
    with closing(sqlite3.connect(ws.path.as_uri() + "?mode=ro", uri=True, timeout=5.0)) as conn:
        if conn.execute(
            "SELECT 1 FROM processed_inbox_messages WHERE folder=? AND uidvalidity=? AND uid=?",
            (folder, uidvalidity, uid),
        ).fetchone():
            return True
        if mid and conn.execute(
            "SELECT 1 FROM processed_inbox_messages WHERE message_id=?",
            (mid,),
        ).fetchone():
            return True
    return False


def _mark_processed(
    ws: WorkspaceStore,
    *,
    folder: str,
    uidvalidity: str,
    uid: str,
    message_id: str,
    sender_email: str,
    matched_kind: str,
    classification: str,
) -> None:
    rec_id = f"{folder}:{uidvalidity}:{uid}"
    with sqlite3.connect(str(ws.path), timeout=5.0) as conn:
        conn.execute(
            """INSERT OR IGNORE INTO processed_inbox_messages
               (id, folder, uidvalidity, uid, message_id, sender_email, matched_kind, classification, processed_at_utc)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (rec_id, folder, uidvalidity, uid, message_id, sender_email, matched_kind, classification, utc_now()),
        )
        conn.commit()


def process_raw_message(
    ws: WorkspaceStore,
    raw_bytes: bytes,
    *,
    folder: str = "INBOX",
    uidvalidity: str = "0",
    uid: str = "0",
    operational_store: Optional[OperationalStore] = None,
    owner_store: Optional[OperationalStore] = None,
) -> Dict[str, Any]:
    """Associate and classify one raw RFC822 message (used by both live monitor & tests)."""
    ensure_monitor_tables(ws)
    targets = _known_targets(ws)
    mail = BytesParser(policy=policy.default).parsebytes(raw_bytes)
    mid = str(mail.get("Message-ID") or "").strip().strip("<>").lower()
    if _already_processed(ws, folder, uidvalidity, uid, mid):
        return {"status": "duplicate", "message_id": mid}

    sender = parseaddr(str(mail.get("From") or ""))[1].strip().lower()
    subject = str(mail.get("Subject") or "")
    body = _extract_body_text(mail)
    in_reply_to = str(mail.get("In-Reply-To") or "").strip().strip("<>").lower()
    references = str(mail.get("References") or "").lower()
    is_dsn = _is_dsn_message(mail)

    # 1. Check diagnostic reply correlation first
    matched_diag = None
    for dmid, drow in targets["diag_by_mid"].items():
        if (dmid and sender == drow["recipient_email"].lower()
                and (dmid == in_reply_to or f"<{dmid}>" in references.split())):
            matched_diag = drow
            break
    if matched_diag is not None and not is_dsn:
        headers_summary = {
            "from": str(mail.get("From") or ""),
            "to": str(mail.get("To") or ""),
            "subject": subject,
            "in_reply_to": in_reply_to,
            "message_id": mid,
            "date": str(mail.get("Date") or ""),
            "authentication_results": str(mail.get("Authentication-Results") or ""),
        }
        with sqlite3.connect(str(ws.path), timeout=5.0) as conn:
            conn.execute(
                "UPDATE diagnostic_messages SET reply_received_at_utc=?, reply_headers_json=? WHERE message_id=?",
                (utc_now(), json.dumps(headers_summary), matched_diag["message_id"]),
            )
            conn.commit()
        _mark_processed(
            ws, folder=folder, uidvalidity=uidvalidity, uid=uid, message_id=mid,
            sender_email=sender, matched_kind="diagnostic_reply", classification="DIAGNOSTIC_REPLY",
        )
        ws.log_activity(
            "diagnostic_reply",
            f"Matched diagnostic reply from {sender} to {matched_diag['message_id']}",
            details=headers_summary,
        )
        return {"status": "matched_diagnostic", "message_id": mid, "original_message_id": matched_diag["message_id"]}

    # 2. Match DSNs against the actual sender's accepted-message ledger.
    if is_dsn:
        res = record_campaign_dsn(owner_store, mail, evidence_ref=f"imap:{folder}:{uidvalidity}:{uid}:{mid}") if owner_store else None
        if res:
            _mark_processed(
                ws, folder=folder, uidvalidity=uidvalidity, uid=uid, message_id=mid,
                sender_email=sender, matched_kind="campaign_dsn", classification=res["category"],
            )
            return {"status": "processed_dsn", "result": res}
        _mark_processed(
            ws, folder=folder, uidvalidity=uidvalidity, uid=uid, message_id=mid,
            sender_email=sender, matched_kind="unmatched", classification="UNMATCHED",
        )
        return {"status": "unmatched", "message_id": mid}

    # 3. Check known prospect email reply
    if sender in targets["prospect_emails"]:
        res = apply_response_event(
            ws,
            sender_email=sender,
            subject=subject,
            body=body,
            is_dsn=False,
            operational_store=operational_store,
            evidence_ref=f"imap:{folder}:{uidvalidity}:{uid}:{mid}",
        )
        _mark_processed(
            ws, folder=folder, uidvalidity=uidvalidity, uid=uid, message_id=mid,
            sender_email=sender, matched_kind="prospect_reply", classification=res["category"],
        )
        return {"status": "processed_reply", "result": res}

    # 4. Ignore unrelated mailbox traffic (never store bodies of unrelated emails!)
    _mark_processed(
        ws, folder=folder, uidvalidity=uidvalidity, uid=uid, message_id=mid,
        sender_email="", matched_kind="ignored_unrelated", classification="IGNORED",
    )
    return {"status": "ignored_unrelated", "message_id": mid}


def poll_gmail_inbox(
    ws: WorkspaceStore,
    *,
    env_file: Path,
    login: str,
    env_key: str = "GMAIL_APP_PASSWORD",
    host: str = "imap.gmail.com",
    port: int = 993,
    since_date: Optional[str] = None,
    operational_db: Optional[str | Path] = None,
    owner_db: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Read-only poll of current-campaign INBOX and Sent diagnostic confirmation."""
    ensure_monitor_tables(ws)
    started = time.monotonic()
    secret = load_env_secret(env_file, env_key).decode("ascii")
    since_str = since_date or ws.get_setting("inbox.poll_since_date", "") or datetime.now(IST).date().isoformat()
    d = date.fromisoformat(since_str)
    # Subtract 1 day buffer for timezone differences (UTC vs IST)
    imap_since = (d - timedelta(days=1)).strftime("%d-%b-%Y")

    op_store = None
    if operational_db and Path(operational_db).exists():
        op_store = OperationalStore(operational_db)
    owner_store = None
    if owner_db and Path(owner_db).exists():
        candidate = OperationalStore(owner_db)
        settings = owner._settings(candidate)
        if settings["workspace"] == str(ws.path.resolve()) and settings["login"] == login.lower():
            owner_store = candidate

    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    summary: Dict[str, Any] = {
        "ts_utc": utc_now(),
        "since_date": since_str,
        "status": "ok",
        "messages_scanned": 0,
        "matched_replies": 0,
        "matched_dsns": 0,
        "matched_diagnostics": 0,
        "sent_confirmed": 0,
        "duplicates": 0,
        "unrelated_ignored": 0,
        "error": None,
    }

    try:
        with imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=20) as imap:
            imap.login(login, secret)
            # 1. Read-only INBOX scan scoped to current campaign start date
            typ, _ = imap.select("INBOX", readonly=True)
            if typ != "OK":
                raise RuntimeError("Failed to EXAMINE INBOX")
            uv_typ, uv_data = imap.status("INBOX", "(UIDVALIDITY)")
            uidvalidity = "0"
            if uv_typ == "OK" and uv_data and uv_data[0]:
                m = re.search(rb"UIDVALIDITY\s+(\d+)", uv_data[0])
                if m:
                    uidvalidity = m.group(1).decode("ascii")
            s_typ, s_data = imap.uid("search", None, f"(SINCE {imap_since})")
            uids = s_data[0].split() if (s_typ == "OK" and s_data and s_data[0]) else []
            # Bound per-poll scan safely
            for raw_uid in uids[-100:]:
                uid_str = raw_uid.decode("ascii")
                # Fast skip if already processed by (folder, uidvalidity, uid)
                with closing(sqlite3.connect(ws.path.as_uri() + "?mode=ro", uri=True, timeout=5.0)) as conn:
                    if conn.execute(
                        "SELECT 1 FROM processed_inbox_messages WHERE folder='INBOX' AND uidvalidity=? AND uid=?",
                        (uidvalidity, uid_str),
                    ).fetchone():
                        summary["duplicates"] += 1
                        continue
                f_typ, f_data = imap.uid("fetch", raw_uid, "(BODY.PEEK[])")
                if f_typ != "OK" or not f_data:
                    continue
                raw_bytes = b""
                for part in f_data:
                    if isinstance(part, tuple) and len(part) == 2 and isinstance(part[1], (bytes, bytearray)):
                        raw_bytes = bytes(part[1])
                        break
                if not raw_bytes:
                    continue
                summary["messages_scanned"] += 1
                outcome = process_raw_message(
                    ws,
                    raw_bytes,
                    folder="INBOX",
                    uidvalidity=uidvalidity,
                    uid=uid_str,
                    operational_store=op_store,
                    owner_store=owner_store,
                )
                st = outcome["status"]
                if st == "processed_reply":
                    summary["matched_replies"] += 1
                elif st == "processed_dsn":
                    summary["matched_dsns"] += 1
                elif st == "matched_diagnostic":
                    summary["matched_diagnostics"] += 1
                elif st == "duplicate":
                    summary["duplicates"] += 1
                else:
                    summary["unrelated_ignored"] += 1

            # 2. Check Sent-folder evidence for any unconfirmed diagnostic messages
            with closing(sqlite3.connect(ws.path.as_uri() + "?mode=ro", uri=True, timeout=5.0)) as conn:
                pending_diags = [r[0] for r in conn.execute(
                    "SELECT message_id FROM diagnostic_messages WHERE sent_folder_confirmed = 0"
                ).fetchall()]
            if pending_diags:
                st_typ, _ = imap.select('"[Gmail]/Sent Mail"', readonly=True)
                if st_typ == "OK":
                    for dmid in pending_diags:
                        ss_typ, ss_data = imap.uid("search", None, f'HEADER Message-ID "<{dmid}>"')
                        if ss_typ == "OK" and ss_data and ss_data[0].strip():
                            with sqlite3.connect(str(ws.path), timeout=5.0) as conn:
                                conn.execute(
                                    "UPDATE diagnostic_messages SET sent_folder_confirmed = 1 WHERE message_id = ?",
                                    (dmid,),
                                )
                                conn.commit()
                            summary["sent_confirmed"] += 1
    except Exception as exc:
        summary["status"] = "error"
        summary["error"] = f"{type(exc).__name__}"

    summary["seconds"] = round(time.monotonic() - started, 4)
    ws.set_setting("inbox.poll_since_date", since_str)
    ws.set_setting("inbox.last_poll_utc", summary["ts_utc"])
    ws.set_setting("inbox.last_status", summary["status"])
    ws.set_setting("inbox.last_summary_json", json.dumps(summary))
    if summary["status"] != "ok" or summary["matched_replies"] or summary["matched_dsns"] or summary["matched_diagnostics"]:
        ws.log_activity(
            "inbox_monitor",
            f"Inbox poll {summary['status']}: scanned={summary['messages_scanned']}, "
            f"replies={summary['matched_replies']}, dsns={summary['matched_dsns']}, diag={summary['matched_diagnostics']}",
            level="warning" if summary["status"] != "ok" else "info",
            details=summary,
        )
    return summary


def send_authorized_diagnostic(
    ws: WorkspaceStore,
    *,
    to_email: str,
    authorization_ref: str,
    env_file: Path,
    login: str = "orvionstudio.co@gmail.com",
    sender_from: str = "hello@orviontech.xyz",
    reply_to: str = "hello@orviontech.xyz",
    env_key: str = "GMAIL_APP_PASSWORD",
    host: str = "smtp.gmail.com",
    port: int = 465,
    owner_db: Optional[Path] = None,
) -> Dict[str, Any]:
    """Send ONE explicitly authorized non-solicitation diagnostic email and record its Message-ID."""
    ensure_monitor_tables(ws)
    if not authorization_ref or not authorization_ref.strip():
        raise ValueError("Explicit founder authorization reference required for diagnostic transmission")
    from leadforge.normalizer import is_valid_recipient_email

    if os.getenv("LEADFORGE_STRICT_OFFLINE") == "1" or host != "smtp.gmail.com" or port != 465:
        raise ValueError("Diagnostic requires the live Gmail TLS endpoint")
    if not all(is_valid_recipient_email(addr)[0] for addr in (sender_from, to_email, reply_to)):
        raise ValueError("Expected a single valid test mailbox")
    with closing(connect(ws.path, readonly=True)) as db:
        if db.execute("SELECT 1 FROM prospects WHERE lower(contact_email)=?", (to_email.lower(),)).fetchone():
            raise ValueError("Use a consenting test mailbox outside the business queue")
    state = owner_db or Path(os.getenv("LEADFORGE_OWNER_DIR", "~/.local/share/leadforge/owner")).expanduser() / "owner.db"
    if state.exists() or owner_db is not None:
        with closing(connect(state, readonly=True)) as db:
            if db.execute("""SELECT 1 FROM permanent_suppressions WHERE (kind='email' AND value=?)
                             OR (kind='domain' AND value=?) UNION ALL SELECT 1 FROM attempts WHERE recipient=?""",
                          (to_email.lower(), to_email.lower().split("@")[1], to_email.lower())).fetchone():
                raise ValueError("Test mailbox conflicts with suppression or transmission history")
    secret = load_env_secret(env_file, env_key).decode("ascii")
    mid = f"diag-{uuid4().hex}@orviontech.xyz"
    subject = f"LeadForge email test ({mid[5:13]})"
    body = (
        "Hello,\n\nThis is the email test you requested. Please reply with the folder where "
        "you found this message, such as Inbox or Spam. Your reply will help verify forwarding.\n\n"
        "Thank you,\nOrvionTech"
    )
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = sender_from
    msg["To"] = to_email.strip()
    msg["Reply-To"] = reply_to
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{mid}>"
    msg["Date"] = format_datetime(datetime.now(timezone.utc))
    msg.set_content(body)

    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    class DiagnosticSMTP(smtplib.SMTP_SSL):
        def data(self, msg):
            self.final_response = super().data(msg)
            return self.final_response

    with DiagnosticSMTP(host, port, context=ctx, timeout=20) as smtp:
        smtp.ehlo("leadforge.local")
        smtp.login(login, secret)
        smtp.send_message(msg, from_addr=sender_from, to_addrs=[to_email.strip()])
        code, reply = smtp.final_response
        resp_text = reply.decode("utf-8", errors="replace")

    with sqlite3.connect(str(ws.path), timeout=5.0) as conn:
        conn.execute(
            """INSERT INTO diagnostic_messages
               (id, message_id, recipient_email, sender_email, reply_to, subject, authorization_ref,
                smtp_code, smtp_response, sent_at_utc)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (f"diag_{uuid4().hex[:12]}", mid, to_email.strip().lower(), sender_from, reply_to,
             subject, authorization_ref.strip(), code, resp_text, utc_now()),
        )
        conn.commit()
    ws.log_activity(
        "diagnostic_send",
        f"Authorized diagnostic submitted to {to_email.strip()} (smtp_code={code}, mid={mid})",
        details={"message_id": mid, "authorization_ref": authorization_ref.strip(), "smtp_code": code},
    )
    return {
        "message_id": mid,
        "to": to_email.strip(),
        "from": sender_from,
        "reply_to": reply_to,
        "subject": subject,
        "smtp_code": code,
        "smtp_response": resp_text,
        "note": "SMTP acceptance does not prove recipient delivery; verify recipient receipt and headers.",
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--workspace-db", required=True)
    parser.add_argument("--operational-db")
    parser.add_argument("--owner-db", type=Path)
    parser.add_argument("--env-file", default="/mnt/data/projects/leadforge/leadforge/.env")
    parser.add_argument("--login", default="orvionstudio.co@gmail.com")
    sub = parser.add_subparsers(dest="command", required=True)

    poll_cmd = sub.add_parser("poll", help="Run one read-only inbox poll scoped to current campaign")
    poll_cmd.add_argument("--since")

    diag_cmd = sub.add_parser("send-diagnostic", help="Send one founder-authorized diagnostic message")
    diag_cmd.add_argument("--to", required=True)
    diag_cmd.add_argument("--authorized-by", required=True)
    diag_cmd.add_argument("--gmail-from", action="store_true", help="Use the login for this diagnostic only")

    args = parser.parse_args(argv)
    ws = WorkspaceStore(args.workspace_db)

    if args.command == "poll":
        res = poll_gmail_inbox(
            ws,
            env_file=Path(args.env_file),
            login=args.login,
            since_date=args.since,
            operational_db=args.operational_db,
            owner_db=args.owner_db or Path(os.getenv("LEADFORGE_OWNER_DIR", "~/.local/share/leadforge/owner"))
            .expanduser() / "owner.db",
        )
        print(json.dumps(res, indent=2))
        return 0 if res["status"] == "ok" else 1

    if args.command == "send-diagnostic":
        res = send_authorized_diagnostic(
            ws,
            to_email=args.to,
            authorization_ref=args.authorized_by,
            owner_db=args.owner_db,
            sender_from=args.login if args.gmail_from else "hello@orviontech.xyz",
            env_file=Path(args.env_file),
            login=args.login,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["smtp_code"] == 250 else 2

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
