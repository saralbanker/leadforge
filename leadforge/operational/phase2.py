"""SQLite mail operations, reviewed first-touch scheduling and reconciliation."""

import argparse
import csv
from dataclasses import asdict
import sqlite3
import time

from . import reconcile, scheduler
from .dispatch import dispatch
from .provider import Provider
from .store import Message, OperationalStore, canonical_json
from .synthetic import MAX_PAYLOAD, decode, digest, read_fixture, write_artifact
from .validation import PERMANENT


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", required=True, help="existing SQLite sandbox")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init-sandbox")
    init.add_argument("--daily-cap", type=int, default=scheduler.DEFAULT_CAP)
    commands.add_parser("status")
    for command in ("stop", "resume"):
        commands.add_parser(command).add_argument("--decision", required=True)
    campaign = commands.add_parser("register-campaign")
    campaign.add_argument("--campaign", required=True)
    campaign.add_argument("--sender", required=True)
    campaign.add_argument("--frozen-list", required=True)
    campaign.add_argument("--template", required=True)
    campaign.add_argument("--daily-cap", type=int, default=scheduler.DEFAULT_CAP)
    prepare = commands.add_parser("prepare-batch")
    prepare.add_argument("--draft-db", required=True)
    prepare.add_argument("--draft-id", required=True, action="append")
    prepare.add_argument("--campaign", required=True)
    prepare.add_argument("--launch", required=True)
    prepare.add_argument("--daily-cap", type=int, default=scheduler.DEFAULT_CAP)
    prepare.add_argument("--send-date", help="proposed IST business date (YYYY-MM-DD)")
    prepare.add_argument("--output", required=True)
    launch = commands.add_parser("authorize-batch")
    launch.add_argument("--batch", required=True)
    launch.add_argument("--digest", required=True)
    launch.add_argument("--revision", required=True, type=int)
    launch.add_argument("--decision", required=True)
    tick = commands.add_parser("tick")
    tick.add_argument("--provider-config", required=True)
    suppress = commands.add_parser("suppress")
    suppress.add_argument("--kind", required=True, choices=["email", "domain"])
    suppress.add_argument("--value", required=True)
    suppress.add_argument("--classification", required=True, choices=sorted(PERMANENT))
    suppress.add_argument("--evidence", required=True)
    prior = commands.add_parser("exclude-prior-contact")
    prior.add_argument("--recipient", required=True)
    prior.add_argument("--business")
    prior.add_argument("--evidence", required=True)
    inspect = commands.add_parser("inspect", aliases=["dry-run"])
    inspect.add_argument("--account", help="synthetic .test mailbox address")
    inspect.add_argument("--fixture-socket")
    inspect.add_argument("--fixture-ca")
    inspect.add_argument("--provider-config", help="restricted loopback IMAP profile")
    inspect.add_argument("--output")
    history = commands.add_parser("inspect-history")
    history.add_argument("--provider-config", required=True)
    history.add_argument("--authorization", required=True)
    history.add_argument("--since", required=True)
    history.add_argument("--before", required=True)
    history.add_argument("--output", required=True)
    review = commands.add_parser("review")
    review.add_argument("--inspection", required=True)
    review.add_argument("--output", required=True)
    for command in ("approve", "apply"):
        action = commands.add_parser(command)
        action.add_argument("--review", required=True)
        action.add_argument("--digest", required=True)
        action.add_argument("--revision", type=int, required=True)
        if command == "approve":
            action.add_argument("--decision", required=True)
        else:
            action.add_argument("--approval", type=int, required=True)
    send = commands.add_parser("dispatch")
    send.add_argument("--launch", required=True)
    send.add_argument("--message", required=True, help="approved Message identity as JSON")
    send.add_argument("--payload", required=True, help="exact CRLF-serialized RFC message")
    send.add_argument("--fixture-socket")
    send.add_argument("--fixture-ca")
    send.add_argument("--provider-config", help="restricted loopback SMTP profile")
    args = parser.parse_args(argv)
    store = OperationalStore(args.db)
    deadline = time.monotonic() + reconcile.SCAN_TIMEOUT

    try:
        if args.command == "init-sandbox":
            result = scheduler.status(scheduler.create_sandbox(args.db, daily_cap=args.daily_cap))
        elif args.command == "status":
            result = scheduler.status(store)
        elif args.command in {"stop", "resume"}:
            store.set_stop(args.command == "stop", decision=args.decision)
            result = scheduler.status(store)
        elif args.command == "register-campaign":
            result = scheduler.register_campaign(store, campaign_id=args.campaign, sender=args.sender,
                                                 frozen_list=read_fixture(args.frozen_list, deadline=deadline),
                                                 template=read_fixture(args.template, deadline=deadline),
                                                 daily_cap=args.daily_cap)
        elif args.command == "prepare-batch":
            artifact = scheduler.prepare(store, draft_db=args.draft_db, draft_ids=args.draft_id,
                                         campaign=args.campaign, launch=args.launch, daily_cap=args.daily_cap,
                                         send_date=args.send_date)
            write_artifact(args.output, artifact)
            result = {"reviewed_sha256": digest(artifact), "launch": args.launch}
        elif args.command == "authorize-batch":
            result = scheduler.authorize(store, read_fixture(args.batch, deadline=deadline),
                                         reviewed_sha256=args.digest, expected_revision=args.revision,
                                         decision=args.decision)
        elif args.command == "tick":
            result = scheduler.tick(store, Provider.load(args.provider_config, protocol="smtp"))
        elif args.command == "suppress":
            store.suppress(args.kind, args.value, args.classification, evidence=args.evidence)
            result = scheduler.status(store)
        elif args.command == "exclude-prior-contact":
            store.exclude_prior_contact(args.recipient, evidence=args.evidence, business=args.business)
            result = scheduler.status(store)
        elif args.command == "inspect-history":
            provider = Provider.load(args.provider_config, protocol="imap")
            artifact = reconcile.inspect_history(store, provider=provider, since=args.since, before=args.before,
                                                 authorization=args.authorization)
            write_artifact(args.output, artifact)
            result = {"inspection_sha256": digest(artifact), "coverage": {
                role: folder["complete"] for role, folder in decode(artifact)["folders"].items()
            }}
        elif args.command in {"inspect", "dry-run"}:
            provider = Provider.load(args.provider_config, protocol="imap") if args.provider_config else None
            artifact = reconcile.inspect(store, account=args.account, fixture_socket=args.fixture_socket,
                                         fixture_ca=args.fixture_ca, provider=provider)
            if args.output:
                write_artifact(args.output, artifact)
            inspected = decode(artifact)
            result = {
                "inspection_sha256": digest(artifact), "coverage": inspected["coverage"],
                "base_revision": inspected["base_revision"],
                "unavailable": dict(session=inspected["mailbox"]["unavailable"], folders={
                    role: evidence["unavailable"] for role, evidence in inspected["mailbox"]["folders"].items()
                    if not evidence["complete"]
                }),
            }
        elif args.command == "review":
            artifact = reconcile.review(store, read_fixture(args.inspection, deadline=deadline))
            write_artifact(args.output, artifact)
            proposed = decode(artifact)
            result = {"review_sha256": digest(artifact), "coverage": proposed["coverage"],
                      "base_revision": proposed["inspection"]["base_revision"],
                      "remaining_blockers": [item["id"] for item in proposed["remaining_blockers"]],
                      "effects": {key: len(items) for key, items in proposed["effects"].items()}}
        elif args.command in {"approve", "apply"}:
            raw = read_fixture(args.review, deadline=deadline)
            binding = dict(approved_sha256=args.digest, expected_revision=args.revision)
            if args.command == "approve":
                result = {"approval": reconcile.approve(store, raw, decision=args.decision, **binding)}
            else:
                result = {"status": reconcile.apply(store, raw, approval=args.approval, **binding)}
        else:
            provider = Provider.load(args.provider_config, protocol="smtp") if args.provider_config else None
            identity = Message(**decode(read_fixture(args.message, limit=MAX_PAYLOAD, deadline=deadline)))
            payload = read_fixture(args.payload, limit=MAX_PAYLOAD, deadline=deadline)
            result = asdict(dispatch(store, args.launch, identity, payload, fixture_socket=args.fixture_socket,
                                     fixture_ca=args.fixture_ca, provider=provider))
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, csv.Error, AttributeError) as error:
        parser.exit(2, f"{error}\n")
    print(canonical_json(result))
    outcome = result.get("status", result.get("state"))
    if args.command == "tick":
        outcome = result["dispatch"]["state"] if result["dispatch"] else outcome["state"]
    return int(outcome in {"blocked", "rejected", "ambiguous"}
               or not all(result.get("coverage", {}).values()))


if __name__ == "__main__":
    raise SystemExit(main())
