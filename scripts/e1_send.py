#!/usr/bin/env python3
"""Send the frozen E-1 / E-0 sequence via the single authoritative 8-gate V2 dispatch path.

Dry-run is the default: it renders what would be sent and writes nothing. `--live` requires
`SEND <count>` confirmation plus valid post-recovery `LAUNCH_AUTH` in `decisions.md`.
`LEADFORGE_SEND_MODE=LIVE` is set in-process only inside the dispatch loop and cleared in `finally`.

Exit codes: 0 ok, 2 refused (pre-flight / confirmation / window / lock / gate), 3 send or ledger failure.
"""

from __future__ import annotations

import argparse
import os
import random
import re
import smtplib
import sys
import time as _time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import make_msgid
from pathlib import Path
from zoneinfo import ZoneInfo

_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import e1_build_list as B  # noqa: E402
import e1_lib as L  # noqa: E402
from leadforge.outreach import dispatch_gate as DG  # noqa: E402

COHORT_RE = re.compile(r"^E[01][A-Za-z0-9_]*$")
LIST_COLS = [
    "business_id", "company", "product", "area", "greeting", "email", "contact_type",
    "email_provenance_url", "name_provenance_url", "observation", "observation_url",
    "export_flag", "prior_contacted",
]
SLOT_COLS = ["business_id", "company", "product", "area", "greeting", "email", "observation"]
SLOTS = {
    "{Company}": "company",
    "{product}": "product",
    "{area}": "area",
    "{observation}": "observation",
    "{greeting}": "greeting",
}
_LEFTOVER_RE = re.compile(r"\{[^{}]*\}")


class Refused(Exception):
    """Pre-flight or confirmation refusal (exit 2)."""


@dataclass
class Cohort:
    id: str
    fz: dict
    rows: list
    templates: dict
    template_hashes: dict
    paths: dict


@dataclass
class Planned:
    row: dict
    step: int
    subject: str
    body: str
    in_reply_to: str
    references: str
    template_sha256: str


# --- loading and pre-flight -----------------------------------------------------------------

def cohort_paths(cohort: str) -> dict:
    return DG.cohort_paths(cohort)


def preflight(
    truth: Path,
    cohort: str,
    now: datetime,
    live: bool,
    app_root: Path,
    environ=None,
) -> tuple[Cohort | None, list[str]]:
    """Return (Cohort | None, [error strings]). Fail closed on any unexpected error."""
    try:
        return _preflight(truth, cohort, now, live, app_root, os.environ if environ is None else environ)
    except Exception as e:
        return None, [f"unexpected pre-flight failure: {type(e).__name__}: {e}"]


def _preflight(truth: Path, cohort: str, now: datetime, live: bool, app_root: Path, environ):
    errors: list[str] = []
    try:
        attempts = L.read_attempts(truth / "attempts.csv")
    except Exception as e:
        return None, [f"[6] attempts.csv missing or invalid: {type(e).__name__}: {e}"]

    paths = cohort_paths(cohort)
    if not (truth / ".git").exists():
        return None, [f"truth repo not found at {truth}"]

    # 1. Committed and unmodified
    bad = L.paths_clean_and_tracked(truth, [paths["md"], paths["list"], paths[1], paths[2], paths[3]])
    if bad:
        errors.append(f"[1] not committed or modified since commit: {bad}")
    missing = [p for p in paths.values() if not (truth / p).exists()]
    if missing:
        return None, errors + [f"[1] missing files: {missing}"]

    # 2. Load immutable bytes, parse freeze & templates, verify hashes on exact same bytes
    try:
        fz, rows, templates, hashes, asset_errs = DG.load_immutable_cohort_assets(truth, cohort)
    except L.FreezeError as e:
        return None, errors + [f"[2] {e}"]
    errors += asset_errs

    # 4. STOP kill-switch
    if L.stop_active(truth):
        errors.append("[4] STOP is active in decisions.md")

    # 6. List validation against permanent DNC + 5.x.x bounce events
    dnc_rows = L.effective_dnc(L.load_dnc(truth), cohort, truth)
    events = L.read_rows(truth / "events.csv")
    errors += validate_list(rows, dnc_rows, events=events)

    # 7. Gate hygiene (live only)
    if live:
        errors += _check_gate_hygiene(app_root, environ)

    c = Cohort(cohort, fz, rows, templates, hashes, paths)
    sends = L.read_rows(truth / "sends.csv")
    reservations = L.load_reservations(truth)

    # 8. Post-recovery explicit launch authorization & rendered copy grounding
    auth_rec: dict | None = None
    try:
        seed_exc = L.load_seed_exceptions(truth) if cohort.startswith("E0") else set()
        planned, _ = plan_sends(c, sends, events, dnc_rows, now, attempts=attempts, seed_exceptions=seed_exc)
        for p in planned:
            ok_msg, msg_issues = B.validate_rendered_message(f"{p.subject}\n\n{p.body}")
            if not ok_msg:
                errors.append(f"[9] unverified claim in rendered T{p.step} for {p.row['business_id']}: {'; '.join(msg_issues)}")
        steps_needed = sorted({item.step for item in planned}) or [1]
        for stage in steps_needed:
            matched, reason = L.validate_launch_authorization(
                cohort,
                stage,
                list_sha256=fz["list_sha256"],
                template_hashes=hashes,
                truth=truth,
                now=now,
                sender=fz["sender"],
            )
            if matched is None:
                errors.append(f"[8] launch authorization failed for T{stage}: {reason}")
            elif auth_rec is None:
                auth_rec = matched
    except Exception as e:
        errors.append(f"[8] could not determine planned stages for authorization: {type(e).__name__}: {e}")

    # 5. Reconcile state freshness & blocking_quarantine (allowing active batch sends if matched)
    errors += DG.check_reconcile_state(truth, fz, now, active_auth=auth_rec, reservations=reservations, sends=sends)

    return c, errors


