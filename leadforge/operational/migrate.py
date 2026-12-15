"""Build an inactive operational candidate from exact evidence bytes."""

import argparse
from contextlib import closing
import csv
from datetime import datetime
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import subprocess

from scripts import e1_lib as legacy
from scripts.reconstruct_db_from_truth import LIST_COLS

from .database import VERSION, connect, initialize, publish_new, schema_inputs, transaction, validate
from .store import canonical_json, require
from .validation import HEX, MESSAGE_ID, PERMANENT, email, suppression_key

MANDATORY = {"epoch.txt", "decisions.md", "reconcile_state.json", "attempts.csv", "sends.csv", "events.csv", "dnc.csv"}
AUDIT = "evidence/independent-v1-v3.md"
ENHANCED_FAILURE = re.compile(r"5\.\d{1,3}\.\d{1,3}")
ID = re.compile(r"[^\s\x00-\x1f\x7f]+")


def digest(data):
    return sha256(data).hexdigest()


def git_inputs(repo, commit):
    """Read committed blobs by object ID, independent of worktree and moving refs."""
    require(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit), "Full truth commit required")

    def git(*args):
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(repo), *args], timeout=20,
        )

    require(git("rev-parse", "--verify", f"{commit}^{{commit}}").decode().strip() == commit,
            "Expected exact truth commit")
    inputs = {}
    for entry in git("ls-tree", "-rz", commit).split(b"\0"):
        if not entry:
            continue
        meta, raw_path = entry.split(b"\t", 1)
        mode, kind, oid = meta.split()
        require(kind == b"blob" and mode in {b"100644", b"100755"}, "Unsupported historical tree entry")
        path = raw_path.decode("utf-8")
        inputs[path] = git("cat-file", "blob", oid.decode("ascii"))
    return inputs


def strict_csv(inputs, path, fields):
    raw = inputs[path].decode("utf-8")
    require("\0" not in raw, f"{path}: NUL in CSV")
    reader = csv.reader(io.StringIO(raw, newline=""), strict=True)
    require(next(reader, None) == fields, f"{path}: invalid header")
    for number, values in enumerate(reader, 2):
        require(len(values) == len(fields), f"{path}:{number}: malformed row")
        yield number, dict(zip(fields, values, strict=True))


def utc(raw):
    require(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:Z|\+00:00)", raw), "Invalid UTC timestamp")
    return int(datetime.fromisoformat(raw).timestamp())


def _identity(value):
    require(ID.fullmatch(value), "Missing or malformed identity")
    return value


def message_id(raw):
    val = raw.strip()
    if val.startswith("<") and val.endswith(">"):
        val = val[1:-1]
    require(MESSAGE_ID.fullmatch(val), "Malformed Message-ID")
    return val


def step(raw, optional=False):
    if optional and raw == "":
        return None
    require(type(raw) in {str, int} and str(raw) in {"1", "2", "3"}, "Invalid outreach step")
    return int(raw)


def hex_digest(raw):
    require(HEX.fullmatch(raw), "Invalid SHA-256 digest")
    return raw


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        require(name not in result, f"Duplicate JSON key {name}")
        result[name] = value
    return result


def json_object(raw):
    def invalid(value):
        raise ValueError(f"Invalid JSON constant {value}")

    obj = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=invalid)
    require(isinstance(obj, dict), "Expected JSON object")
    return obj


