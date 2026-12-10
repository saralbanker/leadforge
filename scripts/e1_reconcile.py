#!/usr/bin/env python3
"""Reconcile the E-1 truth repo against Gmail (protocol read-only: EXAMINE + BODY.PEEK[]).

Step A  Sent mail since epoch must match sends.csv one-to-one (integrity invariant).
Step B  Inbound mail since epoch across INBOX, [Gmail]/Spam, and [Gmail]/All Mail
        (catching archived replies/DSNs) is classified into events.csv and BQ-5 states.
        UNSUBSCRIBE, NEGATIVE_REPLY, and 5.x.x HARD_BOUNCE_5XX auto-persist to dnc.csv.
        AMBIGUOUS_REPLY, UNMATCHED_DSN, and unreachable folders increment blocking_quarantine.
Step C  reconcile_state.json is written with explicit `unavailable_evidence_gaps`
        (epistemic honesty; never claims 100% historical recovery).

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
INBOUND_FOLDERS = ("INBOX", "[Gmail]/Spam", ALL_MAIL_FOLDER)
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


def imap_since(dt: datetime) -> str:
    d = (dt - timedelta(days=1)).astimezone(timezone.utc)
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"


@dataclass
class Result:
    new_events: list = field(default_factory=list)
    new_sends: list = field(default_factory=list)
    mismatches: list = field(default_factory=list)
    blocking: list = field(default_factory=list)   # unresolved UNMATCHED_DSN / AMBIGUOUS_REPLY / folder errors
    unmatched: list = field(default_factory=list)  # non-blocking UNMATCHED events
    new_dnc: list = field(default_factory=list)    # durable DNC rows (UNSUBSCRIBE / NEGATIVE_REPLY / HARD_BOUNCE_5XX)
    bq5_events: list = field(default_factory=list) # BQ-5 classification records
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
    def __init__(self, sends):
        self.by_mid, self.by_rcpt, self.by_domain = {}, {}, {}
        for r in sends:
            self.by_mid[L.norm_msgid(r["message_id"])] = r
            addr = L.norm_addr(r["recipient"])
            self.by_rcpt[addr] = r
            d = L.addr_domain(addr)
            if d and not L.is_freemail(d):
                self.by_domain[d] = r


def _event(m, event_id, etype, row=None, matched_by="", dsn=None, note=""):
    dt = msg_dt(m)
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


def classify_inbound(m: Message, idx: _Index):
    """Return (event_type, sends_row_or_None, matched_by, dsn_or_None, note) for one inbound message."""
    if _is_dsn(m):
        dsn = L.parse_dsn(m) or {"action": "", "status": "", "recipients": [], "original_msgids": []}
        etype = {"failed": "DSN_FAILED", "delayed": "DSN_DELAYED"}.get(dsn["action"], "DSN_OTHER")
        for mid in dsn["original_msgids"]:
            if mid in idx.by_mid:
                return etype, idx.by_mid[mid], "dsn_original_message_id", dsn, ""
        return "UNMATCHED_DSN", None, "", dsn, "original Message-ID not in sends.csv: " + ",".join(dsn["original_msgids"])

    row, how = None, ""
    for mid in _ids_in(m.get("In-Reply-To"), m.get("References")):
        if mid in idx.by_mid:
            row, how = idx.by_mid[mid], "header"
            break
    if row is None:
        sender = L.norm_addr(m.get("From"))
        if sender in idx.by_rcpt:
            row, how = idx.by_rcpt[sender], "address"
        else:
            d = L.addr_domain(sender)
            if d and not L.is_freemail(d) and d in idx.by_domain:
                row, how = idx.by_domain[d], "domain"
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
        return BQ5_REPLY_NEUTRAL
    if et == "DSN_FAILED":
        if _HARD_BOUNCE_5XX_RE.search(dsn_status):
            return BQ5_HARD_BOUNCE_5XX
        if _SOFT_BOUNCE_4XX_RE.search(dsn_status):
            return BQ5_SOFT_BOUNCE_4XX
        return BQ5_HARD_BOUNCE_5XX
    if et == "DSN_DELAYED":
        return BQ5_SOFT_BOUNCE_4XX
    if et in ("AMBIGUOUS_REPLY", "UNMATCHED_DSN", "DSN_OTHER"):
        return BQ5_UNCLASSIFIED_QUARANTINE
    if et == "AUTO_REPLY":
        return BQ5_REPLY_NEUTRAL
    return BQ5_UNCLASSIFIED_QUARANTINE


def suppression_rows(verdict: C.Verdict, m: Message, row, event_id: str, ts: str, have) -> list[dict]:
    """Generate durable dnc.csv rows for UNSUBSCRIBE / NEGATIVE_REPLY."""
    reason = _DNC_REASON.get(verdict.category)
    if not reason:
        return []
    sender = L.norm_addr(m.get("From"))
    contacted = L.norm_addr(row["recipient"]) if row else ""
    targets = [("email", a) for a in (contacted, sender) if a]
    domain = L.addr_domain(contacted or sender)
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
    """Persist permanent 5.x.x hard bounces (e.g., 5.7.1) to dnc.csv without inferring DMARC."""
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


def _event_id(m: Message) -> str:
    mid = L.norm_msgid(m.get("Message-ID"))
    if mid:
        return mid
    key = "|".join(str(m.get(h, "")) for h in ("From", "Date", "Subject"))
    return "noid-" + hashlib.sha256(key.encode()).hexdigest()[:16]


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
) -> Result:
    res = Result()
    idx = _Index(sends)
    dnc_rows = list(dnc_rows)
    added: list[dict] = []

    def have(kind, value, reason):
        return L.dnc_has_reason(dnc_rows + added, kind, value, reason)

    known_events = {L.norm_msgid(e["event_id"]) for e in events}
    all_events = list(events)
    ident = L.norm_addr(identity)

    # --- Step B: inbound (deduplicated across INBOX, Spam, All Mail) ------------------------
    seen_inbound_ids: set[str] = set()
    for m in inbound_msgs:
        dt = msg_dt(m)
        if dt is not None and dt < epoch:
            continue
        if L.norm_addr(m.get("From")) == ident:
            continue
        eid = _event_id(m)
        if eid in seen_inbound_ids:
            continue
        seen_inbound_ids.add(eid)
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
        if etype == "UNMATCHED_DSN" and dsn and dsn["recipients"]:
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
            # Note: never infer DMARC causation from 5.7.1; record exact unattributed DSN status
            brows = dsn_bounce_suppression_rows(ev, dsn, have)
            res.new_dnc.extend(brows)
            added.extend(brows)
        if etype == "UNMATCHED":
            res.unmatched.append(ev)

    # --- Step A: Sent <-> sends.csv ---------------------------------------------------------
    sent = [m for m in sent_msgs if (msg_dt(m) is None or msg_dt(m) >= epoch)]
    res.sent_checked = len(sent)
    by_mid_count: dict[str, list[Message]] = {}
    for m in sent:
        by_mid_count.setdefault(L.norm_msgid(m.get("Message-ID")), []).append(m)
    inbound_event_ids = {L.norm_msgid(e["event_id"]): e for e in all_events if e["event_type"] != "MANUAL_SENT"}
    step_seen: dict[tuple[str, str, str], set[str]] = {}

    for mid, group in by_mid_count.items():
        if len(group) > 1:
            res.mismatches.append({"code": "DUPLICATE_MESSAGE_ID", "message_id": mid, "detail": f"{len(group)} Sent messages share this Message-ID"})
        m = group[0]
        body_hash = L.body_sha256(L.text_body(m))
        rcpts = L.all_recipients(m, ("to",))
        row = idx.by_mid.get(mid)
        if row is not None:
            if row["body_sha256"] != body_hash:
                res.mismatches.append({"code": "BODY_HASH_MISMATCH", "message_id": mid, "detail": f"ledger {row['body_sha256'][:12]} != sent {body_hash[:12]}"})
            if L.norm_addr(row["recipient"]) not in rcpts:
                res.mismatches.append({"code": "RECIPIENT_MISMATCH", "message_id": mid, "detail": f"ledger {row['recipient']} not in Sent To {rcpts}"})
            if row["step"]:
                step_seen.setdefault((row["cohort"], L.norm_addr(row["recipient"]), row["step"]), set()).add(mid)
            res.bq5_events.append({"event_id": mid, "bq5_status": BQ5_MATCHED_SENT_FOLDER, "event_type": "SENT_MATCHED"})
            continue

        replied_to = next((inbound_event_ids[i] for i in _ids_in(m.get("In-Reply-To")) if i in inbound_event_ids), None)
        dt = msg_dt(m)
        if replied_to is not None:
            srow = {
                "ts_utc": iso_utc(dt) if dt else iso_utc(now),
                "cohort": "MANUAL",
                "business_id": replied_to["business_id"],
                "recipient": rcpts[0] if rcpts else "",
                "step": "",
                "message_id": f"<{mid}>",
                "in_reply_to": L.norm_msgid(m.get("In-Reply-To")),
                "subject": " ".join(str(m.get("Subject", "")).split()),
                "sender": L.norm_addr(m.get("From")),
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
            L.norm_addr(m.get("From")), "", body_hash,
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

    sent_mids = set(by_mid_count)
    for r in sends:
        try:
            ts = parse_ts(r["ts_utc"])
        except ValueError:
            res.mismatches.append({"code": "LEDGER_BAD_TS", "message_id": L.norm_msgid(r["message_id"]), "detail": f"unparseable ts_utc {r['ts_utc']!r}"})
            continue
        if ts >= epoch and now - ts > LEDGER_GRACE and L.norm_msgid(r["message_id"]) not in sent_mids:
            res.mismatches.append({"code": "LEDGER_WITHOUT_SENT", "message_id": L.norm_msgid(r["message_id"]), "detail": f"ledger row for {r['recipient']} has no Sent message"})

    # Fail closed on unresolved UNMATCHED_DSN, AMBIGUOUS_REPLY, or folder unavailability
    blocking_items = [
        e["event_id"] for e in all_events
        if e["event_type"] in ("UNMATCHED_DSN", "AMBIGUOUS_REPLY")
        and L.norm_msgid(e["event_id"]) not in resolved
    ]
    for ferr in folder_errors:
        res.unavailable_gaps.append(ferr)
        blocking_items.append(f"FOLDER_UNAVAILABLE:{ferr}")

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


def main(argv=None, source=None, truth=None, now=None, identity=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="write nothing, commit nothing")
    ap.add_argument("--identity", help="outreach sender address (default: SMTP_FROM_EMAIL in .env)")
    args = ap.parse_args(argv)

    truth = Path(truth) if truth else L.truth_dir()
    now = now or datetime.now(timezone.utc)
    epoch = parse_ts((truth / "epoch.txt").read_text(encoding="utf-8").strip())
    identity = identity or args.identity or sender_identity()
    sends = L.read_rows(truth / "sends.csv")
    events = L.read_rows(truth / "events.csv")
    dnc_path = truth / "dnc.csv"
    dnc_rows = L.load_dnc(truth) if dnc_path.exists() else []
    resolved = L.resolved_event_ids(truth)

    src = source or L.ImapSource()
    sent_msgs = []
    inbound = []
    folder_errors: list[str] = []
    folders_checked: list[str] = []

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
    finally:
        if source is None:
            src.close()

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
    )
    res.folders_checked = folders_checked

    # Explicit epistemic gap notes (never claim 100% historical mailbox recovery)
    epistemic_notes = [
        "Messages purged from Gmail Trash/Spam >30 days ago cannot be recovered.",
        "Replies potentially dropped by external forwarding before reaching Gmail cannot be observed via IMAP.",
    ]
    gaps = list(res.unavailable_gaps) + epistemic_notes

    bq5_counts: dict[str, int] = {}
    for item in res.bq5_events:
        st = item["bq5_status"]
        bq5_counts[st] = bq5_counts.get(st, 0) + 1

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

    state = {
        "ts_utc": iso_utc(now),
        "epoch": iso_utc(epoch),
        "sent_checked": res.sent_checked,
        "ledger_rows": len(sends) + len(res.new_sends),
        "mismatches": res.mismatches,
        "blocking_quarantine": len(res.blocking),
        "new_events": len(res.new_events),
        "folders_checked": folders_checked,
        "unavailable_evidence_gaps": gaps,
        "bq5_summary": bq5_counts,
    }
    ok = not res.mismatches and not res.blocking and not folder_errors
    if args.dry_run:
        print("DRY RUN: nothing written")
        return 0 if ok else 1

    if res.new_dnc and not dnc_path.exists():
        print(f"ERROR: {len(res.new_dnc)} suppressions due but {dnc_path.name} missing; nothing written")
        return 2
    for d in res.new_dnc:
        L.append_row(dnc_path, L.DNC_COLS, d)
    for srow in res.new_sends:
        L.append_row(truth / "sends.csv", L.SENDS_COLS, srow)
    for ev in res.new_events:
        L.append_row(truth / "events.csv", L.EVENTS_COLS, ev)
    (truth / "reconcile_state.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    L.git(truth, "add", "sends.csv", "events.csv", "reconcile_state.json", *(["dnc.csv"] if res.new_dnc else []))
    L.git(truth, "commit", "-q", "-m", f"reconcile {state['ts_utc']}: {len(res.new_events)} events, {len(res.mismatches)} mismatches")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
