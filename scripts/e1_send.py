#!/usr/bin/env python3
"""Send the frozen E-1 / E-0 sequence via the single authoritative 8-gate V2 dispatch path.

Dry-run is the default: it renders what would be sent and writes nothing. `--live` requires
`SEND <count>` confirmation plus valid post-recovery `LAUNCH_AUTH` in `decisions.md`.
`LEADFORGE_SEND_MODE=LIVE` is set in-process only inside the dispatch loop and cleared in `finally`.

Exit codes: 0 ok, 2 refused (pre-flight / confirmation / window / lock), 3 send or ledger failure.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import random
import re
import sys
import time as _time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import e1_lib as L  # noqa: E402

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
    return {
        "md": f"cohorts/{cohort}.md",
        "list": f"cohorts/{cohort}.list.csv",
        1: f"templates/{cohort}_T1.txt",
        2: f"templates/{cohort}_T2.txt",
        3: f"templates/{cohort}_T3.txt",
    }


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

    try:
        fz = L.parse_freeze(truth / paths["md"])
    except L.FreezeError as e:
        return None, errors + [f"[2] {e}"]
    if fz["cohort"] != cohort:
        errors.append(f"[2] freeze block says cohort {fz['cohort']!r}, not {cohort!r}")

    # 2. Hashes
    for key, p in (("list_sha256", paths["list"]), ("t1_sha256", paths[1]), ("t2_sha256", paths[2]), ("t3_sha256", paths[3])):
        actual = L.sha256_file(truth / p)
        if actual != fz[key]:
            errors.append(f"[2] sha256 mismatch for {p}: file {actual[:12]}… != frozen {fz[key][:12]}…")

    rows = L.read_rows(truth / paths["list"])
    if len(rows) != fz["n"]:
        errors.append(f"[3] list has {len(rows)} rows, freeze says n={fz['n']}")

    # 4. STOP kill-switch
    if L.stop_active(truth):
        errors.append("[4] STOP is active in decisions.md")

    # 5. Reconcile state freshness & blocking_quarantine
    errors += _check_reconcile_state(truth, fz, now)

    # 6. List validation against permanent DNC + 5.x.x bounce events
    dnc_rows = L.effective_dnc(L.load_dnc(truth), cohort, truth)
    events = L.read_rows(truth / "events.csv")
    errors += validate_list(rows, dnc_rows, events=events)

    # 7. Gate hygiene (live only)
    if live:
        errors += _check_gate_hygiene(app_root, environ)

    templates = {s: (truth / paths[s]).read_text(encoding="utf-8") for s in (1, 2, 3)}
    if not templates[1].startswith("Subject:"):
        errors.append(f"[2] {paths[1]} must start with a 'Subject:' line")
    for s in (2, 3):
        if templates[s].startswith("Subject:"):
            errors.append(f"[2] {paths[s]} must not have a Subject line (T2/T3 use 'Re: ' + T1 subject)")

    hashes = {s: fz[f"t{s}_sha256"] for s in (1, 2, 3)}
    c = Cohort(cohort, fz, rows, templates, hashes, paths)

    # 8. Post-recovery explicit launch authorization bound to hashes/caps/expiry
    try:
        sends = L.read_rows(truth / "sends.csv")
        planned, _ = plan_sends(c, sends, events, dnc_rows, now, attempts=attempts)
        steps_needed = sorted({item.step for item in planned}) or [1]
        for stage in steps_needed:
            if not L.launch_authorised(
                cohort,
                step=stage,
                truth=truth,
                now=now,
                list_sha256=fz["list_sha256"],
                template_hashes=hashes,
            ):
                _, reason = L.validate_launch_authorization(
                    cohort,
                    stage,
                    list_sha256=fz["list_sha256"],
                    template_hashes=hashes,
                    truth=truth,
                    now=now,
                )
                errors.append(f"[8] launch authorization failed for T{stage}: {reason}")
    except Exception as e:
        errors.append(f"[8] could not determine planned stages for authorization: {type(e).__name__}: {e}")

    return c, errors


def _check_reconcile_state(truth: Path, fz: dict, now: datetime) -> list[str]:
    try:
        st = json.loads((truth / "reconcile_state.json").read_text(encoding="utf-8"))
        ts = datetime.strptime(st["ts_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return ["[5] reconcile_state.json missing or unreadable: run e1_reconcile.py"]
    errs: list[str] = []
    age = now.astimezone(timezone.utc) - ts
    if age < -timedelta(minutes=5):
        errs.append("[5] reconcile_state.json is dated in the future (clock problem?)")
    if age > timedelta(hours=fz["max_reconcile_age_hours"]):
        errs.append(f"[5] reconcile is stale ({age} old; max {fz['max_reconcile_age_hours']} h)")
    if st.get("mismatches") != []:
        errs.append(f"[5] reconcile reports {len(st.get('mismatches') or [])} mismatch(es)")
    if st.get("blocking_quarantine") != 0:
        errs.append(f"[5] reconcile reports blocking_quarantine={st.get('blocking_quarantine')}")
    newer = [r for r in L.read_rows(truth / "sends.csv") if r["ts_utc"] > st["ts_utc"]]
    if newer:
        errs.append(f"[5] {len(newer)} send(s) in sends.csv are newer than the last reconcile: run e1_reconcile.py")
    return errs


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
                # Allow LEADFORGE_SEND_MODE=DRY_RUN in .env, reject LIVE anywhere on disk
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
    """Return (unresolved_addrs, unresolved_businesses, locked_attempt_keys)."""
    latest_attempt: dict[str, dict] = {}
    for attempt in attempts:
        latest_attempt[attempt["attempt_id"]] = attempt
    resolved_acceptances = {
        (r["cohort"], r["business_id"], str(r["step"]), L.norm_addr(r["recipient"]))
        for r in sends
    }
    locked_attempts = [
        r for r in latest_attempt.values()
        if r["status"] in ("initiated", "ambiguous")
        or (
            r["status"] == "accepted"
            and (r["cohort"], r["business_id"], str(r["step"]), L.norm_addr(r["recipient"])) not in resolved_acceptances
        )
    ]
    unresolved_addrs = {L.norm_addr(r["recipient"]) for r in locked_attempts}
    unresolved_biz = {r["business_id"] for r in locked_attempts}
    locked_keys = {
        (r["cohort"], str(r["step"]), r["business_id"], L.norm_addr(r["recipient"]))
        for r in locked_attempts
    }
    return unresolved_addrs, unresolved_biz, locked_keys


def plan_sends(
    c: Cohort,
    sends: list[dict],
    events: list[dict],
    dnc_rows: list[dict],
    now: datetime,
    limit: int | None = None,
    attempts: list[dict] | None = None,
    max_t1_cap: int = 5,
) -> tuple[list[Planned], list[tuple[str, str]]]:
    """Pure planner. Separates permanent DNC from prior-contact T1 exclusion."""
    attempts = [] if attempts is None else attempts
    fz = c.fz
    tz = ZoneInfo(fz["tz"])
    today = now.astimezone(tz).date()
    mine = [r for r in sends if r["cohort"] == c.id and r["step"] in ("1", "2", "3")]

    def ist_date(ts: str):
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(tz).date()

    t1_today = sum(1 for r in mine if r["step"] == "1" and ist_date(r["ts_utc"]) == today)
    all_today = sum(1 for r in mine if ist_date(r["ts_utc"]) == today)
    t1_today = max(t1_today, _t1_attempt_count_today(attempts, sends, now, tz))
    effective_t1_cap = (
        min(max_t1_cap, int(fz.get("t1_per_day", max_t1_cap)))
        if c.id.startswith("E1")
        else int(fz.get("t1_per_day", max_t1_cap))
    )

    unresolved_addrs, unresolved_biz, _ = _unresolved_attempt_keys(attempts, sends)
    stopped = {e["business_id"] for e in events if e["event_type"] in L.STOP_EVENT_TYPES and e["business_id"]}
    prior_sent_addrs = {
        r["value"] for r in dnc_rows
        if r["kind"] == "email" and not L.is_permanent_dnc_row(r) and "PRIOR_SENT" in L.dnc_reasons(r)
    }

    skips: list[tuple[str, str]] = []
    candidates = []
    for order, row in enumerate(c.rows):
        biz = row["business_id"]
        addr = L.norm_addr(row["email"])
        if addr in unresolved_addrs or biz in unresolved_biz:
            skips.append((biz, "unresolved initiated/ambiguous attempt; reconcile/triage required"))
            continue
        perm_hit = L.permanent_dnc_hit(addr, dnc_rows, events=events)
        if perm_hit:
            skips.append((biz, f"DNC {perm_hit['kind']} {perm_hit['value']}"))
            continue
        if biz in stopped:
            skips.append((biz, f"stop event recorded ({', '.join(sorted(L.STOP_EVENT_TYPES))})"))
            continue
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
            skips.append((biz, f"already contacted at a different address or same domain ({other[0]['recipient']})"))
            continue
        done = sorted((r for r in mine if r["business_id"] == biz), key=lambda r: int(r["step"]))
        step = (int(done[-1]["step"]) + 1) if done else 1
        if step == 1 and not c.id.startswith("E0"):
            prior = next(
                (
                    r for r in sends
                    if r["cohort"] != c.id
                    and (L.norm_addr(r["recipient"]) == addr or (r["business_id"] and r["business_id"] == biz))
                ),
                None,
            )
            if prior:
                skips.append((biz, f"prior contact in cohort {prior['cohort']} ({prior['recipient']})"))
                continue
            if addr in prior_sent_addrs:
                skips.append((biz, f"prior contact in sent_mailbox ({addr})"))
                continue
        if step > 3:
            continue
        if step == 1:
            if today < fz["start_date"]:
                continue
        else:
            t1 = ist_date(done[0]["ts_utc"])
            offset = fz["t2_offset_days"] if step == 2 else fz["t3_offset_days"]
            if today < L.first_window_day_on_or_after(t1 + timedelta(days=offset), fz):
                continue
        candidates.append((-step, order, row, step, done))

    candidates.sort(key=lambda x: (x[0], x[1]))
    plan: list[Planned] = []
    for _, _, row, step, done in candidates:
        if limit is not None and len(plan) >= limit:
            break
        if all_today + len(plan) >= fz["total_per_day"]:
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
    today = now.astimezone(tz).date()

    def ist_date(ts: str):
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(tz).date()

    attempt_ids_by_key: dict[tuple[str, str], set[str]] = {}
    for r in attempts:
        if r["step"] == "1" and not r["cohort"].startswith("E0") and ist_date(r["ts_utc"]) == today:
            attempt_ids_by_key.setdefault((r["cohort"], L.norm_addr(r["recipient"])), set()).add(r["attempt_id"])
    legacy_send_counts: dict[tuple[str, str], int] = {}
    for r in sends:
        if r["step"] == "1" and not r["cohort"].startswith("E0") and ist_date(r["ts_utc"]) == today:
            key = (r["cohort"], L.norm_addr(r["recipient"]))
            legacy_send_counts[key] = legacy_send_counts.get(key, 0) + 1
    legacy_unmatched = sum(
        max(0, count - len(attempt_ids_by_key.get(key, set())))
        for key, count in legacy_send_counts.items()
    )
    return sum(len(ids) for ids in attempt_ids_by_key.values()) + legacy_unmatched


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
    """Commit sends.csv and attempts.csv locally. Never pushes remotely."""
    try:
        L.git(truth, "add", "sends.csv", "attempts.csv")
        L.git(truth, "commit", "-q", "-m", f"sends: {n} accepted")
    except RuntimeError as e:
        print(f"WARNING: could not commit sends.csv/attempts.csv: {e}")
        return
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

    truth = Path(truth) if truth else L.truth_dir()
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    sleep_fn = sleep_fn or _time.sleep
    input_fn = input_fn or input
    app_root = Path(app_root) if app_root else L.APP_ROOT
    rand = rand or random.Random()

    lock_file = None
    if args.live:
        lock_file = open(truth / ".git" / "e1_send.lock", "w", encoding="utf-8")
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_file.close()
            print("REFUSED: another live e1_send run holds the lock; nothing sent.")
            return 2

    try:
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
        try:
            plan, skips = plan_sends(c, sends, events, dnc_rows, now_fn(), args.limit, attempts=attempts)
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
        from leadforge.outreach.deliverer import DispatchAuthorization, SMTPEmailDeliverer

        if deliverer_factory is None:
            deliverer_factory = SMTPEmailDeliverer
        deliverer = deliverer_factory()
        configured_from = L.norm_addr(getattr(deliverer, "from_email", ""))
        if configured_from != fz["sender"]:
            print(f"REFUSED: configured SMTP sender {configured_from!r} != frozen sender {fz['sender']!r}; nothing sent.")
            return 2

        sent = 0
        os.environ["LEADFORGE_SEND_MODE"] = "LIVE"
        try:
            for i, p in enumerate(plan):
                now = now_fn()
                # Atomic 8-gate dispatch-time verification
                if L.stop_active(truth):
                    print("STOP became active; halting.")
                    break
                auth_rec, auth_err = L.validate_launch_authorization(
                    c.id,
                    p.step,
                    list_sha256=fz["list_sha256"],
                    template_hashes=c.template_hashes,
                    truth=truth,
                    now=now,
                )
                if auth_rec is None:
                    print(f"AUTHORIZATION INVALID at dispatch boundary: {auth_err}; halting.")
                    return 2
                if not L.in_window(now, fz):
                    print("send window closed; halting.")
                    break
                current_dnc = L.effective_dnc(L.load_dnc(truth), c.id, truth)
                current_events = L.read_rows(truth / "events.csv")
                if L.permanent_dnc_hit(p.row["email"], current_dnc, events=current_events):
                    print(f"Permanent DNC hit for {p.row['business_id']}; halting.")
                    return 3
                reconcile_errs = _check_reconcile_state(truth, fz, now)
                if reconcile_errs:
                    print(f"Reconcile gate failed at dispatch boundary: {reconcile_errs[0]}; halting.")
                    return 2

                current_attempts = L.read_attempts(truth / "attempts.csv")
                current_sends = L.read_rows(truth / "sends.csv")
                _, _, locked_keys = _unresolved_attempt_keys(current_attempts, current_sends)
                attempt_key = (c.id, str(p.step), p.row["business_id"], L.norm_addr(p.row["email"]))
                if attempt_key in locked_keys:
                    print(f"Attempt lock conflict for {attempt_key}; halting.")
                    return 3

                # Check both cohort freeze cap and launch_auth batch/daily caps
                tz = ZoneInfo(fz["tz"])
                today = now.astimezone(tz).date()
                all_today = sum(
                    1 for r in current_sends
                    if r["cohort"] == c.id
                    and datetime.strptime(r["ts_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(tz).date() == today
                )
                if sent >= int(auth_rec["max_batch_cap"]) or all_today >= min(int(fz["total_per_day"]), int(auth_rec["daily_cap"])):
                    print("Batch or daily cap reached at dispatch boundary; halting.")
                    break
                if p.step == 1 and c.id.startswith("E1"):
                    if _t1_attempt_count_today(current_attempts, current_sends, now, tz) >= min(5, int(fz.get("t1_per_day", 5)), int(auth_rec["daily_cap"])):
                        print("Daily first-touch attempt cap reached at dispatch boundary; halting.")
                        return 3

                attempt_id = f"att_{uuid.uuid4().hex}"
                attempt = {
                    "attempt_id": attempt_id,
                    "ts_utc": "",
                    "cohort": c.id,
                    "business_id": p.row["business_id"],
                    "recipient": L.norm_addr(p.row["email"]),
                    "step": str(p.step),
                    "status": "initiated",
                    "message_id": "",
                    "error_class": "",
                    "error_detail": "",
                }
                try:
                    _append_attempt(truth, attempt, "initiated", now)
                except Exception as e:
                    print(f"ATTEMPT TELEMETRY WRITE FAILED before dispatch: {type(e).__name__}: {e}\nNo network dispatch performed.")
                    return 3

                dispatch_auth = DispatchAuthorization(
                    cohort_id=c.id,
                    launch_id=auth_rec["launch_id"],
                    step=p.step,
                    batch_id=str(auth_rec["batch_id"]),
                    attempt_id=attempt_id,
                    list_sha256=fz["list_sha256"],
                    template_sha256=p.template_sha256,
                    expires_at_utc=L.parse_utc_ts(auth_rec["expires_at_utc"]),
                    stop_inactive=True,
                    dnc_and_prior_ok=True,
                    reconcile_fresh_and_clear=True,
                    attempt_lock_acquired=True,
                    caps_ok=True,
                    in_window_ok=True,
                    preflight_verified=True,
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
                except Exception as e:
                    ambiguous = any(cls.__name__ == "AmbiguousDeliveryError" for cls in type(e).__mro__)
                    try:
                        _append_attempt(
                            truth,
                            attempt,
                            "ambiguous" if ambiguous else "failed",
                            now_fn(),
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
                            "sender": fz["sender"],
                            "template_sha256": p.template_sha256,
                            "body_sha256": L.body_sha256(p.body),
                        },
                    )
                except Exception as e:
                    print(f"LEDGER WRITE FAILED after SMTP acceptance of {msgid} to {p.row['email']}: {e}\nHalting. Reconcile will report it.")
                    return 3

                sent += 1
                print(f"sent T{p.step} to {p.row['email']} ({p.row['business_id']}) {msgid}")
                if i + 1 < len(plan):
                    lo, hi = fz["send_delay_seconds"]
                    delay = rand.uniform(lo, hi)
                    if delay > 0:
                        sleep_fn(delay)
        finally:
            os.environ.pop("LEADFORGE_SEND_MODE", None)
            if sent:
                _git_publish(truth, sent)

        print(f"done: {sent} message(s) sent.")
        return 0
    finally:
        if lock_file is not None:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_UN)
            except Exception:
                pass
            lock_file.close()


if __name__ == "__main__":
    sys.exit(main())