def _control(inputs):
    epoch = utc(inputs["epoch.txt"].decode().strip())
    stop = None
    invalidated = []
    structured = []
    cmp34 = []
    for number, line in enumerate(inputs["decisions.md"].decode().splitlines(), 1):
        if line.startswith(("STOP:", "RESUME:")):
            action, rest = line.split(":", 1)
            utc(rest.strip().split(maxsplit=1)[0] if rest.strip() else "")
            stop = action == "STOP"
        elif line.startswith("INVALIDATE_LAUNCH:"):
            match = re.fullmatch(r"INVALIDATE_LAUNCH:\s+prior_to=(\S+)(?:\s+.+)?", line)
            require(match, "Malformed launch invalidation")
            invalidated.append(utc(match[1]))
        elif line.startswith("LAUNCH_AUTH:"):
            structured.append(json_object(line.partition(":")[2]))
        elif line.startswith("LAUNCH:"):
            require(line.partition(":")[2].strip(), "Empty historical launch record")
            if "E1_STAGE1" in line and "BATCH:2" in line:
                cmp34.append(f"decisions.md:{number}")
    require(stop is True and invalidated and max(invalidated) >= epoch,
            "Active STOP and historical launch invalidation required")
    if "authorizations.jsonl" in inputs:
        structured.extend(json_object(line) for line in inputs["authorizations.jsonl"].decode().splitlines()
                          if line.strip())
    known = {}
    for auth in structured:
        key = _identity(auth["launch_id"])
        require(key not in known or known[key] == auth, "Conflicting historical launch identity")
        known[key] = auth
        for field in ("cohort_id", "batch_id"):
            _identity(auth[field])
        require(utc(auth["issued_at_utc"]) < utc(auth["expires_at_utc"]), "Invalid launch timestamps")
        hex_digest(auth["list_sha256"])
        steps = auth["steps"]
        require(isinstance(steps, list) and steps and len(set(steps)) == len(steps), "Invalid launch steps")
        for value in steps:
            st = step(value)
            hashes = auth["template_hashes"]
            hex_digest(hashes.get(f"t{st}") or hashes.get(str(st)) or hashes.get(f"t{st}_sha256") or "")
        for field in ("max_batch_cap", "daily_cap"):
            require(type(auth[field]) is int and auth[field] > 0, "Invalid historical launch cap")
        legacy.parse_ist_window(auth["allowed_window_ist"])
    rec = json_object(inputs["reconcile_state.json"])
    require(utc(rec["epoch"]) == epoch and utc(rec["ts_utc"]) >= epoch, "Invalid reconciliation epoch")
    require(isinstance(rec["mismatches"], list), "Invalid reconciliation mismatches")
    for key in ("sent_checked", "ledger_rows", "blocking_quarantine", "new_events"):
        require(type(rec[key]) is int and rec[key] >= 0, f"Invalid reconciliation field {key}")
    return max(invalidated), rec, cmp34


def _projection(db, table, row):
    cols = ",".join(row)
    marks = ",".join("?" for _ in row)
    db.execute(f"INSERT INTO {table}({cols}) VALUES ({marks})", tuple(row.values()))


def _prior(db, rcpt, source, *, biz=None, cohort=None, touch=None, ts=None):
    _projection(db, "prior_contacts", {
        "recipient": rcpt, "domain": rcpt.rsplit("@", 1)[1], "source": source,
        "business_id": biz, "cohort": cohort, "last_step": touch, "last_ts_utc": ts,
    })


