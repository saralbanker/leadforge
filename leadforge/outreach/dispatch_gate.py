"""Authoritative V2 dispatch gate & transmission boundary verification.

Derives every dispatch decision directly from the operational truth repository on disk.
Never trusts caller-supplied authorization booleans.
"""

from __future__ import annotations

import csv
import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import e1_lib as L  # noqa: E402


class DispatchGateError(RuntimeError):
    """Raised when the authoritative dispatch gate refuses transmission."""


def cohort_paths(cohort: str) -> dict[Any, str]:
    return {
        "md": f"cohorts/{cohort}.md",
        "list": f"cohorts/{cohort}.list.csv",
        1: f"templates/{cohort}_T1.txt",
        2: f"templates/{cohort}_T2.txt",
        3: f"templates/{cohort}_T3.txt",
    }


def load_immutable_cohort_assets(truth: Path, cohort: str) -> tuple[dict, list[dict[str, str]], dict[int, str], dict[int, str], list[str]]:
    """Read cohort freeze, list CSV, and templates once as immutable bytes and verify hashes on the same bytes."""
    paths = cohort_paths(cohort)
    errors: list[str] = []
    raw_bytes: dict[Any, bytes] = {}
    for k, rel in paths.items():
        p = truth / rel
        if not p.exists():
            errors.append(f"[1] missing cohort file: {rel}")
            return {}, [], {}, {}, errors
        raw_bytes[k] = p.read_bytes()

    fz = L.parse_freeze_bytes(raw_bytes["md"], paths["md"])
    if fz["cohort"] != cohort:
        errors.append(f"[2] freeze block says cohort {fz['cohort']!r}, not {cohort!r}")

    sha_map = {
        "list_sha256": L.hashlib.sha256(raw_bytes["list"]).hexdigest(),
        "t1_sha256": L.hashlib.sha256(raw_bytes[1]).hexdigest(),
        "t2_sha256": L.hashlib.sha256(raw_bytes[2]).hexdigest(),
        "t3_sha256": L.hashlib.sha256(raw_bytes[3]).hexdigest(),
    }
    for key, rel in (("list_sha256", paths["list"]), ("t1_sha256", paths[1]), ("t2_sha256", paths[2]), ("t3_sha256", paths[3])):
        if sha_map[key] != fz[key]:
            errors.append(f"[2] sha256 mismatch for {rel}: file {sha_map[key][:12]}… != frozen {fz[key][:12]}…")

    rows = list(csv.DictReader(io.StringIO(raw_bytes["list"].decode("utf-8"))))
    if len(rows) != fz["n"]:
        errors.append(f"[3] list has {len(rows)} rows, freeze says n={fz['n']}")

    templates = {s: raw_bytes[s].decode("utf-8") for s in (1, 2, 3)}
    if not templates[1].startswith("Subject:"):
        errors.append(f"[2] {paths[1]} must start with a 'Subject:' line")
    for s in (2, 3):
        if templates[s].startswith("Subject:"):
            errors.append(f"[2] {paths[s]} must not have a Subject line (T2/T3 use 'Re: ' + T1 subject)")
    template_hashes = {s: sha_map[f"t{s}_sha256"] for s in (1, 2, 3)}
    return fz, rows, templates, template_hashes, errors