def _check_reconcile_state(truth: Path, fz: dict, now: datetime, *, active_auth=None, reservations=None, sends=None) -> list[str]:
    return DG.check_reconcile_state(truth, fz, now, active_auth=active_auth, reservations=reservations, sends=sends)


def validate_list(rows, dnc_rows, events=None) -> list[str]:
    errs: list[str] = []
    if not rows:
        return ["[6] list is empty"]
    missing_cols = [c for c in LIST_COLS if c not in rows[0]]
    if missing_cols:
        return [f"[6] list is missing columns {missing_cols}"]
    seen_biz, seen_dom = {}, {}
    for i, r in enumerate(rows, start=2):
        tag = f"row {i} ({r.get('business_id') or '?'})"
        for c in SLOT_COLS:
            if not (r.get(c) or "").strip():
                errs.append(f"[6] {tag}: empty {c}")
        if not re.match(r"^https?://\S+$", (r.get("observation_url") or "").strip()):
            errs.append(f"[6] {tag}: observation_url must be an http(s) URL of the page the observation is about")
        b = (r.get("business_id") or "").strip()
        if b in seen_biz:
            errs.append(f"[6] {tag}: duplicate business_id (also row {seen_biz[b]})")
        seen_biz.setdefault(b, i)
        addr = L.norm_addr(r.get("email"))
        if not L.valid_email(addr):
            errs.append(f"[6] {tag}: invalid email {r.get('email')!r}")
            continue
        d = L.addr_domain(addr)
        if not L.is_freemail(d):
            if d in seen_dom:
                errs.append(f"[6] {tag}: shares domain {d} with row {seen_dom[d]}")
            seen_dom.setdefault(d, i)
        hit = L.permanent_dnc_hit(addr, dnc_rows, events=events)
        if hit:
            errs.append(f"[6] {tag}: {addr} is in permanent DNC ({hit['kind']} {hit['value']}, {hit['reason']})")
    return errs


def _check_gate_hygiene(app_root: Path, environ) -> list[str]:
    errs: list[str] = []
    if "LEADFORGE_SEND_MODE" in environ:
        errs.append("[7] LEADFORGE_SEND_MODE is already set outside e1_send; unset it")
    targets = [app_root / ".env"] + sorted((app_root / "scripts" / "systemd").glob("*"))
    for p in targets:
        try:
            if p.is_file() and "LEADFORGE_SEND_MODE" in p.read_text(encoding="utf-8"):
                for line in p.read_text(encoding="utf-8").splitlines():
                    if "LEADFORGE_SEND_MODE" in line and "LIVE" in line and not line.lstrip().startswith("#"):
                        errs.append(f"[7] {p} sets LEADFORGE_SEND_MODE=LIVE")
        except OSError as e:
            errs.append(f"[7] cannot read {p}: {e}")
    return errs