def _cohorts(db, inputs, timestamp):
    paths = sorted(p for p in inputs if p.startswith("cohorts/") and p.endswith(".list.csv"))
    for name, raw in inputs.items():
        if name.startswith("cohorts/") and name.endswith(".md") and b"```freeze" in raw:
            if name.removesuffix(".md") + ".list.csv" not in inputs:
                require(name == "cohorts/E1.md" and b"n: <fill>" in raw and b"SKELETON: NOT FROZEN" in raw,
                        f"{name}: frozen cohort list missing")
    for path in paths:
        cohort = _identity(path.split("/", 1)[1].removesuffix(".list.csv"))
        freeze_path = f"cohorts/{cohort}.md"
        raw = inputs[freeze_path]
        body = re.findall(r"^\x60\x60\x60freeze[ \t]*\n(.*?)^\x60\x60\x60[ \t]*$", raw.decode(), re.M | re.S)
        require(len(body) == 1, f"{freeze_path}: exactly one freeze block required")
        keys = [line.split(":", 1)[0].strip() for line in body[0].splitlines()
                if line.strip() and not line.lstrip().startswith("#")]
        require(len(keys) == len(set(keys)), f"{freeze_path}: duplicate freeze key")
        fz = legacy.parse_freeze_bytes(raw, freeze_path)
        rows = list(strict_csv(inputs, path, LIST_COLS))
        require(fz["cohort"] == cohort and fz["n"] == len(rows) > 0 and fz["list_sha256"] == digest(inputs[path]),
                f"{path}: contradicts freeze identity, size or digest")
        require(fz["window_start"] < fz["window_end"] and 0 < fz["t1_per_day"] <= fz["total_per_day"]
                and 0 < fz["max_reconcile_age_hours"] <= 24
                and min(fz["t2_offset_days"], fz["t3_offset_days"]) >= 0, f"{freeze_path}: invalid policy")
        for touch in (1, 2, 3):
            require(fz[f"t{touch}_sha256"] == digest(inputs[f"templates/{cohort}_T{touch}.txt"]),
                    f"{freeze_path}: template digest mismatch")
        _projection(db, "cohorts", {
            "cohort_id": cohort, "status": "FROZEN_IMPORTED", "list_sha256": fz["list_sha256"],
            "sender": email(fz["sender"]), "tz": fz["tz"], "window_start": fz["window_start"].strftime("%H:%M"),
            "window_end": fz["window_end"].strftime("%H:%M"), "t1_per_day": fz["t1_per_day"],
            "total_per_day": fz["total_per_day"], "imported_at_utc": timestamp,
        })
        recipients = set()
        for _, row in rows:
            biz, rcpt = _identity(row["business_id"]), email(row["email"])
            require(rcpt not in recipients and row["company"].strip(), f"{path}: conflicting member")
            require(row["export_flag"] in {"0", "1"} and row["prior_contacted"] in {"0", "1"},
                    f"{path}: invalid member flags")
            recipients.add(rcpt)
            member = {key: value for key, value in row.items() if key != "name_provenance_url"}
            _projection(db, "cohort_members", {**member, "id": f"{cohort}:{biz}", "cohort_id": cohort, "email": rcpt})


def _send_rows(db, inputs):
    sent = {}
    for line, row in strict_csv(inputs, "sends.csv", legacy.SENDS_COLS):
        mid = message_id(row["message_id"])
        require(mid not in sent, "Duplicate historical send Message-ID")
        ts, rcpt = utc(row["ts_utc"]), email(row["recipient"])
        cohort, touch = _identity(row["cohort"]), step(row["step"], optional=True)
        biz = _identity(row["business_id"]) if row["business_id"] else None
        if cohort not in {"MANUAL", "PRE"}:
            require(biz and touch and row["template_sha256"], "Campaign send lacks frozen identity")
        sender = email(row["sender"])
        template = hex_digest(row["template_sha256"]) if row["template_sha256"] else None
        if row["body_sha256"]:
            hex_digest(row["body_sha256"])
        thread = message_id(row["in_reply_to"]) if row["in_reply_to"] else None
        _projection(db, "dispatch_sends", {**row, "recipient": rcpt})
        db.execute("INSERT INTO messages VALUES (?,NULL,?,?,?,?,?,NULL,?,?,?,1)",
                   (mid, biz, rcpt, touch, sender, template, thread, row["subject"] or None,
                    row["body_sha256"] or None))
        source = f"sends.csv:{line}"
        db.execute("INSERT INTO acceptances VALUES (?,?,?)", (mid, ts, source))
        _prior(db, rcpt, source, biz=biz, cohort=cohort, touch=touch, ts=row["ts_utc"])
        sent[mid] = ((cohort, biz, rcpt, touch), sender, template, ts)
    return sent