def check_reconcile_state(
    truth: Path,
    fz: dict,
    now: datetime,
    *,
    active_auth: dict[str, Any] | None = None,
    reservations: dict[str, dict[str, Any]] | None = None,
    sends: list[dict[str, str]] | None = None,
) -> list[str]:
    """Validate reconcile_state.json freshness, completeness, CMP-34 status, and un-reconciled sends."""
    try:
        st = json.loads((truth / "reconcile_state.json").read_text(encoding="utf-8"))
        ts = datetime.strptime(st["ts_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return ["[5] reconcile_state.json missing or unreadable: run e1_reconcile.py"]

    errs: list[str] = []
    if (truth / L.TRANSACTION_MARKER).exists():
        errs.append("[5] unfinished truth publication requires recovery")
    age = now.astimezone(timezone.utc) - ts
    if age < -timedelta(minutes=5):
        errs.append("[5] reconcile_state.json is dated in the future (clock problem?)")
    if age > timedelta(hours=fz["max_reconcile_age_hours"]):
        errs.append(f"[5] reconcile is stale ({age} old; max {fz['max_reconcile_age_hours']} h)")
    if st.get("mismatches") != []:
        errs.append(f"[5] reconcile reports {len(st.get('mismatches') or [])} mismatch(es)")
    if st.get("blocking_quarantine") != 0:
        errs.append(f"[5] reconcile reports blocking_quarantine={st.get('blocking_quarantine')}")
    if "complete_scan" in st and not st["complete_scan"]:
        errs.append("[5] reconcile_state.json indicates incomplete mailbox scan")
    if "scan_status" in st and st["scan_status"] != "OK":
        errs.append(f"[5] reconcile scan_status={st['scan_status']!r} is not OK")
    if st.get("cmp34_status") == "UNRESOLVED_BLOCKING" or L.detect_cmp34_status(truth) == "UNRESOLVED_BLOCKING":
        errs.append("[5] CMP-34 historical Batch 2 execution remains unresolved")
    if st.get("required_folders"):
        checked = set(st.get("folders_checked") or [])
        missing_folders = [f for f in st["required_folders"] if f not in checked]
        if missing_folders:
            errs.append(f"[5] reconcile missing required folders: {missing_folders}")
    epoch_path = truth / "epoch.txt"
    if epoch_path.exists() and st.get("epoch"):
        if epoch_path.read_text(encoding="utf-8").strip() != str(st["epoch"]).strip():
            errs.append("[5] reconcile_state.json epoch does not match epoch.txt")
    if st.get("account_identity") and L.norm_addr(st["account_identity"]) != L.norm_addr(fz["sender"]):
        errs.append(f"[5] reconcile account_identity {st['account_identity']!r} != cohort sender {fz['sender']!r}")

    all_sends = L.read_rows(truth / "sends.csv") if sends is None else sends
    resv = L.load_reservations(truth) if reservations is None else reservations
    allowed_mids: set[str] = set()
    if active_auth is not None:
        lid = active_auth.get("launch_id")
        bid = active_auth.get("batch_id")
        for r in resv.values():
            if r.get("launch_id") == lid and r.get("batch_id") == bid and r.get("message_id"):
                allowed_mids.add(L.norm_msgid(r["message_id"]))

    newer = [
        r for r in all_sends
        if r["ts_utc"] > st["ts_utc"]
        and (active_auth is None or L.norm_msgid(r.get("message_id")) not in allowed_mids)
    ]
    if newer:
        errs.append(f"[5] {len(newer)} send(s) in sends.csv are newer than the last reconcile: run e1_reconcile.py")
    return errs


def unresolved_attempt_keys(attempts: list[dict[str, str]], sends: list[dict[str, str]]) -> tuple[set[str], set[str], set[tuple[str, str, str, str]]]:
    """Return (unresolved_addrs, unresolved_businesses, locked_attempt_keys)."""
    latest_attempt = L.latest_attempts_by_id(attempts) if attempts else {}
    resolved_acceptances = {
        (r["cohort"], r["business_id"], str(r["step"]), L.norm_addr(r["recipient"]))
        for r in sends
    }
    resolved_mids = {L.norm_msgid(r["message_id"]) for r in sends if L.norm_msgid(r["message_id"])}
    locked_attempts = [
        r for r in latest_attempt.values()
        if r["status"] in L.UNRESOLVED_ATTEMPT_STATUSES
        or (
            r["status"] == "accepted"
            and (r["cohort"], r["business_id"], str(r["step"]), L.norm_addr(r["recipient"])) not in resolved_acceptances
            and L.norm_msgid(r.get("message_id")) not in resolved_mids
        )
    ]
    unresolved_addrs = {L.norm_addr(r["recipient"]) for r in locked_attempts}
    unresolved_biz = {r["business_id"] for r in locked_attempts}
    locked_keys = {
        (r["cohort"], str(r["step"]), r["business_id"], L.norm_addr(r["recipient"]))
        for r in locked_attempts
    }
    return unresolved_addrs, unresolved_biz, locked_keys


def _ist_date(ts: str, tz: ZoneInfo):
    return L.parse_utc_ts(ts).astimezone(tz).date()


def cumulative_batch_count(
    attempts: list[dict[str, str]],
    sends: list[dict[str, str]],
    reservations: dict[str, dict[str, Any]],
    *,
    cohort_id: str,
    launch_id: str,
    batch_id: str,
    issued_at_utc: str,
) -> int:
    """Count cumulative attempts/sends consuming capacity for (cohort_id, batch_id) across invocations."""
    latest = L.latest_attempts_by_id(attempts) if attempts else {}
    counted_mids: set[str] = set()
    counted_keys: set[tuple[str, str, str, str]] = set()
    count = 0

    for aid, resv in reservations.items():
        if resv.get("cohort_id") != cohort_id:
            continue
        if resv.get("batch_id") != batch_id and resv.get("launch_id") != launch_id:
            continue
        att = latest.get(aid)
        if att is not None and att["status"] in ("failed", "reconciled_rejected"):
            continue
        count += 1
        mid = L.norm_msgid(resv.get("message_id"))
        if mid:
            counted_mids.add(mid)
        counted_keys.add((cohort_id, str(resv.get("business_id", "")), str(resv.get("step", "")), L.norm_addr(resv.get("recipient", ""))))

    # Fallback: count legacy sends without reservations issued under this launch window
    issued_dt = L.parse_utc_ts(issued_at_utc)
    for s in sends:
        if s.get("cohort") != cohort_id:
            continue
        if L.parse_utc_ts(s["ts_utc"]) < issued_dt:
            continue
        mid = L.norm_msgid(s.get("message_id"))
        key = (s["cohort"], s["business_id"], str(s["step"]), L.norm_addr(s["recipient"]))
        if (mid and mid in counted_mids) or key in counted_keys:
            continue
        count += 1
    return count


def cumulative_daily_counts_ist(
    attempts: list[dict[str, str]],
    sends: list[dict[str, str]],
    *,
    now: datetime,
    cohort_id: str,
) -> tuple[int, int]:
    """Return (cohort_all_today, e1_t1_today) in Asia/Kolkata across restarts, including ambiguous/initiated attempts."""
    tz = ZoneInfo("Asia/Kolkata")
    today = now.astimezone(tz).date()
    latest = L.latest_attempts_by_id(attempts) if attempts else {}

    cohort_attempt_mids: set[str] = set()
    cohort_attempt_keys: set[tuple[str, str, str, str]] = set()
    cohort_all_today = 0

    t1_attempt_ids_by_key: dict[tuple[str, str], set[str]] = {}
    for aid, att in latest.items():
        if att["status"] in ("failed", "reconciled_rejected"):
            continue
        if _ist_date(att["ts_utc"], tz) != today:
            continue
        if att["cohort"] == cohort_id:
            cohort_all_today += 1
            mid = L.norm_msgid(att.get("message_id"))
            if mid:
                cohort_attempt_mids.add(mid)
            cohort_attempt_keys.add((att["cohort"], att["business_id"], str(att["step"]), L.norm_addr(att["recipient"])))
        if att["step"] == "1" and not att["cohort"].startswith("E0"):
            t1_attempt_ids_by_key.setdefault((att["cohort"], L.norm_addr(att["recipient"])), set()).add(aid)

    legacy_t1_send_counts: dict[tuple[str, str], int] = {}
    for s in sends:
        if _ist_date(s["ts_utc"], tz) != today:
            continue
        if s["cohort"] == cohort_id and s["step"] in ("1", "2", "3"):
            mid = L.norm_msgid(s.get("message_id"))
            key = (s["cohort"], s["business_id"], str(s["step"]), L.norm_addr(s["recipient"]))
            if not ((mid and mid in cohort_attempt_mids) or key in cohort_attempt_keys):
                cohort_all_today += 1
        if s["step"] == "1" and not s["cohort"].startswith("E0"):
            k = (s["cohort"], L.norm_addr(s["recipient"]))
            legacy_t1_send_counts[k] = legacy_t1_send_counts.get(k, 0) + 1

    legacy_t1_unmatched = sum(
        max(0, count - len(t1_attempt_ids_by_key.get(k, set())))
        for k, count in legacy_t1_send_counts.items()
    )
    e1_t1_today = sum(len(ids) for ids in t1_attempt_ids_by_key.values()) + legacy_t1_unmatched
    return cohort_all_today, e1_t1_today


def last_outbound_ts(attempts: list[dict[str, str]], sends: list[dict[str, str]]) -> datetime | None:
    """Return latest timestamp across active attempts and sends for persistent pacing across restarts."""
    latest_ts: datetime | None = None
    latest_attempts = L.latest_attempts_by_id(attempts) if attempts else {}
    for att in latest_attempts.values():
        if att["status"] in ("failed", "reconciled_rejected"):
            continue
        dt = L.parse_utc_ts(att["ts_utc"])
        if latest_ts is None or dt > latest_ts:
            latest_ts = dt
    for s in sends:
        dt = L.parse_utc_ts(s["ts_utc"])
        if latest_ts is None or dt > latest_ts:
            latest_ts = dt
    return latest_ts


def candidate_ineligibility_reason(
    cohort_id: str,
    fz: dict,
    row: dict[str, str],
    step: int,
    sends: list[dict[str, str]],
    events: list[dict[str, str]],
    dnc_rows: list[dict[str, str]],
    attempts: list[dict[str, str]],
    now: datetime,
    *,
    seed_exceptions: set[str] | frozenset[str] = frozenset(),
) -> str | None:
    """Authoritative single-candidate eligibility check (returns refusal reason or None if eligible)."""
    tz = ZoneInfo("Asia/Kolkata")
    today = now.astimezone(tz).date()
    biz = row["business_id"]
    addr = L.norm_addr(row["email"])

    unresolved_addrs, unresolved_biz, _ = unresolved_attempt_keys(attempts, sends)
    if addr in unresolved_addrs or biz in unresolved_biz:
        return "unresolved initiated/ambiguous/quarantined attempt; reconcile/triage required"

    perm_hit = L.permanent_dnc_hit(addr, dnc_rows, events=events)
    if perm_hit:
        return f"DNC {perm_hit['kind']} {perm_hit['value']} ({perm_hit['reason']})"

    stopped = {e["business_id"] for e in events if e["event_type"] in L.STOP_EVENT_TYPES and e["business_id"]}
    if biz in stopped:
        return f"stop event recorded ({', '.join(sorted(L.STOP_EVENT_TYPES))})"

    other = [
        r for r in sends
        if (r["business_id"] == biz and L.norm_addr(r["recipient"]) != addr and r["cohort"] not in ("PRE",))
        or (
            r["business_id"] != biz
            and not L.is_freemail(L.addr_domain(addr))
            and L.addr_domain(r["recipient"]) == L.addr_domain(addr)
        )
    ]
    if other:
        return f"already contacted at a different address or same domain ({other[0]['recipient']})"

    mine = [r for r in sends if r["cohort"] == cohort_id and r["step"] in ("1", "2", "3")]
    done = sorted((r for r in mine if r["business_id"] == biz), key=lambda r: int(r["step"]))
    expected_step = (int(done[-1]["step"]) + 1) if done else 1
    if expected_step != step:
        return f"expected step T{expected_step}, cannot send T{step}"
    if step > 3:
        return "sequence already complete"

    prior_sent_addrs = {
        r["value"] for r in dnc_rows
        if r["kind"] == "email" and not L.is_permanent_dnc_row(r) and "PRIOR_SENT" in L.dnc_reasons(r)
    }
    allow_seed_prior = cohort_id.startswith("E0") and addr in seed_exceptions
    if step == 1 and not allow_seed_prior:
        prior = next(
            (
                r for r in sends
                if r["cohort"] != cohort_id
                and (L.norm_addr(r["recipient"]) == addr or (r["business_id"] and r["business_id"] == biz))
            ),
            None,
        )
        if prior:
            return f"prior contact in cohort {prior['cohort']} ({prior['recipient']})"
        if addr in prior_sent_addrs:
            return f"prior contact in sent_mailbox ({addr})"

    if step == 1:
        if today < fz["start_date"]:
            return f"before cohort start_date {fz['start_date']}"
    else:
        t1 = _ist_date(done[0]["ts_utc"], tz)
        offset = fz["t2_offset_days"] if step == 2 else fz["t3_offset_days"]
        if today < L.first_window_day_on_or_after(t1 + timedelta(days=offset), fz):
            return f"follow-up T{step} not yet due"
    return None


def verify_transmission_boundary(
    *,
    truth_dir: Path | None,
    attempt_id: str,
    cohort_id: str,
    launch_id: str,
    batch_id: str,
    step: int,
    to_email: str,
    subject: str,
    body: str,
    message_id: str,
    sender: str,
    in_reply_to: str | None,
    references: str | None,
    list_sha256: str,
    template_sha256: str,
    now_utc: datetime,
    require_lock: bool = True,
) -> dict[str, Any]:
    """Verify every dispatch gate from current authoritative truth before SMTP transmission.

    Returns the validated LAUNCH_AUTH dict or raises DispatchGateError.
    """
    if os.environ.get("LEADFORGE_SEND_MODE") != "LIVE":
        raise DispatchGateError("send refused: LEADFORGE_SEND_MODE is not LIVE")
    if truth_dir is None or not Path(truth_dir).is_dir():
        raise DispatchGateError("send refused: authoritative truth_dir is required")
    truth = Path(truth_dir)
    if require_lock and not L.has_active_truth_lock(truth):
        raise DispatchGateError("send refused: canonical truth_lock is not held by dispatcher")
    if L.stop_active(truth):
        raise DispatchGateError("send refused: STOP is active in decisions.md")

    fz, rows, _templates, template_hashes, asset_errs = load_immutable_cohort_assets(truth, cohort_id)
    if asset_errs:
        raise DispatchGateError(f"send refused: {asset_errs[0]}")
    if fz["list_sha256"].lower() != (list_sha256 or "").lower():
        raise DispatchGateError("send refused: list_sha256 does not match frozen cohort")
    if template_hashes.get(step, "").lower() != (template_sha256 or "").lower():
        raise DispatchGateError(f"send refused: template_sha256 does not match frozen T{step}")
    if L.norm_addr(sender) != L.norm_addr(fz["sender"]):
        raise DispatchGateError(f"send refused: sender {sender!r} != frozen sender {fz['sender']!r}")

    auth_rec, auth_err = L.validate_launch_authorization(
        cohort_id,
        step,
        list_sha256=fz["list_sha256"],
        template_hashes=template_hashes,
        truth=truth,
        now=now_utc,
        sender=sender,
    )
    if auth_rec is None:
        raise DispatchGateError(f"send refused: {auth_err}")
    if auth_rec["launch_id"] != launch_id or str(auth_rec["batch_id"]) != str(batch_id):
        raise DispatchGateError("send refused: LAUNCH_AUTH launch_id/batch_id mismatch")
    if not L.in_window(now_utc, fz):
        raise DispatchGateError("send refused: outside frozen IST sending window")

    sends = L.read_rows(truth / "sends.csv")
    attempts = L.read_attempts(truth / "attempts.csv")
    events = L.read_rows(truth / "events.csv")
    dnc_rows = L.effective_dnc(L.load_dnc(truth), cohort_id, truth)
    seed_exc = L.load_seed_exceptions(truth) if cohort_id.startswith("E0") else set()
    reservations = L.load_reservations(truth)

    reconcile_errs = check_reconcile_state(
        truth, fz, now_utc, active_auth=auth_rec, reservations=reservations, sends=sends
    )
    if reconcile_errs:
        raise DispatchGateError(f"send refused: {reconcile_errs[0]}")

    # Verify durable reservation & initiated attempt bound to exact serialized envelope
    if not attempt_id:
        raise DispatchGateError("send refused: attempt_id is required")
    latest_attempts = L.latest_attempts_by_id(attempts)
    att = latest_attempts.get(attempt_id)
    if att is None or att["status"] != "initiated":
        raise DispatchGateError(f"send refused: attempt {attempt_id!r} is not in initiated state")

    resv = reservations.get(attempt_id)
    if resv is None:
        raise DispatchGateError(f"send refused: durable reservation missing for {attempt_id!r}")

    rcpt_norm = L.norm_addr(to_email)
    body_hash = L.body_sha256(body)
    if (
        resv.get("cohort_id") != cohort_id
        or resv.get("launch_id") != launch_id
        or str(resv.get("batch_id")) != str(batch_id)
        or int(resv.get("step", -1)) != step
        or L.norm_addr(resv.get("recipient")) != rcpt_norm
        or L.norm_addr(resv.get("sender")) != L.norm_addr(sender)
        or resv.get("subject") != subject
        or resv.get("body_sha256") != body_hash
        or L.norm_msgid(resv.get("message_id")) != L.norm_msgid(message_id)
        or (resv.get("in_reply_to") or "") != (in_reply_to or "")
        or (resv.get("references") or "") != (references or "")
        or resv.get("list_sha256") != fz["list_sha256"]
        or resv.get("template_sha256") != template_hashes[step]
    ):
        raise DispatchGateError("send refused: SMTP envelope does not match durable reservation")

    if (
        att["cohort"] != cohort_id
        or att["business_id"] != resv.get("business_id")
        or str(att["step"]) != str(step)
        or L.norm_addr(att["recipient"]) != rcpt_norm
        or L.norm_msgid(att.get("message_id")) != L.norm_msgid(message_id)
    ):
        raise DispatchGateError("send refused: attempts.csv row does not match reservation")

    matched_row = next(
        (r for r in rows if r["business_id"] == resv["business_id"] and L.norm_addr(r["email"]) == rcpt_norm),
        None,
    )
    if matched_row is None:
        raise DispatchGateError("send refused: recipient/business not in frozen cohort list")

    prior_attempts = [a for a in attempts if a["attempt_id"] != attempt_id]
    prior_reservations = {k: v for k, v in reservations.items() if k != attempt_id}

    inelig = candidate_ineligibility_reason(
        cohort_id, fz, matched_row, step, sends, events, dnc_rows, prior_attempts, now_utc, seed_exceptions=seed_exc
    )
    if inelig is not None:
        raise DispatchGateError(f"send refused: {inelig}")

    batch_used = cumulative_batch_count(
        prior_attempts,
        sends,
        prior_reservations,
        cohort_id=cohort_id,
        launch_id=launch_id,
        batch_id=str(batch_id),
        issued_at_utc=auth_rec["issued_at_utc"],
    )
    if batch_used >= int(auth_rec["max_batch_cap"]):
        raise DispatchGateError("send refused: cumulative batch cap reached")

    all_today, t1_today = cumulative_daily_counts_ist(prior_attempts, sends, now=now_utc, cohort_id=cohort_id)
    if all_today >= min(int(fz["total_per_day"]), int(auth_rec["daily_cap"])):
        raise DispatchGateError("send refused: cumulative daily cap reached")
    if step == 1 and cohort_id.startswith("E1"):
        if t1_today >= min(5, int(fz.get("t1_per_day", 5)), int(auth_rec["daily_cap"])):
            raise DispatchGateError("send refused: cumulative E1 T1 daily cap reached")

    return auth_rec