# --- rendering ------------------------------------------------------------------------------

def render(text: str, row: dict) -> str:
    out = text
    for slot, col in SLOTS.items():
        out = out.replace(slot, row[col].strip())
    left = _LEFTOVER_RE.findall(out)
    if left:
        raise Refused(f"unfilled placeholder(s) {left} for {row['business_id']}")
    return out


def split_t1(template: str) -> tuple[str, str]:
    head, _, body = template.partition("\n")
    return head[len("Subject:") :].strip(), body.lstrip("\n")


# --- due logic & attempt locking ------------------------------------------------------------

def _unresolved_attempt_keys(attempts: list[dict], sends: list[dict]) -> tuple[set, set, set]:
    return DG.unresolved_attempt_keys(attempts, sends)


def plan_sends(
    c: Cohort,
    sends: list[dict],
    events: list[dict],
    dnc_rows: list[dict],
    now: datetime,
    limit: int | None = None,
    attempts: list[dict] | None = None,
    max_t1_cap: int = 5,
    *,
    seed_exceptions: set[str] | frozenset[str] = frozenset(),
    auth_rec: dict | None = None,
    reservations: dict | None = None,
) -> tuple[list[Planned], list[tuple[str, str]]]:
    """Pure planner using canonical eligibility and cumulative IST/batch caps."""
    attempts = [] if attempts is None else attempts
    fz = c.fz
    all_today, t1_today = DG.cumulative_daily_counts_ist(attempts, sends, now=now, cohort_id=c.id)
    effective_daily_cap = (
        min(int(fz["total_per_day"]), int(auth_rec["daily_cap"]))
        if auth_rec is not None
        else int(fz["total_per_day"])
    )
    effective_t1_cap = (
        min(max_t1_cap, int(fz.get("t1_per_day", max_t1_cap)), effective_daily_cap)
        if c.id.startswith("E1")
        else min(int(fz.get("t1_per_day", max_t1_cap)), effective_daily_cap)
    )
    remaining_batch = None
    if auth_rec is not None:
        used_batch = DG.cumulative_batch_count(
            attempts,
            sends,
            reservations or {},
            cohort_id=c.id,
            launch_id=auth_rec["launch_id"],
            batch_id=str(auth_rec["batch_id"]),
            issued_at_utc=auth_rec["issued_at_utc"],
        )
        remaining_batch = max(0, int(auth_rec["max_batch_cap"]) - used_batch)

    mine = [r for r in sends if r["cohort"] == c.id and r["step"] in ("1", "2", "3")]
    skips: list[tuple[str, str]] = []
    candidates = []
    for order, row in enumerate(c.rows):
        biz = row["business_id"]
        done = sorted((r for r in mine if r["business_id"] == biz), key=lambda r: int(r["step"]))
        step = (int(done[-1]["step"]) + 1) if done else 1
        if step > 3:
            continue
        reason = DG.candidate_ineligibility_reason(
            c.id, fz, row, step, sends, events, dnc_rows, attempts, now, seed_exceptions=seed_exceptions
        )
        if reason is not None:
            # Preserve clean skip for future start_date / follow-up offsets without noisy skip line
            if not (reason.startswith("before cohort start_date") or reason.startswith("follow-up T")):
                skips.append((biz, reason))
            continue
        candidates.append((-step, order, row, step, done))

    candidates.sort(key=lambda x: (x[0], x[1]))
    plan: list[Planned] = []
    for _, _, row, step, done in candidates:
        if limit is not None and len(plan) >= limit:
            break
        if remaining_batch is not None and len(plan) >= remaining_batch:
            break
        if all_today + len(plan) >= effective_daily_cap:
            break
        if step == 1 and t1_today + sum(1 for p in plan if p.step == 1) >= effective_t1_cap:
            continue
        if step == 1:
            subject, body = split_t1(c.templates[1])
            subject, body = render(subject, row), render(body, row)
            in_reply_to = references = ""
        else:
            subject = "Re: " + done[0]["subject"]
            body = render(c.templates[step], row)
            in_reply_to = done[0]["message_id"]
            references = " ".join(r["message_id"] for r in done)
        plan.append(Planned(row, step, subject, body.rstrip() + "\n", in_reply_to, references, c.template_hashes[step]))
    return plan, skips