def _attempt_rows(db, inputs, sends):
    attempts = {}
    owners = {}
    for line, row in strict_csv(inputs, "attempts.csv", legacy.ATTEMPTS_COLS):
        aid, ts = _identity(row["attempt_id"]), utc(row["ts_utc"])
        identity = (_identity(row["cohort"]), _identity(row["business_id"]), email(row["recipient"]), step(row["step"]))
        status = row["status"]
        previous = attempts.get(aid)
        legacy.validate_attempt_transition(previous["status"] if previous else None, status)
        mid = message_id(row["message_id"]) if row["message_id"] else None
        started = ts
        if previous:
            require(previous["identity"] == identity and ts >= previous["ts"], "Conflicting historical attempt")
            require(not (mid and previous["mid"]) or mid == previous["mid"], "Attempt Message-ID changed")
            mid = mid or previous["mid"]
            started = previous["started"]
        if mid:
            require(owners.setdefault(mid, aid) == aid, "Message-ID shared by historical attempts")
            require(mid not in sends or sends[mid][0] == identity, "Send and attempt identities conflict")
        require(status not in {"accepted", "reconciled_sent"} or mid, "Accepted attempt lacks Message-ID")
        _projection(db, "dispatch_attempts", {**row, "recipient": identity[2]})
        attempts[aid] = dict(identity=identity, status=status, mid=mid, ts=ts, started=started,
                             raw_ts=row["ts_utc"], source=f"attempts.csv:{line}")
    if "reservations.jsonl" in inputs:
        reservations = set()
        for line, raw in enumerate(inputs["reservations.jsonl"].decode().splitlines(), 1):
            if not raw.strip():
                continue
            obj = json_object(raw)
            aid = _identity(obj["attempt_id"])
            require(aid not in reservations, "Duplicate historical reservation")
            reservations.add(aid)
            identity = (_identity(obj["cohort_id"]), _identity(obj["business_id"]), email(obj["recipient"]),
                        step(obj["step"]))
            mid, ts = message_id(obj["message_id"]), utc(obj["created_at_utc"])
            sender, template = email(obj["sender"]), hex_digest(obj["template_sha256"])
            for key in ("launch_id", "batch_id"):
                _identity(obj[key])
            for key in ("list_sha256", "body_sha256"):
                hex_digest(obj[key])
            require(owners.setdefault(mid, aid) == aid, "Historical reservation Message-ID conflict")
            require(mid not in sends or sends[mid][:3] == (identity, sender, template),
                    "Reservation conflicts with send evidence")
            if aid in attempts:
                existing = attempts[aid]
                require(existing["identity"] == identity and existing["mid"] in {None, mid}
                        and ts <= existing["started"], "Reservation conflicts with attempt evidence")
                existing["mid"] = mid
                existing.update(sender=sender, template=template, subject=obj["subject"],
                                body_sha256=obj["body_sha256"])
            else:
                attempts[aid] = dict(identity=identity, status="quarantined", mid=mid, ts=ts, started=ts,
                                     raw_ts=obj["created_at_utc"], source=f"reservations.jsonl:{line}",
                                     sender=sender, template=template, subject=obj["subject"],
                                     body_sha256=obj["body_sha256"])
    for aid, rec in attempts.items():
        cohort, biz, rcpt, touch = rec["identity"]
        mid, status, source = rec["mid"], rec["status"], rec["source"]
        accepted = status in {"accepted", "reconciled_sent"}
        rejected = status in {"failed", "reconciled_rejected"}
        require(not rejected or mid not in sends, "Rejection contradicts historical send evidence")
        if mid and mid not in sends:
            db.execute("INSERT INTO messages VALUES (?,NULL,?,?,?,?,?,NULL,NULL,?,?,1)",
                       (mid, biz, rcpt, touch, rec.get("sender"), rec.get("template"),
                        rec.get("subject"), rec.get("body_sha256")))
            if accepted:
                db.execute("INSERT INTO acceptances VALUES (?,?,?)", (mid, rec["ts"], source))
                _prior(db, rcpt, source, biz=biz, cohort=cohort, touch=touch, ts=rec["raw_ts"])
        state = "accepted" if accepted else "rejected" if rejected else "quarantined"
        db.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?,?,1)",
                   (aid, mid, cohort, biz, rcpt, touch, state, rec["started"], rec["ts"]))
        if state == "quarantined":
            _prior(db, rcpt, source, biz=biz, cohort=cohort, touch=touch, ts=rec["raw_ts"])
            _quarantine(db, f"attempt:{aid}", f"Unresolved historical outcome ({status})", source)


def _quarantine(db, key, detail, source):
    db.execute("INSERT INTO quarantine(id,detail,source) VALUES (?,?,?)", (key, detail, source))


def _suppression(db, kind, value, classification, reason, source, timestamp, detail):
    db.execute(
        """INSERT INTO permanent_suppressions(kind,value,classification,raw_reason,source,added_utc,detail)
           VALUES (?,?,?,?,?,?,?) ON CONFLICT(kind,value,classification) DO NOTHING""",
        (kind, value, classification, reason, source, timestamp, detail),
    )


