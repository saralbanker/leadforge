#!/usr/bin/env python3
"""Unattended send-day routine for one frozen cohort (run by a systemd timer).

  1. e1_reconcile.py must exit 0 (no mismatches, no blocking quarantine).
  2. Live pre-flight must pass (freeze, hashes, STOP, LAUNCH_AUTH, gate hygiene, DNC) and window open.
  3. The plan is checked: with --expect N, exactly N first touches and no skipped business.
  4. Only then e1_send.py --live runs with confirmation `SEND <planned count>`.
  5. e1_reconcile.py runs again so new sends are verified against Sent folder.

Exit codes: 0 sent or nothing due, 2 refused by a check (nothing sent), 3 send or ledger failure.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import e1_lib as L  # noqa: E402
import e1_send as S  # noqa: E402

SCRIPTS = Path(__file__).resolve().parent


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}", flush=True)


def run(args, stdin=None) -> int:
    log("$ " + " ".join(args))
    p = subprocess.run([sys.executable, *args], input=stdin, capture_output=True, text=True, cwd=SCRIPTS.parent)
    for line in (p.stdout + p.stderr).splitlines():
        print("    " + line, flush=True)
    log(f"exit {p.returncode}")
    return p.returncode


def reconcile() -> int:
    return run([str(SCRIPTS / "e1_reconcile.py")])


def check_plan(cohort: str, expect, truth: Path, now: datetime):
    """Return (planned count, [problems]). Any problem means: do not send."""
    c, errors = S.preflight(truth, cohort, now, True, L.APP_ROOT)
    if errors:
        return 0, errors
    if not L.in_window(now, c.fz):
        return 0, ["outside the frozen send window"]
    try:
        attempts = L.read_attempts(truth / "attempts.csv")
        seed_exc = L.load_seed_exceptions(truth) if cohort.startswith("E0") else set()
        reservations = L.load_reservations(truth)
        auth_rec, _ = L.validate_launch_authorization(
            cohort,
            1,
            list_sha256=c.fz["list_sha256"],
            template_hashes=c.template_hashes,
            truth=truth,
            now=now,
            sender=c.fz["sender"],
        )
        plan, skips = S.plan_sends(
            c,
            L.read_rows(truth / "sends.csv"),
            L.read_rows(truth / "events.csv"),
            L.effective_dnc(L.load_dnc(truth), cohort, truth),
            now,
            attempts=attempts,
            seed_exceptions=seed_exc,
            auth_rec=auth_rec,
            reservations=reservations,
        )
    except S.Refused as e:
        return 0, [str(e)]
    for p in plan:
        log(f"  planned T{p.step} {p.row['business_id']}")
    for biz, why in skips:
        log(f"  skip {biz}: {why}")
    problems = []
    if expect is not None:
        if len(plan) != expect or any(p.step != 1 for p in plan):
            problems.append(
                f"expected exactly {expect} first touches, plan has {len(plan)} message(s) "
                f"(steps {sorted({p.step for p in plan})})"
            )
        if skips:
            problems.append(f"{len(skips)} business(es) skipped on a first send day")
    return len(plan), problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cohort", required=True)
    ap.add_argument("--expect", type=int, help="first send day: require exactly N first touches and no skips")
    ap.add_argument("--reconcile-only", action="store_true")
    args = ap.parse_args(argv)
    truth = L.truth_dir()
    log(f"=== e1_day {args.cohort}{' reconcile-only' if args.reconcile_only else ''}")

    rc = reconcile()
    if args.reconcile_only:
        return rc
    if rc != 0:
        log("REFUSED: reconcile did not exit 0; nothing sent.")
        return 2

    n, problems = check_plan(args.cohort, args.expect, truth, datetime.now(timezone.utc))
    if problems:
        log("REFUSED; nothing sent:")
        for p in problems:
            log("  " + p)
        return 2
    if n == 0:
        log("nothing due; nothing sent.")
        return 0

    log(f"all checks passed; live send of {n} message(s)")
    rc = run([str(SCRIPTS / "e1_send.py"), "--cohort", args.cohort, "--live"], stdin=f"SEND {n}\n")
    after = reconcile()
    if after != 0:
        log("WARNING: post-send reconcile did not exit 0; the next send will refuse until it is resolved.")
    log(f"=== done (e1_send exit {rc})")
    return rc


if __name__ == "__main__":
    sys.exit(main())
