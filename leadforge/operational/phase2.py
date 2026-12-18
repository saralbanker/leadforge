"""Offline inspected reconciliation and fenced dispatch against an existing SQLite sandbox."""

import argparse
from dataclasses import asdict
import sqlite3
import time

from . import reconcile
from .dispatch import dispatch
from .provider import Provider
from .store import Message, OperationalStore, canonical_json
from .synthetic import MAX_PAYLOAD, decode, digest, read_fixture, write_artifact


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", required=True, help="existing SQLite sandbox")
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("inspect", aliases=["dry-run"])
    inspect.add_argument("--account", help="synthetic .test mailbox address")
    inspect.add_argument("--fixture-socket")
    inspect.add_argument("--fixture-ca")
    inspect.add_argument("--provider-config", help="restricted loopback IMAP profile")
    inspect.add_argument("--output")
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
        if args.command in {"inspect", "dry-run"}:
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
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as error:
        parser.exit(2, f"{error}\n")
    print(canonical_json(result))
    return int(result.get("status", result.get("state")) in {"blocked", "rejected", "ambiguous"}
               or not all(result.get("coverage", {}).values()))


if __name__ == "__main__":
    raise SystemExit(main())
