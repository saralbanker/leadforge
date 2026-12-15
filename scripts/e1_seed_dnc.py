#!/usr/bin/env python3
"""One-off, idempotent seed of the truth repo's dnc.csv from verified historical evidence.

Read-only against the mailbox (IMAP select readonly, BODY.PEEK fetches). Appends only rows not
already present, then commits dnc.csv to the truth repo.

Rows written:
  * every distinct To/Cc/Bcc address in [Gmail]/Sent Mail, minus --own      (PRIOR_SENT)
  * every Final-Recipient of an Action: failed DSN in All Mail               (DSN_FAILED, merged)
  * --unsub addresses                                                        (UNSUBSCRIBED)
  * --domain rows (business domains only; freemail domains are refused)
"""

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import e1_lib as L  # noqa: E402


class _Domain(argparse.Action):
    def __call__(self, parser, ns, values, option_string=None):
        ns.domains.append({"domain": values.strip().lower(), "reason": None})


class _Reason(argparse.Action):
    def __call__(self, parser, ns, values, option_string=None):
        if not ns.domains or ns.domains[-1]["reason"] is not None:
            parser.error("--reason must follow a --domain")
        ns.domains[-1]["reason"] = values


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--own", action="append", default=[], help="address to exclude from DNC (sender, seed mailboxes)")
    ap.add_argument("--domain", action=_Domain, help="business domain to block (freemail refused)")
    ap.add_argument("--reason", action=_Reason, help="reason for the preceding --domain")
    ap.add_argument("--unsub", action="append", default=[], help="address that unsubscribed")
    ap.add_argument("--dry-run", action="store_true", help="print what would be written, change nothing")
    ap.set_defaults(domains=[])
    return ap


def build_rows(sent_msgs, dsn_msgs, own, unsub, domains):
    """Pure: returns {(kind, value): {"reasons": [...], "source": str}} in deterministic order."""
    own = {L.norm_addr(a) for a in own}
    rows = {}

    def add(kind, value, reason, source):
        r = rows.setdefault((kind, value), {"reasons": [], "source": source})
        if reason not in r["reasons"]:
            r["reasons"].append(reason)

    for m in sent_msgs:
        for a in L.all_recipients(m):
            if a not in own:
                add("email", a, "PRIOR_SENT", "sent_mailbox")
    for m in dsn_msgs:
        dsn = L.parse_dsn(m)
        if dsn and dsn["action"] == "failed":
            for a in dsn["recipients"]:
                if a not in own:
                    add("email", a, "DSN_FAILED", "dsn")
    for a in unsub:
        add("email", L.norm_addr(a), "UNSUBSCRIBED", "founder")
    for d in domains:
        add("domain", d["domain"], d["reason"], "founder")
    return dict(sorted(rows.items()))


def main(argv=None, source=None, truth=None):
    args = build_parser().parse_args(argv)
    for d in args.domains:
        if d["reason"] is None:
            print(f"--domain {d['domain']} needs a --reason", file=sys.stderr)
            return 2
        if L.is_freemail(d["domain"]):
            print(f"refused: {d['domain']} is a freemail domain; block individual addresses with --unsub", file=sys.stderr)
            return 2
    if source is None or truth is None:
        print("Legacy DNC publication is quarantined; use the SQLite sandbox adapter", file=sys.stderr)
        return 2
    truth = Path(truth)
    dnc_path = truth / "dnc.csv"
    if not dnc_path.exists():
        print(f"{dnc_path} not found; initialise the truth repo first", file=sys.stderr)
        return 2

    sent = source.fetch_messages("[Gmail]/Sent Mail", header_fields=("TO", "CC", "BCC"))
    dsn = source.fetch_messages("[Gmail]/All Mail", ("FROM", "mailer-daemon"))

    wanted = build_rows(sent, dsn, args.own, args.unsub, args.domains)
    existing = {(r["kind"], r["value"].strip().lower()) for r in L.read_rows(dnc_path)}
    new = {k: v for k, v in wanted.items() if k not in existing}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    n_email = sum(1 for k in new if k[0] == "email")
    n_dom = sum(1 for k in new if k[0] == "domain")
    print(f"mailbox: {len(sent)} sent messages, {len(dsn)} mailer-daemon messages")
    print(f"dnc.csv: {len(existing)} existing rows; {len(new)} new ({n_email} email, {n_dom} domain)")
    if args.dry_run:
        for (kind, value), v in new.items():
            print(f"  would add {kind},{value},{';'.join(v['reasons'])}")
        return 0
    if new:
        with L.truth_lock(truth, blocking=True, timeout_seconds=10.0):
            existing_rows = L.read_rows(dnc_path)
            existing_keys = {(r["kind"], r["value"].strip().lower()) for r in existing_rows}
            to_add = [
                {
                    "kind": kind,
                    "value": value,
                    "reason": ";".join(v["reasons"]),
                    "source": v["source"],
                    "added_utc": now,
                }
                for (kind, value), v in new.items()
                if (kind, value) not in existing_keys
            ]
            if to_add:
                L.atomic_publish_files(truth, {"dnc.csv": L.render_csv_bytes(L.DNC_COLS, existing_rows + to_add)})
                L.git_commit_owned(truth, ["dnc.csv"], f"dnc: seed {len(to_add)} rows ({n_email} email, {n_dom} domain)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
