#!/usr/bin/env python3
"""Reconcile the E-1 truth repo against Gmail (protocol read-only: EXAMINE + BODY.PEEK[]).

Step A  Sent mail since epoch must match sends.csv one-to-one (integrity invariant),
        and unresolved attempts in attempts.csv are correlated or durably quarantined.
Step B  Inbound mail since epoch across INBOX, [Gmail]/Spam, and [Gmail]/All Mail
        (catching archived replies/DSNs) is classified into events.csv and BQ-5 states.
        UNSUBSCRIBE, NEGATIVE_REPLY, and 5.x.x HARD_BOUNCE_5XX auto-persist/repair to dnc.csv.
        AMBIGUOUS_REPLY, UNMATCHED_DSN, UNCLASSIFIED_DSN, unresolved attempts, CMP-34
        uncertainty, and unreachable folders increment blocking_quarantine.
Step C  reconcile_state.json (v2) is atomically published under truth_lock with coverage,
        ledger hashes, CMP-34 state, and explicit `unavailable_evidence_gaps`.

Exit code 0 only if there are no mismatches, no folder errors, and blocking_quarantine == 0.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import parsedate_to_datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import e1_lib as L  # noqa: E402
import e1_reply_classifier as C  # noqa: E402

SENT_FOLDER = "[Gmail]/Sent Mail"
ALL_MAIL_FOLDER = "[Gmail]/All Mail"
TRASH_FOLDER = "[Gmail]/Trash"
INBOUND_FOLDERS = ("INBOX", "[Gmail]/Spam", ALL_MAIL_FOLDER)
REQUIRED_FOLDERS = (SENT_FOLDER, *INBOUND_FOLDERS)
LEDGER_GRACE = timedelta(minutes=10)
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_ANGLE_RE = re.compile(r"<([^<>\s]+)>")
_DSN_SENDERS = {"mailer-daemon", "postmaster"}
_HARD_BOUNCE_5XX_RE = re.compile(r"\b5\.\d+\.\d+\b")
_SOFT_BOUNCE_4XX_RE = re.compile(r"\b4\.\d+\.\d+\b")

# BQ-5 canonical classification constants
BQ5_INITIATED = "INITIATED"
BQ5_SMTP_ACCEPTED = "SMTP_ACCEPTED"
BQ5_AMBIGUOUS_OUTCOME = "AMBIGUOUS_OUTCOME"
BQ5_MATCHED_SENT_FOLDER = "MATCHED_SENT_FOLDER"
BQ5_SOFT_BOUNCE_4XX = "SOFT_BOUNCE_4XX"
BQ5_HARD_BOUNCE_5XX = "HARD_BOUNCE_5XX"
BQ5_REPLY_POSITIVE = "REPLY_POSITIVE"
BQ5_REPLY_NEUTRAL = "REPLY_NEUTRAL"
BQ5_REPLY_NEGATIVE = "REPLY_NEGATIVE"
BQ5_UNSUBSCRIBE = "UNSUBSCRIBE"
BQ5_UNCLASSIFIED_QUARANTINE = "UNCLASSIFIED_QUARANTINE"


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def msg_dt(m: Message):
    try:
        dt = parsedate_to_datetime(m.get("Date", ""))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def msg_effective_dt(m: Message):
    """Prefer server-recorded IMAP INTERNALDATE when present; fall back to Date header."""
    internal = getattr(m, "_imap_internaldate", None)
    if isinstance(internal, datetime):
        return internal.astimezone(timezone.utc)
    return msg_dt(m)


def imap_since(dt: datetime) -> str:
    d = (dt - timedelta(days=1)).astimezone(timezone.utc)
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"


@dataclass
class Result:
    new_events: list = field(default_factory=list)
    new_sends: list = field(default_factory=list)
    new_attempts: list = field(default_factory=list)
    mismatches: list = field(default_factory=list)
    blocking: list = field(default_factory=list)
    unresolved_attempts: list = field(default_factory=list)
    unmatched: list = field(default_factory=list)
    new_dnc: list = field(default_factory=list)
    bq5_events: list = field(default_factory=list)
    unavailable_gaps: list = field(default_factory=list)
    folders_checked: list = field(default_factory=list)
    sent_checked: int = 0


def _ids_in(*header_values) -> list[str]:
    out = []
    for v in header_values:
        out.extend(L.norm_msgid(x) for x in _ANGLE_RE.findall(v or ""))
    return out


def _is_auto(m: Message) -> bool:
    auto = (m.get("Auto-Submitted") or "").strip().lower()
    prec = (m.get("Precedence") or "").strip().lower()
    return (bool(auto) and auto != "no") or prec in ("auto_reply", "bulk") or m.get("X-Autoreply") is not None


def _is_dsn(m: Message) -> bool:
    if m.get_content_type() == "multipart/report" and (m.get_param("report-type") or "").lower() == "delivery-status":
        return True
    local = L.norm_addr(m.get("From")).split("@")[0]
    return local in _DSN_SENDERS


def _is_bulk(m: Message) -> bool:
    return m.get("List-Unsubscribe") is not None or (m.get("Precedence") or "").strip().lower() in ("bulk", "list")


def _is_reply_shaped(m: Message) -> bool:
    return bool(m.get("In-Reply-To") or m.get("References") or str(m.get("Subject", "")).strip().lower().startswith("re:"))


class _Index:
    """Lossless conflict-preserving index over sends.csv."""

    def __init__(self, sends):
        self.by_mid: dict[str, list[dict]] = {}
        self.by_rcpt: dict[str, list[dict]] = {}
        self.by_domain: dict[str, list[dict]] = {}
        self.duplicate_ledger_mids: set[str] = set()
        for r in sends:
            mid = L.norm_msgid(r["message_id"])
            if mid:
                bucket = self.by_mid.setdefault(mid, [])
                bucket.append(r)
                if len(bucket) > 1:
                    self.duplicate_ledger_mids.add(mid)
            addr = L.norm_addr(r["recipient"])
            if addr:
                self.by_rcpt.setdefault(addr, []).append(r)
            d = L.addr_domain(addr)
            if d and not L.is_freemail(d):
                self.by_domain.setdefault(d, []).append(r)


def _unique_business_row(rows: list[dict]) -> tuple[dict | None, bool]:
    """Return (row, is_conflicting) for a candidate list of sends rows."""
    if not rows:
        return None, False
    businesses = {r.get("business_id") or "" for r in rows}
    if len(businesses) > 1:
        return None, True
    # Also ensure distinct recipients don't conflict when matching by message_id
    return rows[-1], False


def _event(m, event_id, etype, row=None, matched_by="", dsn=None, note=""):
    dt = msg_dt(m) or msg_effective_dt(m)
    return {
        "event_id": event_id,
        "ts_utc": iso_utc(dt) if dt else "",
        "event_type": etype,
        "business_id": row["business_id"] if row else "",
        "recipient": row["recipient"] if row else "",
        "matched_message_id": L.norm_msgid(row["message_id"]) if row else "",
        "matched_by": matched_by,
        "dsn_action": dsn["action"] if dsn else "",
        "dsn_status": dsn["status"] if dsn else "",
        "from_addr": L.norm_addr(m.get("From")),
        "subject": " ".join(str(m.get("Subject", "")).split()),
        "note": note,
    }


def _evaluate_dsn_for_row(dsn: dict, row: dict) -> tuple[str, dict, str]:
    """Evaluate per-recipient DSN block against matched sends row; fail closed on unknown/conflict."""
    expected_rcpt = L.norm_addr(row.get("recipient"))
    entries = dsn.get("entries") or []
    matched_entries = [e for e in entries if e.get("recipient") == expected_rcpt]

    if not expected_rcpt or not matched_entries:
        return "UNCLASSIFIED_DSN", dsn, f"DSN lacks a recipient-specific block matching ledger recipient {expected_rcpt}"

    if len(matched_entries) > 1:
        actions = {e.get("action") for e in matched_entries}
        statuses = {e.get("status") for e in matched_entries}
        if len(actions) > 1 or len(statuses) > 1:
            return "UNCLASSIFIED_DSN", dsn, "conflicting DSN entries for recipient"

    entry = matched_entries[0]
    action = (entry.get("action") or "").strip().lower()
    status = (entry.get("status") or "").strip()
    scoped_dsn = dict(dsn, action=action, status=status, recipients=[expected_rcpt] if expected_rcpt else dsn.get("recipients", []))

    if action == "failed":
        if _HARD_BOUNCE_5XX_RE.search(status) or _SOFT_BOUNCE_4XX_RE.search(status):
            return "DSN_FAILED", scoped_dsn, ""
        return "UNCLASSIFIED_DSN", scoped_dsn, f"failed DSN has unrecognized status {status!r}"
    if action == "delayed":
        if status and not (_SOFT_BOUNCE_4XX_RE.search(status) or _HARD_BOUNCE_5XX_RE.search(status)):
            return "UNCLASSIFIED_DSN", scoped_dsn, f"delayed DSN has unrecognized status {status!r}"
        return "DSN_DELAYED", scoped_dsn, ""
    return "DSN_OTHER", scoped_dsn, f"unhandled DSN action {action!r}"


def classify_inbound(m: Message, idx: _Index):
    """Return (event_type, sends_row_or_None, matched_by, dsn_or_None, note) for one inbound message."""
    if _is_dsn(m):
        dsn = L.parse_dsn(m) or {"action": "", "status": "", "recipients": [], "original_msgids": [], "entries": []}
        matched_rows: list[dict] = []
        for mid in dsn["original_msgids"]:
            matched_rows.extend(idx.by_mid.get(mid, []))
        if not matched_rows:
            return "UNMATCHED_DSN", None, "", dsn, "original Message-ID not in sends.csv: " + ",".join(dsn["original_msgids"])
        uniq_targets = {(r.get("business_id", ""), L.norm_addr(r.get("recipient", ""))) for r in matched_rows}
        if len(uniq_targets) > 1:
            return "UNCLASSIFIED_DSN", None, "dsn_original_message_id", dsn, "DSN original Message-ID matched conflicting sends rows"
        row = matched_rows[-1]
        etype, scoped_dsn, note = _evaluate_dsn_for_row(dsn, row)
        return etype, row, "dsn_original_message_id", scoped_dsn, note

    row, how = None, ""
    for mid in _ids_in(m.get("In-Reply-To"), m.get("References")):
        candidates = idx.by_mid.get(mid, [])
        if candidates:
            uniq = {(r.get("business_id", ""), L.norm_addr(r.get("recipient", ""))) for r in candidates}
            if len(uniq) > 1:
                return "AMBIGUOUS_REPLY", None, "header", None, f"header Message-ID {mid} matched conflicting sends rows"
            row, how = candidates[-1], "header"
            break
    if row is None:
        sender = L.norm_addr(m.get("From"))
        if sender in idx.by_rcpt:
            cand, conflict = _unique_business_row(idx.by_rcpt[sender])
            if conflict:
                return "AMBIGUOUS_REPLY", None, "address", None, f"sender address {sender} matched multiple businesses"
            row, how = cand, "address"
        else:
            d = L.addr_domain(sender)
            if d and not L.is_freemail(d) and d in idx.by_domain:
                cand, conflict = _unique_business_row(idx.by_domain[d])
                if conflict:
                    return "AMBIGUOUS_REPLY", None, "domain", None, f"sender domain {d} matched multiple businesses"
                row, how = cand, "domain"
    if row is None:
        return "UNMATCHED", None, "", None, ""
    return ("AUTO_REPLY" if _is_auto(m) else "REPLY"), row, how, None, ""


_EVENT_FOR_CATEGORY = {
    C.UNSUBSCRIBE: "UNSUBSCRIBE",
    C.NEGATIVE_REPLY: "NEGATIVE_REPLY",
    C.AMBIGUOUS_REPLY: "AMBIGUOUS_REPLY",
    C.HUMAN_REPLY: "REPLY",
}
_DNC_REASON = {
    C.UNSUBSCRIBE: "UNSUBSCRIBED",
    C.NEGATIVE_REPLY: "NEGATIVE_REPLY",
}


def reply_text(m: Message) -> str:
    """The sender's text: text/plain, else text/html converted to text. Never stored in truth."""
    text = L.text_body(m)
    if text.strip():
        return text
    for part in m.walk():
        if part.get_content_type() == "text/html" and part.get_content_disposition() != "attachment":
            payload = part.get_payload(decode=True)
            if payload:
                return C.html_to_text(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
    return ""


def classify_message(m: Message) -> C.Verdict:
    """Classify the sender's words in one inbound message; fail closed to AMBIGUOUS_REPLY."""
    try:
        return C.classify_reply(str(m.get("Subject", "")), reply_text(m), m)
    except Exception as e:  # noqa: BLE001
        return C.Verdict(C.AMBIGUOUS_REPLY, "A_ERROR", f"message could not be read ({type(e).__name__})")


def map_event_to_bq5(ev: dict, verdict: C.Verdict | None = None) -> str:
    """Map an inbound/reconciled event + optional classifier verdict to a canonical BQ-5 state."""
    et = ev.get("event_type", "")
    dsn_status = ev.get("dsn_status", "")
    if et == "UNSUBSCRIBE":
        return BQ5_UNSUBSCRIBE
    if et == "NEGATIVE_REPLY":
        return BQ5_REPLY_NEGATIVE
    if et == "REPLY":
        if verdict is not None and verdict.rule_id == "H_ENGAGE":
            return BQ5_REPLY_POSITIVE
        if "H_ENGAGE" in (ev.get("note") or ""):
            return BQ5_REPLY_POSITIVE
        return BQ5_REPLY_NEUTRAL
    if et == "DSN_FAILED":
        if _HARD_BOUNCE_5XX_RE.search(dsn_status):
            return BQ5_HARD_BOUNCE_5XX
        if _SOFT_BOUNCE_4XX_RE.search(dsn_status):
            return BQ5_SOFT_BOUNCE_4XX
        return BQ5_UNCLASSIFIED_QUARANTINE
    if et == "DSN_DELAYED":
        if dsn_status and not (_SOFT_BOUNCE_4XX_RE.search(dsn_status) or _HARD_BOUNCE_5XX_RE.search(dsn_status)):
            return BQ5_UNCLASSIFIED_QUARANTINE
        return BQ5_SOFT_BOUNCE_4XX
    if et in ("AMBIGUOUS_REPLY", "UNMATCHED_DSN", "DSN_OTHER", "UNCLASSIFIED_DSN"):
        return BQ5_UNCLASSIFIED_QUARANTINE
    if et == "AUTO_REPLY":
        return BQ5_REPLY_NEUTRAL
    return BQ5_UNCLASSIFIED_QUARANTINE


def suppression_rows(verdict: C.Verdict | None, m: Message | None, row, event_id: str, ts: str, have, *, reason_override: str = "", extra_addrs: tuple[str, ...] = ()) -> list[dict]:
    """Generate durable dnc.csv rows for UNSUBSCRIBE / NEGATIVE_REPLY."""
    reason = reason_override or (_DNC_REASON.get(verdict.category) if verdict else "")
    if not reason:
        return []
    sender = L.norm_addr(m.get("From")) if m is not None else ""
    contacted = L.norm_addr(row["recipient"]) if row else ""
    addr_candidates = [a for a in (contacted, sender, *extra_addrs) if a]
    targets = [("email", a) for a in addr_candidates]
    domain_seed = contacted or sender or (addr_candidates[0] if addr_candidates else "")
    domain = L.addr_domain(domain_seed)
    if domain and not L.is_freemail(domain):
        targets.append(("domain", domain))
    out, seen = [], set()
    for kind, value in targets:
        if (kind, value) in seen or have(kind, value, reason):
            continue
        seen.add((kind, value))
        out.append({"kind": kind, "value": value, "reason": reason, "source": event_id, "added_utc": ts})
    return out


def dsn_bounce_suppression_rows(ev: dict, dsn: dict | None, have) -> list[dict]:
    """Persist permanent 5.x.x hard bounces (e.g., 5.7.1) to dnc.csv without inferring cause."""
    if ev.get("event_type") != "DSN_FAILED":
        return []
    status = ev.get("dsn_status") or ""
    if not _HARD_BOUNCE_5XX_RE.search(status):
        return []
    targets: list[str] = []
    if ev.get("recipient"):
        targets.append(L.norm_addr(ev["recipient"]))
    for addr in (dsn or {}).get("recipients", []):
        norm = L.norm_addr(addr)
        if norm and norm not in targets:
            targets.append(norm)
    out = []
    for addr in targets:
        if addr and not have("email", addr, "HARD_BOUNCE_5XX"):
            out.append(
                {
                    "kind": "email",
                    "value": addr,
                    "reason": "HARD_BOUNCE_5XX",
                    "source": ev["event_id"],
                    "added_utc": ev.get("ts_utc") or "",
                }
            )
    return out


def _message_content_digest(m: Message) -> str:
    """Compute a stable content digest distinguishing distinct messages that lack Message-ID."""
    headers = "|".join([
        L.norm_addr(m.get("From")),
        ",".join(L.all_recipients(m, ("to", "cc", "bcc"))),
        str(m.get("Date") or "").strip(),
        " ".join(str(m.get("Subject") or "").split()),
        L.norm_msgid(m.get("In-Reply-To")),
        " ".join(L.norm_msgid(x) for x in _ids_in(m.get("References"))),
    ])
    body = reply_text(m).replace("\r\n", "\n").strip()
    if not body:
        try:
            body = m.as_bytes().decode("latin-1", errors="replace")
        except Exception:
            body = str(m.get_payload() or "")
    dsn = L.parse_dsn(m)
    dsn_part = json.dumps(dsn, sort_keys=True) if dsn else ""
    payload = f"{headers}\n{body}\n{dsn_part}"
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()


def _event_id(m: Message, content_digest: str | None = None) -> str:
    mid = L.norm_msgid(m.get("Message-ID"))
    if mid:
        return mid
    digest = content_digest or _message_content_digest(m)
    return "noid-" + digest[:20]


def _is_blocking_event(ev: dict, resolved: frozenset[str] | set[str]) -> bool:
    eid = L.norm_msgid(ev.get("event_id", ""))
    if eid in resolved:
        return False
    et = ev.get("event_type", "")
    if et in ("UNMATCHED_DSN", "AMBIGUOUS_REPLY", "DSN_OTHER", "UNCLASSIFIED_DSN"):
        return True
    if et == "DSN_FAILED":
        st = ev.get("dsn_status") or ""
        if not (_HARD_BOUNCE_5XX_RE.search(st) or _SOFT_BOUNCE_4XX_RE.search(st)):
            return True
    if et == "DSN_DELAYED":
        st = ev.get("dsn_status") or ""
        if st and not (_SOFT_BOUNCE_4XX_RE.search(st) or _HARD_BOUNCE_5XX_RE.search(st)):
            return True
    return False


def _repair_suppressions_from_events(all_events: list[dict], now: datetime, have) -> list[dict]:
    """Repair missing DNC projections from existing durable events without fabricating evidence."""
    repaired: list[dict] = []
    for ev in all_events:
        et = ev.get("event_type", "")
        ts = ev.get("ts_utc") or iso_utc(now)
        if et == "DSN_FAILED":
            rows = dsn_bounce_suppression_rows(ev, None, have)
            repaired.extend(rows)
        elif et in ("UNSUBSCRIBE", "NEGATIVE_REPLY"):
            reason = "UNSUBSCRIBED" if et == "UNSUBSCRIBE" else "NEGATIVE_REPLY"
            extra = tuple(a for a in (L.norm_addr(ev.get("recipient")), L.norm_addr(ev.get("from_addr"))) if a)
            rows = suppression_rows(
                None,
                None,
                {"recipient": ev.get("recipient", "")} if ev.get("recipient") else None,
                ev.get("event_id", ""),
                ts,
                have,
                reason_override=reason,
                extra_addrs=extra,
            )
            repaired.extend(rows)
    return repaired


def reconcile(
    sends,
    events,
    sent_msgs,
    inbound_msgs,
    epoch,
    identity,
    now,
    resolved=frozenset(),
    dnc_rows=(),
    folder_errors=(),
    attempts=(),
    reservations=None,
    resolved_attempts=None,
    cmp34_status: str = "NOT_APPLICABLE",
    trash_msgs=(),
) -> Result:
    res = Result()
    idx = _Index(sends)
    dnc_rows = list(dnc_rows)
    added: list[dict] = []
    reservations = reservations or {}
    resolved_attempts = resolved_attempts or {}

    def have(kind, value, reason):
        return L.dnc_has_reason(dnc_rows + added, kind, value, reason)

    known_events = {L.norm_msgid(e["event_id"]) for e in events}
    all_events = list(events)
    ident = L.norm_addr(identity)
    blocking_items: list[str] = []

    # --- Step B: inbound (deduplicated across INBOX, Spam, All Mail) ------------------------
    seen_inbound_content: dict[str, str] = {}
    for m in inbound_msgs:
        dt = msg_effective_dt(m)
        if dt is not None and dt < epoch:
            continue
        if L.norm_addr(m.get("From")) == ident:
            continue
        digest = _message_content_digest(m)
        raw_mid = L.norm_msgid(m.get("Message-ID"))
        eid = _event_id(m, digest)
        if raw_mid and raw_mid in seen_inbound_content:
            if seen_inbound_content[raw_mid] == digest:
                continue
            # Conflicting duplicate Message-ID across distinct inbound messages
            res.mismatches.append({
                "code": "CONFLICTING_MESSAGE_ID",
                "message_id": raw_mid,
                "detail": f"distinct inbound messages share Message-ID <{raw_mid}>",
            })
            blocking_items.append(f"CONFLICTING_MESSAGE_ID:{raw_mid}")
            eid = f"{raw_mid}#dup-{digest[:12]}"
        elif eid in seen_inbound_content:
            continue
        seen_inbound_content[raw_mid or eid] = digest
        if raw_mid and eid != raw_mid:
            seen_inbound_content[eid] = digest
        if eid in known_events:
            continue

        etype, row, how, dsn, note = classify_inbound(m, idx)
        verdict = None
        if etype == "REPLY" or (etype == "UNMATCHED" and not _is_bulk(m) and _is_reply_shaped(m)):
            verdict = classify_message(m)
            if etype == "REPLY":
                etype = _EVENT_FOR_CATEGORY[verdict.category]
                note = f"{verdict.rule_id}: {verdict.reason}"
            elif verdict.category in (C.UNSUBSCRIBE, C.NEGATIVE_REPLY):
                etype = _EVENT_FOR_CATEGORY[verdict.category]
                note = f"unmatched {verdict.rule_id}: {verdict.reason}"

        ev = _event(m, eid, etype, row, how, dsn, note)
        if etype in ("UNMATCHED_DSN", "UNCLASSIFIED_DSN") and dsn and dsn.get("recipients") and not ev["recipient"]:
            ev["recipient"] = dsn["recipients"][0]
        if etype in ("UNSUBSCRIBE", "NEGATIVE_REPLY") and not ev["recipient"]:
            ev["recipient"] = L.norm_addr(m.get("From"))

        known_events.add(eid)
        res.new_events.append(ev)
        all_events.append(ev)

        bq5_state = map_event_to_bq5(ev, verdict)
        res.bq5_events.append({"event_id": eid, "bq5_status": bq5_state, "event_type": etype})

        if verdict is not None and etype in ("UNSUBSCRIBE", "NEGATIVE_REPLY"):
            drows = suppression_rows(verdict, m, row, eid, ev["ts_utc"] or iso_utc(now), have)
            res.new_dnc.extend(drows)
            added.extend(drows)
        if etype == "DSN_FAILED":
            brows = dsn_bounce_suppression_rows(ev, dsn, have)
            res.new_dnc.extend(brows)
            added.extend(brows)
        if etype == "UNMATCHED":
            res.unmatched.append(ev)

    # Repair any missing DNC projections from historical durable events (e.g., Jiya 5.7.1)
    repaired_dnc = _repair_suppressions_from_events(all_events, now, have)
    if repaired_dnc:
        res.new_dnc.extend(repaired_dnc)
        added.extend(repaired_dnc)

    # --- Step A: Sent <-> sends.csv + attempts.csv ------------------------------------------
    for dup_mid in sorted(idx.duplicate_ledger_mids):
        res.mismatches.append({
            "code": "DUPLICATE_LEDGER_MESSAGE_ID",
            "message_id": dup_mid,
            "detail": f"sends.csv contains multiple rows with Message-ID <{dup_mid}>",
        })

    latest_attempts = L.latest_attempts_by_id(list(attempts)) if attempts else {}
    attempts_by_mid: dict[str, list[dict]] = {}
    for att in latest_attempts.values():
        amid = L.norm_msgid(att.get("message_id"))
        if amid:
            attempts_by_mid.setdefault(amid, []).append(att)

    for aid in sorted(set(reservations) - set(latest_attempts)):
        res.unresolved_attempts.append(aid)
        blocking_items.append(f"ORPHAN_RESERVATION:{aid}")

    sent = [m for m in sent_msgs if (msg_effective_dt(m) is None or msg_effective_dt(m) >= epoch)]
    res.sent_checked = len(sent)
    by_mid_count: dict[str, list[Message]] = {}
    for m in sent:
        by_mid_count.setdefault(L.norm_msgid(m.get("Message-ID")), []).append(m)
    inbound_event_ids = {L.norm_msgid(e["event_id"]): e for e in all_events if e["event_type"] != "MANUAL_SENT"}
    step_seen: dict[tuple[str, str, str], set[str]] = {}

    for mid, group in by_mid_count.items():
        if not mid:
            for m in group:
                res.mismatches.append({
                    "code": "MISSING_SENT_MESSAGE_ID",
                    "message_id": _event_id(m),
                    "detail": "Sent message lacks a Message-ID header",
                })
            continue
        if len(group) > 1:
            res.mismatches.append({"code": "DUPLICATE_MESSAGE_ID", "message_id": mid, "detail": f"{len(group)} Sent messages share this Message-ID"})
        m = group[0]
        body_hash = L.body_sha256(L.text_body(m))
        rcpts = L.all_recipients(m, ("to", "cc", "bcc"))
        sent_from = L.norm_addr(m.get("From"))
        matched_rows = idx.by_mid.get(mid, [])
        if matched_rows:
            row = matched_rows[-1]
            if row["body_sha256"] != body_hash:
                res.mismatches.append({"code": "BODY_HASH_MISMATCH", "message_id": mid, "detail": f"ledger {row['body_sha256'][:12]} != sent {body_hash[:12]}"})
            expected_rcpt = L.norm_addr(row["recipient"])
            if set(rcpts) != {expected_rcpt}:
                res.mismatches.append({"code": "RECIPIENT_MISMATCH", "message_id": mid, "detail": f"ledger {row['recipient']} != Sent recipients {rcpts}"})
            if row.get("sender") and sent_from and sent_from != L.norm_addr(row["sender"]):
                res.mismatches.append({"code": "SENDER_MISMATCH", "message_id": mid, "detail": f"ledger {row['sender']} != Sent From {sent_from}"})
            if row["step"]:
                step_seen.setdefault((row["cohort"], expected_rcpt, row["step"]), set()).add(mid)
            res.bq5_events.append({"event_id": mid, "bq5_status": BQ5_MATCHED_SENT_FOLDER, "event_type": "SENT_MATCHED"})
            continue

        # Check if this Sent message resolves an initiated/ambiguous/quarantined/accepted-unledgered attempt with pre-allocated Message-ID
        candidates = attempts_by_mid.get(mid, [])
        if len(candidates) > 1:
            res.mismatches.append({"code": "DUPLICATE_ATTEMPT_MESSAGE_ID", "message_id": mid,
                                   "detail": "multiple attempts share this Message-ID"})
            continue
        att = candidates[0] if candidates else None
        if att is not None:
            aid = att["attempt_id"]
            resv = reservations.get(aid, {})
            expected_rcpt = L.norm_addr(att["recipient"])
            expected_body = resv.get("body_sha256", "")
            sender_ok = bool(sent_from and ident and resv.get("sender")) and sent_from == ident == L.norm_addr(resv["sender"])
            body_ok = bool(expected_body) and expected_body == body_hash
            subject_ok = bool(resv.get("subject")) and " ".join(str(m.get("Subject", "")).split()) == " ".join(str(resv["subject"]).split())
            identity_ok = (resv.get("attempt_id") == aid
                           and L.norm_msgid(resv.get("message_id")) == mid
                           and resv.get("cohort_id") == att.get("cohort")
                           and resv.get("business_id") == att.get("business_id")
                           and str(resv.get("step")) == str(att.get("step"))
                           and L.norm_addr(resv.get("recipient")) == expected_rcpt)
            if len(group) == 1 and set(rcpts) == {expected_rcpt} and sender_ok and body_ok and subject_ok and identity_ok:
                dt = msg_effective_dt(m)
                srow = {
                    "ts_utc": iso_utc(dt) if dt else (att.get("ts_utc") or iso_utc(now)),
                    "cohort": att["cohort"],
                    "business_id": att["business_id"],
                    "recipient": expected_rcpt,
                    "step": att["step"],
                    "message_id": f"<{mid}>",
                    "in_reply_to": L.norm_msgid(m.get("In-Reply-To")),
                    "subject": " ".join(str(m.get("Subject", "")).split()),
                    "sender": sent_from or ident,
                    "template_sha256": resv.get("template_sha256", ""),
                    "body_sha256": body_hash,
                }
                res.new_sends.append(srow)
                idx.by_mid.setdefault(mid, []).append(srow)
                if att["status"] != "reconciled_sent":
                    res.new_attempts.append({
                        "attempt_id": aid,
                        "ts_utc": iso_utc(now),
                        "cohort": att["cohort"],
                        "business_id": att["business_id"],
                        "recipient": expected_rcpt,
                        "step": att["step"],
                        "status": "reconciled_sent",
                        "message_id": f"<{mid}>",
                        "error_class": "",
                        "error_detail": "verified against Sent folder during reconciliation",
                    })
                    latest_attempts[aid] = dict(att, status="reconciled_sent", message_id=f"<{mid}>")
                res.bq5_events.append({"event_id": mid, "bq5_status": BQ5_MATCHED_SENT_FOLDER, "event_type": "SENT_MATCHED"})
                continue
            res.mismatches.append({"code": "ATTEMPT_EVIDENCE_MISMATCH", "message_id": mid,
                                   "detail": "Sent copy or reservation lacks matching identity, sender, recipients, subject, or body evidence"})
            continue

        replied_to = next((inbound_event_ids[i] for i in _ids_in(m.get("In-Reply-To")) if i in inbound_event_ids), None)
        dt = msg_effective_dt(m)
        corroborated = False
        if replied_to is not None and len(rcpts) == 1 and (not sent_from or sent_from == ident):
            inbound_addrs = {
                a for a in (
                    L.norm_addr(replied_to.get("from_addr")),
                    L.norm_addr(replied_to.get("recipient")),
                ) if a
            }
            if rcpts[0] in inbound_addrs:
                corroborated = True
        if replied_to is not None and corroborated:
            srow = {
                "ts_utc": iso_utc(dt) if dt else iso_utc(now),
                "cohort": "MANUAL",
                "business_id": replied_to["business_id"],
                "recipient": rcpts[0],
                "step": "",
                "message_id": f"<{mid}>",
                "in_reply_to": L.norm_msgid(m.get("In-Reply-To")),
                "subject": " ".join(str(m.get("Subject", "")).split()),
                "sender": sent_from or ident,
                "template_sha256": "",
                "body_sha256": body_hash,
            }
            res.new_sends.append(srow)
            ev = _event(m, mid, "MANUAL_SENT", None, "in_reply_to", None, "auto-adopted: reply to logged inbound " + L.norm_msgid(m.get("In-Reply-To")))
            ev.update(business_id=replied_to["business_id"], recipient=srow["recipient"], matched_message_id=L.norm_msgid(m.get("In-Reply-To")))
            res.new_events.append(ev)
            continue

        srow = [
            iso_utc(dt) if dt else "", "PRE", "", rcpts[0] if rcpts else "", "", f"<{mid}>",
            L.norm_msgid(m.get("In-Reply-To")), " ".join(str(m.get("Subject", "")).split()),
            sent_from or ident, "", body_hash,
        ]
        buf = io.StringIO()
        csv.writer(buf, lineterminator="").writerow(srow)
        res.mismatches.append({
            "code": "UNLEDGERED_SENT",
            "message_id": mid,
            "detail": "Sent message has no sends.csv row; adopt it (set cohort to PRE or MANUAL) by appending: " + buf.getvalue(),
        })

    for key, mids in step_seen.items():
        if len(mids) > 1:
            res.mismatches.append({
                "code": "DUPLICATE_STEP",
                "message_id": ",".join(sorted(mids)),
                "detail": f"{len(mids)} Sent messages for cohort={key[0]} recipient={key[1]} step={key[2]}",
            })

    sent_mids = set(by_mid_count) - {""}
    for r in sends:
        try:
            ts = parse_ts(r["ts_utc"])
        except ValueError:
            res.mismatches.append({"code": "LEDGER_BAD_TS", "message_id": L.norm_msgid(r["message_id"]), "detail": f"unparseable ts_utc {r['ts_utc']!r}"})
            continue
        if ts >= epoch and now - ts > LEDGER_GRACE and L.norm_msgid(r["message_id"]) not in sent_mids:
            res.mismatches.append({"code": "LEDGER_WITHOUT_SENT", "message_id": L.norm_msgid(r["message_id"]), "detail": f"ledger row for {r['recipient']} has no Sent message"})

    # Check unresolved attempts in attempts.csv (D06)
    all_sends = list(sends) + res.new_sends
    sends_mids = {L.norm_msgid(r["message_id"]) for r in all_sends if L.norm_msgid(r["message_id"])}
    for aid, att in sorted(latest_attempts.items()):
        st = att["status"]
        amid = L.norm_msgid(att.get("message_id"))
        matched_sends = [r for r in all_sends if amid and L.norm_msgid(r.get("message_id")) == amid]
        exact_send = (len(matched_sends) == 1 and len(attempts_by_mid.get(amid, [])) == 1
                      and all(str(matched_sends[0].get(k, "")) == str(att.get(k, ""))
                              for k in ("cohort", "business_id", "step"))
                      and L.norm_addr(matched_sends[0].get("recipient")) == L.norm_addr(att.get("recipient")))
        if st == "accepted":
            if not exact_send:
                res.unresolved_attempts.append(aid)
                blocking_items.append(f"UNRESOLVED_ATTEMPT:{aid}")
            continue
        if st in L.UNRESOLVED_ATTEMPT_STATUSES:
            decision = resolved_attempts.get(aid)
            if decision and decision[0] == "reconciled_rejected":
                res.new_attempts.append({
                    "attempt_id": aid,
                    "ts_utc": iso_utc(now),
                    "cohort": att["cohort"],
                    "business_id": att["business_id"],
                    "recipient": L.norm_addr(att["recipient"]),
                    "step": att["step"],
                    "status": "reconciled_rejected",
                    "message_id": att.get("message_id", ""),
                    "error_class": "OperatorTriage",
                    "error_detail": decision[1] or "triaged as not sent",
                })
                continue
            if decision and decision[0] == "reconciled_sent" and exact_send:
                res.new_attempts.append({
                    "attempt_id": aid,
                    "ts_utc": iso_utc(now),
                    "cohort": att["cohort"],
                    "business_id": att["business_id"],
                    "recipient": L.norm_addr(att["recipient"]),
                    "step": att["step"],
                    "status": "reconciled_sent",
                    "message_id": att.get("message_id", ""),
                    "error_class": "OperatorTriage",
                    "error_detail": decision[1] or "triaged as sent",
                })
                continue
            if st in ("initiated", "ambiguous"):
                res.new_attempts.append({
                    "attempt_id": aid,
                    "ts_utc": iso_utc(now),
                    "cohort": att["cohort"],
                    "business_id": att["business_id"],
                    "recipient": L.norm_addr(att["recipient"]),
                    "step": att["step"],
                    "status": "quarantined",
                    "message_id": att.get("message_id", ""),
                    "error_class": "UnresolvedAttemptQuarantine",
                    "error_detail": "no matching Sent copy verified during reconciliation",
                })
            res.unresolved_attempts.append(aid)
            blocking_items.append(f"UNRESOLVED_ATTEMPT:{aid}")

    # Inspect Trash headers if supplied (never fails on unrelated messages, flags matched outbound/replies)
    for tm in trash_msgs:
        dt = msg_effective_dt(tm)
        if dt is not None and dt < epoch:
            continue
        tmid = L.norm_msgid(tm.get("Message-ID"))
        if tmid and tmid in sends_mids and tmid not in sent_mids and tmid not in resolved:
            blocking_items.append(f"TRASH_SENT_MATCH:{tmid}")
        for ref_id in _ids_in(tm.get("In-Reply-To"), tm.get("References")):
            if ref_id in sends_mids and ref_id not in known_events and tmid not in resolved:
                blocking_items.append(f"TRASH_REPLY_HEADER:{tmid or ref_id}")

    # Fail closed on unresolved UNMATCHED_DSN, UNCLASSIFIED_DSN, AMBIGUOUS_REPLY, DSN_OTHER, folder errors, CMP-34
    for e in all_events:
        if _is_blocking_event(e, resolved):
            blocking_items.append(e["event_id"])
    for ferr in folder_errors:
        res.unavailable_gaps.append(ferr)
        blocking_items.append(f"FOLDER_UNAVAILABLE:{ferr}")
    if cmp34_status == "UNRESOLVED_BLOCKING":
        res.unavailable_gaps.append(
            "CMP-34: Historical Oct 29-Dec 9 E1_STAGE1 Batch 2 execution state is unresolved and requires reconciliation/triage."
        )
        blocking_items.append("CMP-34:E1_STAGE1_BATCH_2_UNCERTAIN")

    res.blocking = sorted(set(blocking_items))
    return res


def summarize(sends, events, resolved=frozenset()) -> list[str]:
    """Human summary lines, including L0 bounce checks."""
    lines = []
    cohorts = sorted({r["cohort"] for r in sends if r["cohort"] and r["cohort"] not in ("PRE", "MANUAL")})
    failed = {e["business_id"] for e in events if e["event_type"] == "DSN_FAILED" and e["business_id"]}
    for c in cohorts:
        t1 = {r["business_id"] for r in sends if r["cohort"] == c and r["step"] == "1"}
        f = {b for b in failed if b in t1}
        l0 = (len(f) / len(t1)) if t1 else 0.0
        s1 = "TRIGGERED" if (len(t1) >= 20 and l0 > 0.15) else "OK"
        lines.append(f"  cohort {c}: T1 sent to {len(t1)} businesses; DSN_FAILED {len(f)}; L0 {l0:.1%}; S1: {s1}")
    lines.append(f"  replies (REPLY events): {sum(1 for e in events if e['event_type'] == 'REPLY')}")
    return lines


def sender_identity() -> str:
    from dotenv import dotenv_values
    v = dotenv_values(L.APP_ROOT / ".env")
    ident = v.get("SMTP_FROM_EMAIL") or v.get("SMTP_USERNAME")
    if not ident:
        raise RuntimeError("cannot determine the outreach identity; pass --identity")
    return ident


def compute_bq6_metrics(
    sends: list[dict],
    attempts: list[dict],
    events: list[dict],
    outcomes: list[dict] = (),
    *,
    cohort: str | None = None,
    cohort_n: int | None = None,
) -> dict[str, int | float | str]:
    """BQ-6 measurable qualified response denominators aligned with qualification scorecard.

    Distinguishes SMTP acceptance from observed unbounced delivery and verified QHC outcomes.
    """
    scoped_sends = [
        r for r in sends
        if r.get("cohort") not in ("PRE", "MANUAL")
        and (cohort is None or r.get("cohort") == cohort)
    ]
    t1_businesses = {r["business_id"] for r in scoped_sends if r.get("step") == "1" and r.get("business_id")}
    accepted_businesses = {r["business_id"] for r in scoped_sends if r.get("business_id")}
    accepted_count = len({(r.get("cohort", ""), r.get("business_id", ""), str(r.get("step", ""))) for r in scoped_sends if r.get("business_id")})

    hard_bounce_biz = {
        e["business_id"] for e in events
        if e.get("event_type") == "DSN_FAILED"
        and _HARD_BOUNCE_5XX_RE.search(e.get("dsn_status") or "")
        and e.get("business_id") in accepted_businesses
    }
    unsub_biz = {
        e["business_id"] for e in events
        if e.get("event_type") == "UNSUBSCRIBE"
        and e.get("business_id") in accepted_businesses
    }
    human_reply_biz = {
        e["business_id"] for e in events
        if e.get("event_type") in ("REPLY", "NEGATIVE_REPLY", "UNSUBSCRIBE")
        and e.get("business_id") in accepted_businesses
    }
    qualified_pos_biz = {
        o["business_id"] for o in outcomes
        if o.get("business_id") in accepted_businesses
        and (o.get("tier") or "").strip().upper() in ("QHC", "QHC_POSITIVE", "POSITIVE", "TIER_1", "1")
    }

    eligible_verified = cohort_n if cohort_n is not None else len(t1_businesses)
    unbounced_delivered = max(0, len(t1_businesses) - len(hard_bounce_biz))
    return {
        "eligible_verified": eligible_verified,
        "accepted": accepted_count,
        "accepted_businesses": len(t1_businesses),
        "unbounced_delivered": unbounced_delivered,
        "human_replies": len(human_reply_biz),
        "qualified_positive_responses": len(qualified_pos_biz),
        "unsubscribes": len(unsub_biz),
        "hard_bounces": len(hard_bounce_biz),
        "delivery_note": "unbounced_delivered counts SMTP-accepted T1 businesses minus observed 5.x.x DSNs; recipient inbox placement is not established by SMTP acceptance.",
    }


def _compute_bq5_summary(all_events: list[dict], res: Result) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in res.bq5_events:
        if item.get("event_type") == "SENT_MATCHED":
            counts[BQ5_MATCHED_SENT_FOLDER] = counts.get(BQ5_MATCHED_SENT_FOLDER, 0) + 1
    for ev in all_events:
        if ev.get("event_type") == "MANUAL_SENT":
            continue
        st = map_event_to_bq5(ev)
        counts[st] = counts.get(st, 0) + 1
    return counts


def _ledger_hashes(truth: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in ("sends.csv", "attempts.csv", "events.csv", "dnc.csv", "decisions.md", "epoch.txt"):
        p = truth / name
        if p.exists():
            out[name] = L.sha256_file(p)
    return out


def _publish_failed_state(truth: Path, now: datetime, identity: str, error_detail: str) -> None:
    """Safely overwrite reconcile_state.json as FAILED/blocking without mutating CSV ledgers."""
    epoch_str = ""
    ep = truth / "epoch.txt"
    if ep.exists():
        epoch_str = ep.read_text(encoding="utf-8").strip()
    state = {
        "schema_version": 2,
        "scan_status": "FAILED",
        "complete_scan": False,
        "ts_utc": iso_utc(now),
        "epoch": epoch_str,
        "source_epoch": epoch_str,
        "account_identity": L.norm_addr(identity) if identity else "",
        "sent_checked": 0,
        "ledger_rows": 0,
        "mismatches": [],
        "blocking_quarantine": 1,
        "blocking_items": [f"SCAN_FAILED:{error_detail}"],
        "unresolved_attempts": [],
        "cmp34_status": L.detect_cmp34_status(truth),
        "new_events": 0,
        "required_folders": list(REQUIRED_FOLDERS),
        "folders_checked": [],
        "folder_errors": [error_detail],
        "trash_checked": False,
        "unavailable_evidence_gaps": [error_detail],
        "bq5_summary": {},
    }
    data = (json.dumps(state, indent=2) + "\n").encode("utf-8")
    with L.truth_lock(truth, blocking=True, timeout_seconds=10.0):
        L.atomic_publish_files(truth, {"reconcile_state.json": data})
        L.git_commit_owned(truth, ["reconcile_state.json"], f"reconcile failed {state['ts_utc']}")


def _triage_fixture_attempt(
    truth: Path,
    attempt_id: str,
    outcome: str,
    note: str = "",
    *,
    now: datetime | None = None,
) -> None:
    """Explicitly transition an unresolved attempt (reconciled_sent | reconciled_rejected) under truth_lock."""
    if outcome not in ("reconciled_sent", "reconciled_rejected"):
        raise ValueError(f"invalid triage outcome {outcome!r}")
    now = now or datetime.now(timezone.utc)
    with L.truth_lock(truth, blocking=True, timeout_seconds=10.0):
        attempts_path = truth / "attempts.csv"
        attempts = L.read_attempts(attempts_path)
        latest = L.latest_attempts_by_id(attempts)
        if attempt_id not in latest:
            raise ValueError(f"unknown attempt_id {attempt_id!r}")
        att = latest[attempt_id]
        L.validate_attempt_transition(att["status"], outcome)
        new_row = {
            "attempt_id": attempt_id,
            "ts_utc": iso_utc(now),
            "cohort": att["cohort"],
            "business_id": att["business_id"],
            "recipient": L.norm_addr(att["recipient"]),
            "step": att["step"],
            "status": outcome,
            "message_id": att.get("message_id", ""),
            "error_class": "OperatorTriage",
            "error_detail": note or f"explicit triage -> {outcome}",
        }
        updated_attempts = attempts + [new_row]
        dec_path = truth / "decisions.md"
        dec_text = dec_path.read_text(encoding="utf-8") if dec_path.exists() else "# Decisions\n"
        if dec_text and not dec_text.endswith("\n"):
            dec_text += "\n"
        dec_text += f"RESOLVED_ATTEMPT: {attempt_id} {outcome} {note or 'operator-triaged'}\n"
        L.atomic_publish_files(truth, {
            "attempts.csv": L.render_csv_bytes(L.ATTEMPTS_COLS, updated_attempts),
            "decisions.md": dec_text.encode("utf-8"),
        })
        L.git_commit_owned(truth, ["attempts.csv", "decisions.md"], f"triage attempt {attempt_id}: {outcome}")


def main(argv=None, source=None, truth=None, now=None, identity=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="write nothing, commit nothing")
    ap.add_argument("--identity", help="outreach sender address (default: SMTP_FROM_EMAIL in .env)")
    ap.add_argument("--include-trash", action="store_true", default=None, help="also inspect [Gmail]/Trash headers")
    ap.add_argument("--no-trash", action="store_true", help="skip [Gmail]/Trash header inspection")
    ap.add_argument("--triage-attempt", help="attempt_id to resolve explicitly")
    ap.add_argument("--outcome", choices=("reconciled_sent", "reconciled_rejected"), help="triage outcome")
    ap.add_argument("--note", default="", help="triage note")
    args = ap.parse_args(argv)

    if args.dry_run and (args.triage_attempt or args.outcome or args.note):
        ap.error("--dry-run cannot be combined with triage")
    if args.no_trash and args.include_trash:
        ap.error("--no-trash cannot be combined with --include-trash")
    if source is None or truth is None:
        print("Legacy reconciliation is quarantined; use SQLite inspect, review and apply", file=sys.stderr)
        return 2
    truth = Path(truth)
    now = now or datetime.now(timezone.utc)

    if args.triage_attempt:
        if not args.outcome:
            ap.error("--triage-attempt requires --outcome")
        _triage_fixture_attempt(truth, args.triage_attempt, args.outcome, args.note, now=now)
        print(f"triaged {args.triage_attempt} -> {args.outcome}")
        return 0

    try:
        epoch = parse_ts((truth / "epoch.txt").read_text(encoding="utf-8").strip())
        identity = identity or args.identity or sender_identity()
    except Exception as e:
        if not args.dry_run and truth.exists():
            try:
                _publish_failed_state(truth, now, identity or "", f"pre-scan setup error: {type(e).__name__}: {e}")
            except Exception:
                pass
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 2

    include_trash = (
        False if args.no_trash
        else (True if args.include_trash else (source is None))
    )

    sent_msgs: list[Message] = []
    inbound: list[Message] = []
    trash_msgs: list[Message] = []
    folder_errors: list[str] = []
    folders_checked: list[str] = []
    trash_checked = False

    # Step 1: Read-only IMAP scan WITHOUT holding truth_lock across network I/O
    try:
        src = source
    except Exception as e:
        err_msg = f"IMAP connection/login failed: {type(e).__name__}: {e}"
        if not args.dry_run:
            _publish_failed_state(truth, now, identity, err_msg)
        print(f"ERROR: {err_msg}", file=sys.stderr)
        return 1

    try:
        since = ("SINCE", imap_since(epoch))
        try:
            sent_msgs = src.fetch_messages(SENT_FOLDER, since)
            folders_checked.append(SENT_FOLDER)
        except Exception as e:
            folder_errors.append(f"{SENT_FOLDER}: {e}")

        for folder in INBOUND_FOLDERS:
            try:
                msgs = src.fetch_messages(folder, since)
                inbound.extend(msgs)
                folders_checked.append(folder)
            except Exception as e:
                folder_errors.append(f"{folder}: {e}")

        if include_trash:
            try:
                trash_msgs = src.fetch_messages(
                    TRASH_FOLDER,
                    since,
                    header_fields=("FROM", "TO", "SUBJECT", "DATE", "MESSAGE-ID", "IN-REPLY-TO", "REFERENCES"),
                )
                folders_checked.append(TRASH_FOLDER)
                trash_checked = True
            except Exception as e:
                folder_errors.append(f"{TRASH_FOLDER}: {e}")
    finally:
        if source is None:
            src.close()

    epistemic_notes = [
        "Messages purged from Gmail Trash/Spam >30 days ago cannot be recovered.",
        "Replies potentially dropped by external forwarding before reaching Gmail cannot be observed via IMAP.",
    ]
    if not trash_checked:
        epistemic_notes.append("[Gmail]/Trash headers were not inspected in this scan.")

    def _compute_for_snapshot():
        sends = L.read_rows(truth / "sends.csv")
        events = L.read_rows(truth / "events.csv")
        attempts_path = truth / "attempts.csv"
        attempts = L.read_attempts(attempts_path) if attempts_path.exists() else []
        dnc_path = truth / "dnc.csv"
        dnc_rows = L.load_dnc(truth) if dnc_path.exists() else []
        resolved = L.resolved_event_ids(truth)
        resolved_att = L.resolved_attempt_decisions(truth)
        reservations = L.load_reservations(truth)
        cmp34_status = L.detect_cmp34_status(truth)

        res = reconcile(
            sends,
            events,
            sent_msgs,
            inbound,
            epoch,
            identity,
            now,
            resolved=resolved,
            dnc_rows=dnc_rows,
            folder_errors=folder_errors,
            attempts=attempts,
            reservations=reservations,
            resolved_attempts=resolved_att,
            cmp34_status=cmp34_status,
            trash_msgs=trash_msgs,
        )
        res.folders_checked = folders_checked
        return sends, events, attempts, dnc_rows, resolved, res, cmp34_status

    if args.dry_run:
        sends, events, attempts, dnc_rows, resolved, res, cmp34_status = _compute_for_snapshot()
        gaps = list(res.unavailable_gaps) + epistemic_notes
        bq5_counts = _compute_bq5_summary(events + res.new_events, res)
        _print_summary(epoch, folders_checked, sends, res, events, resolved)
        print("DRY RUN: nothing written")
        ok = not res.mismatches and not res.blocking and not folder_errors
        return 0 if ok else 1

    # Step 2: Acquire canonical truth_lock, re-read ledgers, validate, and publish atomically
    with L.truth_lock(truth, blocking=True, timeout_seconds=10.0):
        try:
            sends, events, attempts, dnc_rows, resolved, res, cmp34_status = _compute_for_snapshot()
            dnc_path = truth / "dnc.csv"
            if res.new_dnc and not dnc_path.exists():
                print(f"ERROR: {len(res.new_dnc)} suppressions due but {dnc_path.name} missing; nothing written")
                return 2

            files_to_publish: dict[str, bytes] = {}
            owned_paths = [p for p in ("sends.csv", "events.csv", "reconcile_state.json") if (truth / p).exists()]

            if res.new_dnc:
                files_to_publish["dnc.csv"] = L.render_csv_bytes(L.DNC_COLS, dnc_rows + res.new_dnc)
                owned_paths.append("dnc.csv")
            if res.new_sends:
                files_to_publish["sends.csv"] = L.render_csv_bytes(L.SENDS_COLS, sends + res.new_sends)
                if "sends.csv" not in owned_paths:
                    owned_paths.append("sends.csv")
            if res.new_events:
                files_to_publish["events.csv"] = L.render_csv_bytes(L.EVENTS_COLS, events + res.new_events)
                if "events.csv" not in owned_paths:
                    owned_paths.append("events.csv")
            if res.new_attempts and (truth / "attempts.csv").exists():
                updated_attempts = attempts + res.new_attempts
                L.latest_attempts_by_id(updated_attempts)
                files_to_publish["attempts.csv"] = L.render_csv_bytes(L.ATTEMPTS_COLS, updated_attempts)
                owned_paths.append("attempts.csv")

            # Build provisional hashes from current + pending files
            base_hashes = _ledger_hashes(truth)
            for rel, content in files_to_publish.items():
                base_hashes[rel] = hashlib.sha256(content).hexdigest()

            gaps = list(res.unavailable_gaps) + epistemic_notes
            bq5_counts = _compute_bq5_summary(events + res.new_events, res)
            outcomes_path = truth / "outcomes.csv"
            outcomes_rows = L.read_rows(outcomes_path) if outcomes_path.exists() else []
            bq6_summary = compute_bq6_metrics(sends + res.new_sends, attempts + res.new_attempts, events + res.new_events, outcomes_rows)
            complete_scan = (not folder_errors) and set(REQUIRED_FOLDERS).issubset(set(folders_checked))
            ok = not res.mismatches and not res.blocking and complete_scan

            state = {
                "schema_version": 2,
                "scan_status": "OK" if complete_scan else "INCOMPLETE",
                "complete_scan": complete_scan,
                "ts_utc": iso_utc(now),
                "epoch": iso_utc(epoch),
                "source_epoch": iso_utc(epoch),
                "account_identity": L.norm_addr(identity),
                "sent_checked": res.sent_checked,
                "ledger_rows": len(sends) + len(res.new_sends),
                "mismatches": res.mismatches,
                "blocking_quarantine": len(res.blocking),
                "blocking_items": res.blocking,
                "unresolved_attempts": res.unresolved_attempts,
                "cmp34_status": cmp34_status,
                "new_events": len(res.new_events),
                "required_folders": list(REQUIRED_FOLDERS),
                "folders_checked": folders_checked,
                "folder_errors": folder_errors,
                "trash_checked": trash_checked,
                "unavailable_evidence_gaps": gaps,
                "bq5_summary": bq5_counts,
                "bq6_summary": bq6_summary,
                "ledger_snapshot_hashes": base_hashes,
            }
            files_to_publish["reconcile_state.json"] = (json.dumps(state, indent=2) + "\n").encode("utf-8")

            L.atomic_publish_files(truth, files_to_publish)
            L.git_commit_owned(
                truth,
                owned_paths,
                f"reconcile {state['ts_utc']}: {len(res.new_events)} events, {len(res.mismatches)} mismatches",
            )
        except Exception as e:
            _publish_failed_state_unlocked(truth, now, identity, f"publication error: {type(e).__name__}: {e}")
            raise

    _print_summary(epoch, folders_checked, sends, res, events, resolved)
    return 0 if ok else 1


def _publish_failed_state_unlocked(truth: Path, now: datetime, identity: str, error_detail: str) -> None:
    epoch_str = ""
    ep = truth / "epoch.txt"
    if ep.exists():
        epoch_str = ep.read_text(encoding="utf-8").strip()
    state = {
        "schema_version": 2,
        "scan_status": "FAILED",
        "complete_scan": False,
        "ts_utc": iso_utc(now),
        "epoch": epoch_str,
        "source_epoch": epoch_str,
        "account_identity": L.norm_addr(identity) if identity else "",
        "sent_checked": 0,
        "ledger_rows": 0,
        "mismatches": [],
        "blocking_quarantine": 1,
        "blocking_items": [f"SCAN_FAILED:{error_detail}"],
        "unresolved_attempts": [],
        "cmp34_status": L.detect_cmp34_status(truth),
        "new_events": 0,
        "required_folders": list(REQUIRED_FOLDERS),
        "folders_checked": [],
        "folder_errors": [error_detail],
        "trash_checked": False,
        "unavailable_evidence_gaps": [error_detail],
        "bq5_summary": {},
    }
    L.atomic_publish_files(truth, {"reconcile_state.json": (json.dumps(state, indent=2) + "\n").encode("utf-8")})


def _print_summary(epoch, folders_checked, sends, res, events, resolved):
    print(f"epoch: {iso_utc(epoch)}")
    print(f"folders checked (read-only EXAMINE + BODY.PEEK[]): {folders_checked}")
    print(f"Sent items since epoch: {res.sent_checked}")
    print(f"ledger rows: {len(sends)}")
    print(f"new events: {len(res.new_events)}  (auto-adopted manual sends: {len(res.new_sends)})")
    print(f"mismatches: {len(res.mismatches)}")
    for mm in res.mismatches:
        print(f"  MISMATCH {mm['code']} {mm['message_id']}: {mm['detail']}")
    print(f"blocking quarantine: {len(res.blocking)}")
    for eid in res.blocking:
        print(f"  BLOCKING {eid}")
    print(f"suppressions to add to dnc.csv: {len(res.new_dnc)}")
    for line in summarize(sends + res.new_sends, events + res.new_events, resolved):
        print(line)


if __name__ == "__main__":
    sys.exit(main())