def _t1_attempt_count_today(attempts: list[dict], sends: list[dict], now: datetime, tz: ZoneInfo) -> int:
    _, e1_t1 = DG.cumulative_daily_counts_ist(attempts, sends, now=now, cohort_id="")
    return e1_t1


def _append_attempt(truth: Path, attempt: dict, status: str, now: datetime, message_id: str = "", error=None, deliverer=None) -> None:
    detail = ""
    error_class = ""
    if error is not None:
        error_class = type(error).__name__
        detail = str(error)
        for name in ("SMTP_PASSWORD", "SMTP_USERNAME", "SMTP_FROM_EMAIL", "SMTP_REPLY_TO"):
            secret = os.environ.get(name, "")
            if secret:
                detail = detail.replace(secret, "[REDACTED]")
        for name in ("password", "username", "from_email", "reply_to"):
            secret = str(getattr(deliverer, name, "") or "") if deliverer is not None else ""
            if secret:
                detail = detail.replace(secret, "[REDACTED]")
        detail = detail[:500]
    row = dict(attempt)
    row.update(
        ts_utc=now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        status=status,
        message_id=message_id,
        error_class=error_class,
        error_detail=detail,
    )
    L.append_row(truth / "attempts.csv", L.ATTEMPTS_COLS, row)


def _git_publish(truth: Path, n: int) -> None:
    """Commit owned send ledgers locally. Never pushes remotely or sweeps unrelated staged files."""
    owned = [p for p in ("sends.csv", "attempts.csv", L.RESERVATIONS_FILE) if (truth / p).exists()]
    try:
        committed = L.git_commit_owned(truth, owned, f"sends: {n} accepted")
    except RuntimeError as e:
        print(f"WARNING: could not commit sends.csv/attempts.csv: {e}")
        return
    if committed:
        print("committed sends.csv and attempts.csv locally (not pushed)")