def _events_and_exclusions(db, inputs, sends):
    for line, row in strict_csv(inputs, "events.csv", legacy.EVENTS_COLS):
        key, status = _identity(row["event_id"]), row["event_type"]
        if "@" in key or key.startswith("<"):
            key = message_id(key)
        require(status in legacy.EVENT_TYPES, "Unsupported historical mailbox event")
        utc(row["ts_utc"])
        rcpt = email(row["recipient"]) if row["recipient"] else ""
        match = message_id(row["matched_message_id"]) if row["matched_message_id"] else None
        _projection(db, "mailbox_events", {**row, "event_id": key, "recipient": rcpt})
        source = f"events.csv:{line}"
        if status == "DSN_FAILED" and ENHANCED_FAILURE.fullmatch(row["dsn_status"]):
            if (row["dsn_action"] == "failed" and match in sends and rcpt == sends[match][0][2]
                    and row["business_id"] == (sends[match][0][1] or "") and row["matched_by"]):
                _suppression(db, "email", rcpt, "HARD_BOUNCE_5XX", f"DSN_FAILED:{row['dsn_status']}",
                             source, row["ts_utc"], "unattributed SMTP rejection")
            else:
                _quarantine(db, f"event:{key}", "Unverified permanent-failure correlation", source)
        elif status in {"AMBIGUOUS_REPLY", "UNCLASSIFIED_DSN", "UNMATCHED_DSN", "DSN_FAILED"}:
            _quarantine(db, f"event:{key}", f"Unresolved historical {status}", source)
    seen = {}
    raw_keys = set()
    aliases = {"UNSUBSCRIBED": "UNSUBSCRIBE", "DSN_FAILED": "HARD_BOUNCE_5XX"}
    for line, row in strict_csv(inputs, "dnc.csv", legacy.DNC_COLS):
        kind, reason, ts = row["kind"], row["reason"], row["added_utc"]
        value = suppression_key(kind, row["value"])
        raw_key = (kind, row["value"])
        facts = (reason, row["source"], ts)
        require(raw_key not in raw_keys and seen.setdefault((kind, value), facts) == facts,
                "Conflicting DNC identity")
        raw_keys.add(raw_key)
        require(kind != "domain" or not legacy.is_freemail(value), "Freemail domain-wide suppression")
        utc(ts)
        require(row["source"].strip(), "DNC row lacks provenance")
        source = f"dnc.csv:{line}"
        tokens = {token.strip() for token in reason.split(";")}
        if "PRIOR_SENT" in tokens:
            require(kind == "email", "Prior-contact evidence lacks specific recipient")
            _prior(db, value, source, ts=ts)
        for token in sorted(tokens - {"PRIOR_SENT"}):
            classification = aliases.get(token, token)
            require(classification in PERMANENT, "Unsupported historical DNC reason")
            _suppression(db, kind, value, classification, reason, source, ts, "historical ledger")
    if "seed_exceptions.csv" in inputs:
        for _, row in strict_csv(inputs, "seed_exceptions.csv", legacy.SEED_EXC_COLS):
            email(row["value"])
            utc(row["added_utc"])
            require(row["authorised_by"].strip() and row["decision_ref"].strip(), "Invalid historical seed exception")
    if "outcomes.csv" in inputs:
        for _, row in strict_csv(inputs, "outcomes.csv", legacy.OUTCOMES_COLS):
            _identity(row["business_id"])
            utc(row["labelled_utc"])