def main(
    argv=None,
    *,
    truth=None,
    now_fn=None,
    sleep_fn=None,
    input_fn=None,
    deliverer_factory=None,
    app_root=None,
    rand=None,
) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cohort", required=True, help="E0, E1 (or another E0*/E1* cohort id with its own files)")
    ap.add_argument("--live", action="store_true", help="really send (dry-run otherwise)")
    ap.add_argument("--limit", type=int, help="send at most N messages this run")
    args = ap.parse_args(argv)
    if not COHORT_RE.match(args.cohort):
        print(f"refused: bad cohort id {args.cohort!r}", file=sys.stderr)
        return 2

    if truth is None or (args.live and deliverer_factory is None):
        print("Legacy E1 dispatch is quarantined; use the SQLite sandbox adapter", file=sys.stderr)
        return 2
    truth = Path(truth)
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    sleep_fn = sleep_fn or _time.sleep
    input_fn = input_fn or input
    app_root = Path(app_root) if app_root else L.APP_ROOT
    rand = rand or random.Random()

    def _run_unlocked() -> int:
        c, errors = preflight(truth, args.cohort, now_fn(), args.live, app_root)
        auth_warnings = [e for e in errors if e.startswith("[8]")]
        blocking_errors = errors if args.live else [e for e in errors if not e.startswith("[8]")]
        if blocking_errors:
            print("REFUSED. Nothing was sent or written:")
            for e in blocking_errors:
                print("  " + e)
            return 2

        sends = L.read_rows(truth / "sends.csv")
        attempts = L.read_attempts(truth / "attempts.csv")
        events = L.read_rows(truth / "events.csv")
        dnc_rows = L.effective_dnc(L.load_dnc(truth), args.cohort, truth)
        seed_exc = L.load_seed_exceptions(truth) if args.cohort.startswith("E0") else set()
        reservations = L.load_reservations(truth)
        auth_for_plan = None
        if args.live:
            auth_for_plan, _ = L.validate_launch_authorization(
                c.id,
                1,
                list_sha256=c.fz["list_sha256"],
                template_hashes=c.template_hashes,
                truth=truth,
                now=now_fn(),
                sender=c.fz["sender"],
            )
        try:
            plan, skips = plan_sends(
                c,
                sends,
                events,
                dnc_rows,
                now_fn(),
                args.limit,
                attempts=attempts,
                seed_exceptions=seed_exc,
                auth_rec=auth_for_plan,
                reservations=reservations,
            )
        except Refused as e:
            print(f"REFUSED. Nothing was sent or written:\n  {e}")
            return 2

        fz = c.fz
        in_win = L.in_window(now_fn(), fz)
        print(f"cohort {c.id}: {len(c.rows)} businesses, {len(plan)} message(s) due now; window {'OPEN' if in_win else 'CLOSED'}")
        if not args.live:
            for warning in auth_warnings:
                print(f"  CHECK FAILED {warning} (dry-run only; inspection remains available)")
        for biz, why in skips:
            print(f"  skip {biz}: {why}")
        for p in plan:
            print(f"--- T{p.step} to {p.row['email']} ({p.row['business_id']})\nSubject: {p.subject}\n\n{p.body}")

        if not args.live:
            print("DRY RUN: nothing sent, nothing written." + ("" if in_win else " (--live would also refuse: outside the send window)"))
            return 0
        if not plan:
            print("nothing due.")
            return 0
        if not in_win:
            print("REFUSED: outside the frozen send window; nothing sent.")
            return 2

        expected = f"SEND {len(plan)}"
        if input_fn(f"Type '{expected}' to send {len(plan)} message(s) as {fz['sender']}: ").strip() != expected:
            print("REFUSED: confirmation not given; nothing sent.")
            return 2

        if str(app_root) not in sys.path:
            sys.path.insert(0, str(app_root))
        from leadforge.outreach.deliverer import DispatchAuthorization, SMTPEmailDeliverer, SendGateRefused

        factory = deliverer_factory or SMTPEmailDeliverer
        deliverer = factory()
        configured_from = L.norm_addr(getattr(deliverer, "from_email", ""))
        if configured_from != fz["sender"]:
            print(f"REFUSED: configured SMTP sender {configured_from!r} != frozen sender {fz['sender']!r}; nothing sent.")
            return 2

        sent = 0
        os.environ["LEADFORGE_SEND_MODE"] = "LIVE"
        try:
            for i, p in enumerate(plan):
                # Enforce persistent pacing across process restarts before checking gates
                current_attempts = L.read_attempts(truth / "attempts.csv")
                current_sends = L.read_rows(truth / "sends.csv")
                lo, hi = fz["send_delay_seconds"]
                last_ts = DG.last_outbound_ts(current_attempts, current_sends)
                if last_ts is not None and lo > 0:
                    elapsed = (now_fn().astimezone(timezone.utc) - last_ts).total_seconds()
                    if 0 <= elapsed < lo:
                        sleep_fn(lo - elapsed)

                now = now_fn()
                # Re-read immutable cohort assets + all mutable truth state fresh after confirmation/pacing
                if L.stop_active(truth):
                    print("STOP became active; halting.")
                    break
                cur_fz, cur_rows, _cur_tpls, cur_hashes, asset_errs = DG.load_immutable_cohort_assets(truth, c.id)
                if asset_errs or cur_fz["list_sha256"] != fz["list_sha256"] or cur_hashes[p.step] != p.template_sha256:
                    print("Cohort assets changed or corrupted during run; halting.")
                    return 2

                auth_rec, auth_err = L.validate_launch_authorization(
                    c.id,
                    p.step,
                    list_sha256=cur_fz["list_sha256"],
                    template_hashes=cur_hashes,
                    truth=truth,
                    now=now,
                    sender=cur_fz["sender"],
                )
                if auth_rec is None:
                    print(f"AUTHORIZATION INVALID at dispatch boundary: {auth_err}; halting.")
                    return 2
                if not L.in_window(now, cur_fz):
                    print("send window closed; halting.")
                    break

                current_dnc = L.effective_dnc(L.load_dnc(truth), c.id, truth)
                current_events = L.read_rows(truth / "events.csv")
                current_attempts = L.read_attempts(truth / "attempts.csv")
                current_sends = L.read_rows(truth / "sends.csv")
                current_reservations = L.load_reservations(truth)
                current_seed_exc = L.load_seed_exceptions(truth) if c.id.startswith("E0") else set()

                reconcile_errs = DG.check_reconcile_state(
                    truth, cur_fz, now, active_auth=auth_rec, reservations=current_reservations, sends=current_sends
                )
                if reconcile_errs:
                    print(f"Reconcile gate failed at dispatch boundary: {reconcile_errs[0]}; halting.")
                    return 2

                # Full fresh candidate eligibility re-check (prevents TOCTOU during confirmation!)
                inelig = DG.candidate_ineligibility_reason(
                    c.id,
                    cur_fz,
                    p.row,
                    p.step,
                    current_sends,
                    current_events,
                    current_dnc,
                    current_attempts,
                    now,
                    seed_exceptions=current_seed_exc,
                )
                if inelig is not None:
                    print(f"REFUSED at dispatch boundary for {p.row['business_id']}: {inelig}")
                    return 2

                _, _, locked_keys = DG.unresolved_attempt_keys(current_attempts, current_sends)
                attempt_key = (c.id, str(p.step), p.row["business_id"], L.norm_addr(p.row["email"]))
                if attempt_key in locked_keys:
                    print(f"Attempt lock conflict for {attempt_key}; halting.")
                    return 3

                # Cumulative batch & daily caps across invocations
                batch_used = DG.cumulative_batch_count(
                    current_attempts,
                    current_sends,
                    current_reservations,
                    cohort_id=c.id,
                    launch_id=auth_rec["launch_id"],
                    batch_id=str(auth_rec["batch_id"]),
                    issued_at_utc=auth_rec["issued_at_utc"],
                )
                if batch_used >= int(auth_rec["max_batch_cap"]):
                    print("Batch cap reached at dispatch boundary; halting.")
                    break
                all_today, t1_today = DG.cumulative_daily_counts_ist(current_attempts, current_sends, now=now, cohort_id=c.id)
                if all_today >= min(int(cur_fz["total_per_day"]), int(auth_rec["daily_cap"])):
                    print("Daily cap reached at dispatch boundary; halting.")
                    break
                if p.step == 1 and c.id.startswith("E1"):
                    if t1_today >= min(5, int(cur_fz.get("t1_per_day", 5)), int(auth_rec["daily_cap"])):
                        print("Daily first-touch attempt cap reached at dispatch boundary; halting.")
                        return 3

                # Pre-allocate stable Message-ID & durable reservation BEFORE initiated/SMTP
                sender_domain = cur_fz["sender"].split("@")[-1] if "@" in cur_fz["sender"] else "orviontech.xyz"
                prealloc_msgid = make_msgid(domain=sender_domain)
                attempt_id = f"att_{uuid.uuid4().hex}"
                body_hash = L.body_sha256(p.body)
                attempt = {
                    "attempt_id": attempt_id,
                    "ts_utc": "",
                    "cohort": c.id,
                    "business_id": p.row["business_id"],
                    "recipient": L.norm_addr(p.row["email"]),
                    "step": str(p.step),
                    "status": "initiated",
                    "message_id": prealloc_msgid,
                    "error_class": "",
                    "error_detail": "",
                }
                reservation = {
                    "attempt_id": attempt_id,
                    "cohort_id": c.id,
                    "launch_id": auth_rec["launch_id"],
                    "batch_id": str(auth_rec["batch_id"]),
                    "business_id": p.row["business_id"],
                    "step": p.step,
                    "recipient": L.norm_addr(p.row["email"]),
                    "sender": cur_fz["sender"],
                    "subject": p.subject,
                    "message_id": prealloc_msgid,
                    "in_reply_to": p.in_reply_to,
                    "references": p.references,
                    "list_sha256": cur_fz["list_sha256"],
                    "template_sha256": p.template_sha256,
                    "body_sha256": body_hash,
                    "created_at_utc": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
                try:
                    L.append_reservation(truth, reservation)
                    _append_attempt(truth, attempt, "initiated", now, message_id=prealloc_msgid)
                except Exception as e:
                    print(f"ATTEMPT TELEMETRY WRITE FAILED before dispatch: {type(e).__name__}: {e}\nNo network dispatch performed.")
                    return 3

                dispatch_auth = DispatchAuthorization(
                    cohort_id=c.id,
                    launch_id=auth_rec["launch_id"],
                    step=p.step,
                    batch_id=str(auth_rec["batch_id"]),
                    attempt_id=attempt_id,
                    list_sha256=cur_fz["list_sha256"],
                    template_sha256=p.template_sha256,
                    expires_at_utc=L.parse_utc_ts(auth_rec["expires_at_utc"]),
                    truth_dir=truth,
                    message_id=prealloc_msgid,
                    sender=cur_fz["sender"],
                    business_id=p.row["business_id"],
                    now_fn=now_fn,
                )

                try:
                    msgid = deliverer.dispatch_authorized_email(
                        to_email=p.row["email"],
                        subject=p.subject,
                        body=p.body,
                        auth=dispatch_auth,
                        in_reply_to=p.in_reply_to or None,
                        references=p.references or None,
                        now_utc=now,
                    )
                except SendGateRefused as e:
                    # Refused BEFORE DATA transmission; mark definitive non-transmission failed
                    try:
                        _append_attempt(
                            truth, attempt, "failed", now_fn(), message_id=prealloc_msgid, error=e, deliverer=deliverer
                        )
                    except Exception as ledger_error:
                        print(f"ATTEMPT OUTCOME WRITE FAILED after gate refusal: {ledger_error}")
                    print(f"REFUSED at transmission boundary for {p.row['business_id']}: {e}")
                    return 2
                except (smtplib.SMTPAuthenticationError, smtplib.SMTPConnectError, smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused) as e:
                    try:
                        _append_attempt(
                            truth, attempt, "failed", now_fn(), message_id=prealloc_msgid, error=e, deliverer=deliverer
                        )
                    except Exception as ledger_error:
                        print(f"ATTEMPT OUTCOME WRITE FAILED after pre-DATA SMTP rejection: {ledger_error}")
                    print(f"SEND FAILED for {p.row['business_id']}: {type(e).__name__}: {e}\nNo retry, no further sends.")
                    return 3
                except Exception as e:
                    ambiguous = any(cls.__name__ == "AmbiguousDeliveryError" for cls in type(e).__mro__)
                    try:
                        _append_attempt(
                            truth,
                            attempt,
                            "ambiguous" if ambiguous else "failed",
                            now_fn(),
                            message_id=prealloc_msgid,
                            error=e,
                            deliverer=deliverer,
                        )
                    except Exception as ledger_error:
                        print(f"ATTEMPT OUTCOME WRITE FAILED after dispatch error ({type(e).__name__}); initiated row remains: {ledger_error}")
                    print(f"SEND FAILED for {p.row['business_id']}: {type(e).__name__}: {e}\nNo retry, no further sends. Run e1_reconcile.py.")
                    return 3

                try:
                    _append_attempt(truth, attempt, "accepted", now_fn(), message_id=msgid)
                except Exception as e:
                    print(f"ATTEMPT OUTCOME WRITE FAILED after SMTP acceptance of {msgid}: {e}\nInitiated row remains; halt and reconcile.")
                    return 3
                try:
                    L.append_row(
                        truth / "sends.csv",
                        L.SENDS_COLS,
                        {
                            "ts_utc": now_fn().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "cohort": c.id,
                            "business_id": p.row["business_id"],
                            "recipient": L.norm_addr(p.row["email"]),
                            "step": str(p.step),
                            "message_id": msgid,
                            "in_reply_to": p.in_reply_to,
                            "subject": p.subject,
                            "sender": cur_fz["sender"],
                            "template_sha256": p.template_sha256,
                            "body_sha256": body_hash,
                        },
                    )
                except Exception as e:
                    print(f"LEDGER WRITE FAILED after SMTP acceptance of {msgid} to {p.row['email']}: {e}\nHalting. Reconcile will report it.")
                    return 3

                sent += 1
                print(f"sent T{p.step} to {p.row['email']} ({p.row['business_id']}) {msgid}")
                if i + 1 < len(plan):
                    delay = rand.uniform(lo, hi)
                    if delay > 0:
                        sleep_fn(delay)
        finally:
            os.environ.pop("LEADFORGE_SEND_MODE", None)
            if sent:
                _git_publish(truth, sent)

        print(f"done: {sent} message(s) sent.")
        return 0

    if args.live:
        try:
            with L.truth_lock(truth, blocking=False):
                return _run_unlocked()
        except L.TruthLockBusyError:
            print("REFUSED: another live e1_send run holds the lock; nothing sent.")
            return 2
    return _run_unlocked()


if __name__ == "__main__":
    sys.exit(main())