def migrate(inputs, truth_commit, target):
    """Use a single immutable byte snapshot. An existing matching candidate is a no-op."""
    inputs = dict(inputs)
    require(MANDATORY <= inputs.keys(), f"Missing truth inputs: {sorted(MANDATORY - inputs.keys())}")
    schemas = schema_inputs()
    pinned = {f"truth/{name}": raw for name, raw in inputs.items() if name != AUDIT}
    if AUDIT in inputs:
        pinned[AUDIT] = inputs[AUDIT]
    pinned.update({f"schema/{name}": raw for name, raw in schemas.items()})
    hashes = {name: digest(raw) for name, raw in sorted(pinned.items())}
    identity = {"schema_version": VERSION, "truth_commit": truth_commit, "inputs_sha256": hashes}
    identity["input_set_sha256"] = digest(canonical_json(identity).encode())
    invalidated, rec, cmp34 = _control(inputs)
    target = Path(target)
    try:
        with publish_new(target) as staged:
            with closing(connect(staged)) as db:
                initialize(db, schemas, mode="candidate", invalidated_through=invalidated)
                with transaction(db):
                    db.executemany("INSERT INTO source_inputs VALUES (?,?,?)",
                                   ((name, hashes[name], pinned[name]) for name in hashes))
                    _cohorts(db, inputs, rec["ts_utc"])
                    sends = _send_rows(db, inputs)
                    _attempt_rows(db, inputs, sends)
                    _events_and_exclusions(db, inputs, sends)
                    if cmp34:
                        _quarantine(db, "CMP-34", "E1_STAGE1 Batch 2 transmission evidence is incomplete",
                                    ", ".join(cmp34 + ([AUDIT] if AUDIT in inputs else [])))
                    if rec["blocking_quarantine"] or rec["mismatches"]:
                        _quarantine(db, "historical-reconciliation",
                                    "Historical reconciliation reports unresolved blockers", "reconcile_state.json")
                    db.execute(
                        "INSERT INTO operational_events VALUES (1,'HISTORICAL_IMPORT',?,?)",
                        (invalidated, canonical_json({"STOP": True, "historical_launches_invalidated": True,
                                                     "input_set_sha256": identity["input_set_sha256"]})),
                    )
                    old_scan_at = utc(rec["ts_utc"])
                    db.execute(
                        """INSERT INTO reconciliations VALUES
                           ('historical-import',1,?,?,'blocked',?,?,?)""",
                        (old_scan_at, old_scan_at, digest(inputs["reconcile_state.json"]),
                         inputs["reconcile_state.json"],
                         canonical_json({"reported": rec, "coverage_verified": False,
                                         "source": "truth/reconcile_state.json"})),
                    )
                    db.execute(
                        """UPDATE control SET revision=1,launch_epoch=1,
                               current_reconciliation='historical-import' WHERE id=1"""
                    )
                    counts = {
                        table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                        for table in ("cohorts", "cohort_members", "mailbox_events", "dispatch_attempts", "attempts",
                                      "dispatch_sends", "acceptances", "prior_contacts", "permanent_suppressions",
                                      "quarantine", "launch_authorizations", "source_inputs")
                    }
                    manifest = {**identity, "counts": counts, "validation": {"integrity_check": "ok",
                                                                            "foreign_key_check": []}}
                    db.execute("INSERT INTO migration_manifest VALUES (1,?)", (canonical_json(manifest),))
                validate(db)
        return manifest
    except FileExistsError:
        with closing(connect(target, readonly=True)) as db:
            validate(db)
            row = db.execute("SELECT manifest FROM migration_manifest WHERE id=1").fetchone()
            require(row and json_object(row[0]).get("input_set_sha256") == identity["input_set_sha256"],
                    "Destination exists with different historical inputs")
            state = db.execute("SELECT mode, stopped FROM control WHERE id=1").fetchone()
            require(tuple(state) == ("candidate", 1), "Existing database is outside the candidate hold")
            actual = {r["path"]: digest(r["content"]) for r in db.execute("SELECT path,content FROM source_inputs")}
            require(actual == hashes, "Existing candidate evidence differs from pinned inputs")
            return json_object(row[0])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--truth-repo", required=True, type=Path)
    parser.add_argument("--truth-commit", required=True)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--audit-evidence", type=Path)
    parser.add_argument("--audit-sha256")
    args = parser.parse_args()
    require(not args.destination.resolve().is_relative_to(args.truth_repo.resolve()),
            "Candidate must be outside the truth repository")
    inputs = git_inputs(args.truth_repo, args.truth_commit)
    if args.audit_evidence or args.audit_sha256:
        require(args.audit_evidence and args.audit_sha256 and AUDIT not in inputs, "Explicit audit path and pin required")
        raw = args.audit_evidence.read_bytes()
        require(digest(raw) == args.audit_sha256, "Audit evidence hash mismatch")
        inputs[AUDIT] = raw
    manifest = migrate(inputs, args.truth_commit, args.destination)
    print(json.dumps(manifest, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
