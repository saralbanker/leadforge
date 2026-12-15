"""Shared helpers for the E-1 tooling (e1_seed_dnc, e1_reconcile, e1_send, e1_day).

Pure functions plus thin git/env/IMAP-readonly helpers. No LeadForge runtime
DB writes: the truth repo (CSV files, cohort freeze files, decisions.md) is
the single authoritative ledger.
"""

from __future__ import annotations

import csv
import email
import fcntl
import hashlib
import imaplib
import io
import json
import os
import re
import shutil
import ssl
import stat
import subprocess
import time as _time
import uuid
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from email.message import Message
from email.utils import getaddresses, parseaddr
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

APP_ROOT = Path(os.environ.get("LEADFORGE_APP_ROOT", Path(__file__).resolve().parent.parent))

SENDS_COLS = [
    "ts_utc", "cohort", "business_id", "recipient", "step", "message_id",
    "in_reply_to", "subject", "sender", "template_sha256", "body_sha256",
]
ATTEMPTS_COLS = [
    "attempt_id", "ts_utc", "cohort", "business_id", "recipient", "step",
    "status", "message_id", "error_class", "error_detail",
]
EVENTS_COLS = [
    "event_id", "ts_utc", "event_type", "business_id", "recipient",
    "matched_message_id", "matched_by", "dsn_action", "dsn_status",
    "from_addr", "subject", "note",
]
OUTCOMES_COLS = [
    "business_id", "tier", "labelled_utc", "contact_type", "export_flag",
    "prior_contacted", "touch_of_first_response", "verbatim", "founder_minutes",
]
DNC_COLS = ["kind", "value", "reason", "source", "added_utc"]

EVENT_TYPES = {
    "REPLY", "UNSUBSCRIBE", "NEGATIVE_REPLY", "AMBIGUOUS_REPLY", "AUTO_REPLY",
    "DSN_FAILED", "DSN_DELAYED", "DSN_OTHER", "UNCLASSIFIED_DSN",
    "UNMATCHED", "UNMATCHED_DSN", "MANUAL_SENT",
}
REPLY_EVENT_TYPES = {"REPLY", "UNSUBSCRIBE", "NEGATIVE_REPLY", "AMBIGUOUS_REPLY"}
STOP_EVENT_TYPES = {"DSN_FAILED"} | REPLY_EVENT_TYPES

ATTEMPT_STATUSES = frozenset({
    "initiated",
    "accepted",
    "ambiguous",
    "failed",
    "quarantined",
    "reconciled_sent",
    "reconciled_rejected",
})
UNRESOLVED_ATTEMPT_STATUSES = frozenset({"initiated", "ambiguous", "quarantined"})
ALLOWED_ATTEMPT_TRANSITIONS: dict[str | None, frozenset[str]] = {
    None: frozenset({"initiated"}),
    "initiated": frozenset({"accepted", "ambiguous", "failed", "quarantined", "reconciled_sent", "reconciled_rejected"}),
    "ambiguous": frozenset({"quarantined", "reconciled_sent", "reconciled_rejected"}),
    "quarantined": frozenset({"reconciled_sent", "reconciled_rejected"}),
    "accepted": frozenset({"reconciled_sent"}),
    "failed": frozenset(),
    "reconciled_sent": frozenset(),
    "reconciled_rejected": frozenset(),
}
RESERVATIONS_FILE = "reservations.jsonl"
TRANSACTION_MARKER = ".leadforge_transaction.json"
TRANSACTION_STAGING = ".leadforge_transactions"

PERMANENT_DNC_REASONS = frozenset({
    "UNSUBSCRIBED", "UNSUBSCRIBE", "NEGATIVE_REPLY", "DSN_FAILED",
    "HARD_BOUNCE_5XX", "PRE_POSITIVE", "INVALID_DOMAIN",
    "FABRICATED_ADDRESS", "MANUAL_DNC",
})

FREEMAIL_DOMAINS = frozenset("""
gmail.com googlemail.com yahoo.com yahoo.in yahoo.co.in ymail.com rediffmail.com hotmail.com
outlook.com live.com msn.com mail.com aol.com icloud.com proton.me protonmail.com zoho.com
zohomail.in gmx.com
""".split())

FREEZE_KEYS = [
    "cohort", "n", "list_sha256", "t1_sha256", "t2_sha256", "t3_sha256",
    "sender", "tz", "window_days", "window_start", "window_end",
    "t1_per_day", "total_per_day", "t2_offset_days", "t3_offset_days",
    "send_delay_seconds", "start_date", "max_reconcile_age_hours",
]

_WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HARD_BOUNCE_5XX_RE = re.compile(r"\b5\.\d+\.\d+\b")


class FreezeError(ValueError):
    """A cohort freeze block is missing, incomplete or malformed."""


def truth_dir() -> Path:
    """The truth repo. Read at call time so tests can point it at a scratch directory."""
    return Path(os.environ.get("E1_TRUTH_DIR", "~/leadforge_truth")).expanduser()


def parse_utc_ts(ts_str: str) -> datetime:
    """Parse an ISO-8601 UTC timestamp (`...Z` or `+00:00`) into a tz-aware UTC datetime."""
    s = (ts_str or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# --- CSV ledger -----------------------------------------------------------------------------

def append_row(path, cols, row: dict) -> None:
    """Append one row, durably (flock + fsync). Refuses missing file or wrong header/keys."""
    path = Path(path)
    if set(row) != set(cols):
        raise ValueError(
            f"row keys do not match columns for {path.name}: "
            f"missing={sorted(set(cols) - set(row))} extra={sorted(set(row) - set(cols))}"
        )
    if not path.exists():
        raise FileNotFoundError(f"{path} does not exist; it is created by the truth repo init")
    with open(path, "r+", newline="", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            header = f.readline().rstrip("\r\n")
            if header != ",".join(cols):
                raise ValueError(f"{path.name}: header {header!r} != expected {','.join(cols)!r}")
            f.seek(0, os.SEEK_END)
            if f.tell() > 0:
                f.seek(f.tell() - 1)
                if f.read(1) != "\n":
                    raise ValueError(f"{path.name} does not end with a newline")
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow([row[c] for c in cols])
            f.flush()
            os.fsync(f.fileno())
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def read_rows(path) -> list[dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def read_attempts(path) -> list[dict[str, str]]:
    """Read attempts.csv strictly; raises if missing, header malformed, or invalid state."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"{p} does not exist")
    with open(p, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != ATTEMPTS_COLS:
            raise ValueError(f"{p.name}: header {reader.fieldnames!r} != expected {ATTEMPTS_COLS!r}")
        rows = list(reader)
    for idx, r in enumerate(rows, start=2):
        if any(r.get(c) is None for c in ATTEMPTS_COLS):
            raise ValueError(f"{p.name}:{idx}: malformed row column count")
        st = (r.get("status") or "").strip()
        if st not in ATTEMPT_STATUSES:
            raise ValueError(f"{p.name}:{idx}: unknown attempt status {st!r}")
    return rows


def validate_attempt_transition(prev_status: str | None, next_status: str) -> None:
    """Enforce allowed attempt state machine transitions."""
    if next_status not in ATTEMPT_STATUSES:
        raise ValueError(f"unknown attempt status {next_status!r}")
    allowed = ALLOWED_ATTEMPT_TRANSITIONS.get(prev_status, frozenset())
    if next_status not in allowed:
        raise ValueError(f"invalid attempt transition {prev_status!r} -> {next_status!r}")


def latest_attempts_by_id(attempts: list[dict[str, str]]) -> dict[str, dict[str, str]]:
    """Collapse attempt log by attempt_id, validating status transitions."""
    latest: dict[str, dict[str, str]] = {}
    for row in attempts:
        aid = (row.get("attempt_id") or "").strip()
        if not aid:
            raise ValueError("attempts.csv: empty attempt_id")
        prev = latest[aid]["status"] if aid in latest else None
        validate_attempt_transition(prev, row["status"])
        latest[aid] = row
    return latest


def load_reservations(truth=None) -> dict[str, dict[str, Any]]:
    """Load reservations.jsonl keyed by attempt_id if present."""
    p = (Path(truth) if truth else truth_dir()) / RESERVATIONS_FILE
    if not p.exists():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for idx, line in enumerate(p.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        obj = json.loads(line)
        aid = (obj.get("attempt_id") or "").strip()
        if not aid:
            raise ValueError(f"{RESERVATIONS_FILE}:{idx}: missing attempt_id")
        if aid in out:
            raise ValueError(f"{RESERVATIONS_FILE}:{idx}: duplicate attempt_id {aid!r}")
        out[aid] = obj
    return out


class TruthLockBusyError(BlockingIOError):
    """Raised when the shared truth repository lock is held by another process."""


def truth_lock_path(truth) -> Path:
    t = Path(truth)
    git_dir = t / ".git"
    if git_dir.is_dir():
        return git_dir / "e1_send.lock"
    return t / ".leadforge_truth.lock"


_ACTIVE_TRUTH_LOCKS: dict[Path, int] = {}


@contextmanager
def truth_lock(truth, *, blocking: bool = True, timeout_seconds: float = 10.0):
    """Canonical cross-process lock coordinating dispatch, reconciliation, and decisions."""
    lock_p = truth_lock_path(truth)
    lock_p.parent.mkdir(parents=True, exist_ok=True)
    resolved = Path(truth).resolve()
    f = open(lock_p, "a+", encoding="utf-8")
    deadline = _time.monotonic() + max(0.0, float(timeout_seconds))
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if not blocking:
                    raise TruthLockBusyError("truth repository lock is held by another process")
                if _time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out after {timeout_seconds}s waiting for truth lock {lock_p}")
                _time.sleep(0.02)
        _ACTIVE_TRUTH_LOCKS[resolved] = _ACTIVE_TRUTH_LOCKS.get(resolved, 0) + 1
        yield lock_p
    finally:
        if acquired:
            cur = _ACTIVE_TRUTH_LOCKS.get(resolved, 0)
            if cur <= 1:
                _ACTIVE_TRUTH_LOCKS.pop(resolved, None)
            else:
                _ACTIVE_TRUTH_LOCKS[resolved] = cur - 1
            try:
                fcntl.flock(f, fcntl.LOCK_UN)
            except Exception:
                pass
        f.close()


def has_active_truth_lock(truth) -> bool:
    """True iff the current process currently holds truth_lock for `truth`."""
    return _ACTIVE_TRUTH_LOCKS.get(Path(truth).resolve(), 0) > 0


def append_reservation(truth, record: dict[str, Any]) -> None:
    """Append one durable fsynced reservation record to reservations.jsonl."""
    p = Path(truth) / RESERVATIONS_FILE
    line = json.dumps(record, sort_keys=True) + "\n"
    with open(p, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def render_csv_bytes(cols: list[str], rows: list[dict[str, Any]]) -> bytes:
    """Validate columns and serialize CSV rows deterministically."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(cols)
    for idx, row in enumerate(rows, start=1):
        if set(row) != set(cols):
            raise ValueError(
                f"CSV row {idx} keys mismatch: missing={sorted(set(cols) - set(row))} "
                f"extra={sorted(set(row) - set(cols))}"
            )
        writer.writerow([row[c] for c in cols])
    return buf.getvalue().encode("utf-8")


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write bytes atomically via temp file + fsync + os.replace."""
    path = Path(path)
    tmp = path.parent / f".tmp_{path.name}_{os.getpid()}"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _transaction_hash(path: Path) -> str | None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"transaction target is not a regular file: {path}")
    return sha256_file(path) if path.exists() else None


def recover_truth_publication(truth: Path) -> bool:
    """Roll a prepared publication forward, never rolling back external evidence.

    Caller must hold truth_lock. Unknown changes or damaged staged bytes stop recovery.
    """
    truth = Path(truth)
    if not has_active_truth_lock(truth):
        raise RuntimeError("truth publication recovery requires truth_lock")
    marker = truth / TRANSACTION_MARKER
    if not marker.exists():
        return False
    record = json.loads(marker.read_text(encoding="utf-8"))
    generation = record.get("generation", "")
    if not re.fullmatch(r"[0-9a-f]{32}", generation) or record.get("version") != 1:
        raise ValueError("invalid truth publication marker")
    stage = truth / TRANSACTION_STAGING / generation
    entries = record.get("files")
    if not isinstance(entries, list) or not entries:
        raise ValueError("invalid truth publication files")
    seen: set[str] = set()
    pending: list[tuple[Path, Path]] = []
    for entry in entries:
        name = entry["name"]
        if not isinstance(name, str) or Path(name).name != name or name in seen or name.startswith("."):
            raise ValueError("invalid truth publication target")
        seen.add(name)
        target = truth / name
        blob = stage / name
        current = _transaction_hash(target)
        before, after = entry["before"], entry["after"]
        if not isinstance(after, str) or not _HEX64_RE.fullmatch(after):
            raise ValueError("invalid staged publication hash")
        if current == after:
            continue
        if current != before:
            raise RuntimeError(f"publication conflict on {name}; evidence preserved for review")
        if _transaction_hash(blob) != after:
            raise RuntimeError(f"staged publication bytes unavailable or corrupt for {name}")
        pending.append((blob, target))
    for blob, target in pending:
        os.replace(blob, target)
        _sync_dir(truth)
    marker.unlink()
    _sync_dir(truth)
    shutil.rmtree(stage, ignore_errors=True)
    return True


def atomic_publish_files(truth: Path, file_contents: dict[str, bytes]) -> None:
    """Prepare a durable roll-forward journal before replacing any truth file."""
    truth = Path(truth)
    if not has_active_truth_lock(truth):
        raise RuntimeError("truth publication requires truth_lock")
    marker = truth / TRANSACTION_MARKER
    if marker.exists():
        raise RuntimeError("unfinished truth publication requires explicit recovery")
    if not file_contents:
        return
    generation = uuid.uuid4().hex
    stage_parent = truth / TRANSACTION_STAGING
    stage_parent.mkdir(exist_ok=True)
    _sync_dir(truth)
    stage = stage_parent / generation
    stage.mkdir(mode=0o700)
    _sync_dir(stage_parent)
    entries = []
    try:
        for name, data in file_contents.items():
            if not isinstance(name, str) or Path(name).name != name or name.startswith("."):
                raise ValueError(f"invalid truth publication target: {name!r}")
            before = _transaction_hash(truth / name)
            blob = stage / name
            with open(blob, "xb") as f:
                mode = stat.S_IMODE((truth / name).stat().st_mode) if before is not None else 0o600
                os.fchmod(f.fileno(), mode)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            entries.append({"name": name, "before": before, "after": hashlib.sha256(data).hexdigest()})
        _sync_dir(stage)
        record = {"version": 1, "generation": generation, "files": entries}
        atomic_write_bytes(marker, (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
        _sync_dir(truth)
        recover_truth_publication(truth)
    finally:
        if not marker.exists():
            shutil.rmtree(stage, ignore_errors=True)


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def body_sha256(text: str) -> str:
    """Hash of a message body, insensitive to CRLF vs LF and trailing whitespace."""
    norm = text.replace("\r\n", "\n").replace("\r", "\n").rstrip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def norm_msgid(s) -> str:
    return (s or "").strip().strip("<>").strip()


# --- addresses and DNC ----------------------------------------------------------------------

def norm_addr(s) -> str:
    raw = (s or "").strip()
    if raw.lower().startswith("%20"):
        raw = raw[3:].strip()
    return parseaddr(raw)[1].strip().lower()


def addr_domain(addr: str) -> str:
    addr = norm_addr(addr)
    return addr.rsplit("@", 1)[1] if "@" in addr else ""


def is_freemail(domain: str) -> bool:
    return domain.lower() in FREEMAIL_DOMAINS


def valid_email(addr: str) -> bool:
    return bool(_EMAIL_RE.match(addr or ""))


def load_dnc(truth=None) -> list[dict[str, str]]:
    """All DNC rows, lower-cased. Unknown `kind`, blank reason, or freemail domain rows fail closed."""
    path = (Path(truth) if truth else truth_dir()) / "dnc.csv"
    rows = read_rows(path)
    for idx, r in enumerate(rows, start=2):
        if r.get("kind") not in ("email", "domain"):
            raise ValueError(f"dnc.csv:{idx}: unknown kind {r.get('kind')!r}")
        val = (r.get("value") or "").strip().lower()
        if val.startswith("%20"):
            val = val[3:].strip()
        if not val:
            raise ValueError(f"dnc.csv:{idx}: empty value")
        r["value"] = val
        if r["kind"] == "domain" and is_freemail(val):
            raise ValueError(f"dnc.csv:{idx}: freemail domain {val!r} cannot be a domain-wide DNC entry")
        if not dnc_reasons(r):
            raise ValueError(f"dnc.csv:{idx}: empty reason")
    return rows


SEED_EXC_FILE = "seed_exceptions.csv"
SEED_EXC_COLS = ["value", "authorised_by", "decision_ref", "added_utc"]


def load_seed_exceptions(truth=None) -> set[str]:
    """Return normalized explicitly authorized E0 seed exception addresses."""
    path = (Path(truth) if truth else truth_dir()) / SEED_EXC_FILE
    if not path.exists():
        return set()
    rows = read_rows(path)
    for r in rows:
        if list(r.keys()) != SEED_EXC_COLS or not all((r.get(c) or "").strip() for c in SEED_EXC_COLS):
            raise ValueError(f"{SEED_EXC_FILE}: every row needs {SEED_EXC_COLS}")
    return {norm_addr(r["value"]) for r in rows}


def effective_dnc(dnc_rows: list, cohort: str, truth=None) -> list:
    """DNC rows as applied to `cohort` (E0 seed exceptions only lift bare PRIOR_SENT)."""
    if not re.match(r"^E0", cohort or ""):
        return dnc_rows
    allowed = load_seed_exceptions(truth)
    if not allowed:
        return dnc_rows
    return [
        r for r in dnc_rows
        if not (r["kind"] == "email" and dnc_reasons(r) == {"PRIOR_SENT"} and r["value"] in allowed)
    ]


def dnc_reasons(row: dict[str, str]) -> set[str]:
    return {p.strip().upper() for p in (row.get("reason") or "").split(";") if p.strip()}


def is_permanent_dnc_row(row: dict[str, str]) -> bool:
    """True iff the DNC row carries any permanent or unknown suppression reason (fails closed).

    Only bare `PRIOR_SENT` is non-permanent prior-contact tracking.
    """
    reasons = dnc_reasons(row)
    if not reasons:
        return True
    return reasons != {"PRIOR_SENT"}


def dnc_has_reason(dnc_rows, kind: str, value: str, reason: str) -> bool:
    value = value.strip().lower()
    for r in dnc_rows:
        if r["kind"] == kind and r["value"].strip().lower() == value:
            if reason.upper() in dnc_reasons(r):
                return True
    return False


def dnc_hit(addr: str, dnc_rows=None, *, permanent_only: bool = False):
    """Return the DNC row blocking `addr`, else None.

    When `permanent_only=True`, bare `PRIOR_SENT` rows are ignored so prior-contact
    tracking remains distinct from permanent unsubscribes/bounces.
    """
    rows = dnc_rows if dnc_rows is not None else load_dnc()
    addr = norm_addr(addr)
    domain = addr_domain(addr)
    for r in rows:
        if permanent_only and not is_permanent_dnc_row(r):
            continue
        if r["kind"] == "email" and r["value"] == addr:
            return r
    if domain and not is_freemail(domain):
        for r in rows:
            if permanent_only and not is_permanent_dnc_row(r):
                continue
            d = r["value"]
            if r["kind"] == "domain" and not is_freemail(d) and (domain == d or domain.endswith("." + d)):
                return r
    return None


def permanent_dnc_hit(addr: str, dnc_rows=None, events=None):
    """Check permanent suppression across dnc.csv AND confirmed 5.x.x DSN_FAILED events."""
    hit = dnc_hit(addr, dnc_rows=dnc_rows, permanent_only=True)
    if hit:
        return hit
    norm = norm_addr(addr)
    for ev in events or ():
        if (
            ev.get("event_type") == "DSN_FAILED"
            and _HARD_BOUNCE_5XX_RE.search(ev.get("dsn_status") or "")
            and norm_addr(ev.get("recipient")) == norm
        ):
            return {
                "kind": "email",
                "value": norm,
                "reason": f"HARD_BOUNCE_5XX ({ev.get('dsn_status')})",
                "source": f"events.csv:{ev.get('event_id', '')}",
            }
    return None


# --- freeze block ---------------------------------------------------------------------------

def _parse_hhmm(key, s) -> time:
    try:
        h, m = s.split(":")
        return time(int(h), int(m))
    except Exception:
        raise FreezeError(f"freeze: {key} must be HH:MM, got {s!r}")


def parse_freeze_bytes(raw_bytes: bytes, label: str = "<freeze>") -> dict:
    """Parse the fenced ```freeze block from immutable bytes. Every key is required."""
    text = raw_bytes.decode("utf-8")
    m = re.search(r"^```freeze[ \t]*\n(.*?)^```[ \t]*$", text, re.S | re.M)
    if not m:
        raise FreezeError(f"{label}: no ```freeze block")
    raw = {}
    for line in m.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            raise FreezeError(f"freeze: malformed line {line!r}")
        k, v = line.split(":", 1)
        raw[k.strip()] = v.strip()
    missing = [k for k in FREEZE_KEYS if not raw.get(k)]
    if missing:
        raise FreezeError(f"freeze: missing keys {missing}")
    unknown = [k for k in raw if k not in FREEZE_KEYS]
    if unknown:
        raise FreezeError(f"freeze: unknown keys {unknown}")
    fz = dict(raw)
    try:
        for k in ("n", "t1_per_day", "total_per_day", "t2_offset_days", "t3_offset_days"):
            fz[k] = int(raw[k])
        fz["max_reconcile_age_hours"] = float(raw["max_reconcile_age_hours"])
        fz["start_date"] = date.fromisoformat(raw["start_date"])
        lo, hi = raw["send_delay_seconds"].split("-")
        fz["send_delay_seconds"] = (int(lo), int(hi))
        ZoneInfo(raw["tz"])
    except Exception as e:
        raise FreezeError(f"freeze: bad value ({e})")
    if raw["tz"] != "Asia/Kolkata":
        raise FreezeError(f"freeze: tz must be 'Asia/Kolkata' (IST), got {raw['tz']!r}")
    if fz["send_delay_seconds"][0] > fz["send_delay_seconds"][1] or fz["send_delay_seconds"][0] < 0:
        raise FreezeError("freeze: send_delay_seconds must be lo-hi with 0 <= lo <= hi")
    days = set()
    for d in raw["window_days"].split(","):
        d = d.strip().lower()[:3]
        if d not in _WEEKDAYS:
            raise FreezeError(f"freeze: bad window day {d!r}")
        days.add(_WEEKDAYS[d])
    fz["window_days"] = days
    fz["window_start"] = _parse_hhmm("window_start", raw["window_start"])
    fz["window_end"] = _parse_hhmm("window_end", raw["window_end"])
    for k in ("list_sha256", "t1_sha256", "t2_sha256", "t3_sha256"):
        if not _HEX64_RE.match(raw[k].lower()):
            raise FreezeError(f"freeze: {k} is not a sha256 hex digest")
        fz[k] = raw[k].lower()
    if not valid_email(norm_addr(raw["sender"])):
        raise FreezeError(f"freeze: sender is not an email address: {raw['sender']!r}")
    fz["sender"] = norm_addr(raw["sender"])
    return fz


def parse_freeze(md_path) -> dict:
    """Parse the fenced ```freeze block of a cohort file. Every key is required."""
    p = Path(md_path)
    return parse_freeze_bytes(p.read_bytes(), str(p))


# --- clock and calendar ---------------------------------------------------------------------

def ist_now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Kolkata"))


def parse_ist_window(window_str: str) -> tuple[time, time]:
    """Parse strict `HH:MM-HH:MM` IST window string."""
    s = (window_str or "").strip()
    m = re.match(r"^(\d{2}:\d{2})-(\d{2}:\d{2})$", s)
    if not m:
        raise ValueError(f"allowed_window_ist must be HH:MM-HH:MM, got {window_str!r}")
    start_t = _parse_hhmm("allowed_window_ist.start", m.group(1))
    end_t = _parse_hhmm("allowed_window_ist.end", m.group(2))
    if start_t >= end_t:
        raise ValueError(f"allowed_window_ist start must precede end, got {window_str!r}")
    return start_t, end_t


def in_ist_window(now: datetime, window_str: str) -> bool:
    """True iff `now` in Asia/Kolkata falls inside `[start, end)` of `window_str`."""
    start_t, end_t = parse_ist_window(window_str)
    local_ist = now.astimezone(ZoneInfo("Asia/Kolkata"))
    return start_t <= local_ist.time() < end_t


def in_window(now: datetime, fz: dict) -> bool:
    """True iff `now` (tz-aware) is on a window day and window_start <= time < window_end in the freeze tz."""
    local = now.astimezone(ZoneInfo(fz["tz"]))
    return local.weekday() in fz["window_days"] and fz["window_start"] <= local.time() < fz["window_end"]


def first_window_day_on_or_after(d: date, fz: dict) -> date:
    if not fz["window_days"]:
        raise FreezeError("freeze: window_days is empty")
    while d.weekday() not in fz["window_days"]:
        d += timedelta(days=1)
    return d


# --- stop, invalidation, and structured post-recovery launch authorization ------------------

def stop_active(truth=None) -> bool:
    """The last STOP:/RESUME: line in decisions.md decides. Missing file raises."""
    path = (Path(truth) if truth else truth_dir()) / "decisions.md"
    last = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("STOP:") or line.startswith("RESUME:"):
            last = line
    return bool(last and last.startswith("STOP:"))


def latest_invalidate_launch_ts(truth=None) -> datetime | None:
    """Return the latest `INVALIDATE_LAUNCH: prior_to=<ISO>` timestamp in decisions.md, or None."""
    path = (Path(truth) if truth else truth_dir()) / "decisions.md"
    latest: datetime | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("INVALIDATE_LAUNCH:"):
            m = re.search(r"prior_to=(\S+)", line)
            if not m:
                raise ValueError(f"Malformed INVALIDATE_LAUNCH line: {line!r}")
            dt = parse_utc_ts(m.group(1))
            if latest is None or dt > latest:
                latest = dt
    return latest


def load_launch_authorizations(truth=None) -> list[dict[str, Any]]:
    """Load structured `LAUNCH_AUTH: {...}` records from decisions.md and authorizations.jsonl."""
    tdir = Path(truth) if truth else truth_dir()
    auths: list[dict[str, Any]] = []
    dec = tdir / "decisions.md"
    if dec.exists():
        for idx, line in enumerate(dec.read_text(encoding="utf-8").splitlines(), start=1):
            if line.startswith("LAUNCH_AUTH:"):
                raw = line[len("LAUNCH_AUTH:") :].strip()
                try:
                    obj = json.loads(raw)
                except Exception as e:
                    raise ValueError(f"Malformed LAUNCH_AUTH JSON at decisions.md:{idx}: {e}") from e
                if not isinstance(obj, dict):
                    raise ValueError(f"LAUNCH_AUTH at decisions.md:{idx} must be a JSON object")
                obj["_source"] = f"decisions.md:{idx}"
                obj["_line_no"] = idx
                auths.append(obj)
    jsonl = tdir / "authorizations.jsonl"
    if jsonl.exists():
        for idx, line in enumerate(jsonl.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except Exception as e:
                raise ValueError(f"Malformed JSON at authorizations.jsonl:{idx}: {e}") from e
            if not isinstance(obj, dict):
                raise ValueError(f"authorizations.jsonl:{idx} must be a JSON object")
            obj["_source"] = f"authorizations.jsonl:{idx}"
            auths.append(obj)
    return auths


def _last_stop_line_no(truth: Path) -> int:
    dec = truth / "decisions.md"
    if not dec.exists():
        return 0
    last = 0
    for idx, line in enumerate(dec.read_text(encoding="utf-8").splitlines(), start=1):
        if line.startswith("STOP:"):
            last = idx
    return last


def validate_launch_authorization(
    cohort: str,
    step: int,
    *,
    list_sha256: str,
    template_hashes: dict[int, str],
    truth=None,
    now: datetime | None = None,
    sender: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate post-recovery structured launch authorization bound to content/hashes/caps/expiry/reconcile/window.

    Returns (matched_auth_dict, None) on pass, or (None, refusal_reason) on failure.
    Historical `LAUNCH:` lines prior to `INVALIDATE_LAUNCH` are strictly rejected.
    """
    tdir = Path(truth) if truth else truth_dir()
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if stop_active(tdir):
        return None, "STOP is active in decisions.md"

    inv_ts = latest_invalidate_launch_ts(tdir)
    try:
        auths = load_launch_authorizations(tdir)
    except Exception as e:
        return None, f"malformed launch authorization ledger: {e}"

    # Reject duplicate conflicting launch_id records
    by_lid: dict[str, str] = {}
    for a in auths:
        lid = str(a.get("launch_id") or "").strip()
        if not lid:
            continue
        canonical = json.dumps({k: v for k, v in a.items() if not k.startswith("_")}, sort_keys=True)
        if lid in by_lid and by_lid[lid] != canonical:
            return None, f"conflicting duplicate LAUNCH_AUTH records for launch_id={lid}"
        by_lid[lid] = canonical

    reconcile_ts: datetime | None = None
    rec_path = tdir / "reconcile_state.json"
    if rec_path.exists():
        try:
            rec_obj = json.loads(rec_path.read_text(encoding="utf-8"))
            if rec_obj.get("ts_utc"):
                reconcile_ts = parse_utc_ts(rec_obj["ts_utc"])
        except Exception:
            reconcile_ts = None

    reservations = load_reservations(tdir)
    last_stop_line = _last_stop_line_no(tdir)

    required_keys = (
        "launch_id", "cohort_id", "steps", "batch_id",
        "list_sha256", "template_hashes", "max_batch_cap",
        "daily_cap", "allowed_window_ist", "issued_at_utc", "expires_at_utc",
    )

    cohort_auths = [a for a in auths if a.get("cohort_id") == cohort]
    if not cohort_auths:
        return None, (
            f"no valid post-recovery LAUNCH_AUTH for cohort={cohort} step=T{step}"
            + (" (historical LAUNCH lines invalidated)" if inv_ts else "")
        )

    # Strict: inspect latest matching authorization for the cohort; do not silently fall back to an older superseded one
    auth = cohort_auths[-1]
    missing = [k for k in required_keys if k not in auth]
    if missing:
        return None, f"LAUNCH_AUTH {auth.get('launch_id', '?')} missing fields {missing}"
    if not str(auth["launch_id"]).strip() or not str(auth["batch_id"]).strip():
        return None, "LAUNCH_AUTH launch_id and batch_id must be non-blank"
    if auth.get("_line_no") is not None and last_stop_line > int(auth["_line_no"]):
        return None, f"LAUNCH_AUTH {auth['launch_id']} was superseded by a subsequent STOP in decisions.md"

    try:
        steps_allowed = [int(s) for s in auth["steps"]]
    except Exception:
        return None, f"LAUNCH_AUTH {auth['launch_id']} has invalid steps"
    if step not in steps_allowed:
        return None, f"LAUNCH_AUTH {auth['launch_id']} does not authorize step T{step}"

    try:
        issued_at = parse_utc_ts(auth["issued_at_utc"])
        expires_at = parse_utc_ts(auth["expires_at_utc"])
    except Exception as e:
        return None, f"LAUNCH_AUTH {auth['launch_id']} has invalid timestamp: {e}"

    if inv_ts is not None and issued_at <= inv_ts:
        return None, f"LAUNCH_AUTH {auth['launch_id']} issued at {auth['issued_at_utc']} is prior to INVALIDATE_LAUNCH"
    if issued_at > now_utc:
        return None, f"LAUNCH_AUTH {auth['launch_id']} issued_at_utc {auth['issued_at_utc']} is in the future"
    if expires_at <= issued_at:
        return None, f"LAUNCH_AUTH {auth['launch_id']} expires_at_utc must be after issued_at_utc"
    if now_utc >= expires_at:
        return None, f"LAUNCH_AUTH {auth['launch_id']} expired at {auth['expires_at_utc']}"

    # Require issue time after verified reconciliation (unless this exact launch/batch already began legally after an earlier reconcile)
    batch_started_under_launch = any(
        r.get("launch_id") == auth["launch_id"] and r.get("cohort_id") == cohort
        for r in reservations.values()
    )
    if reconcile_ts is not None and not batch_started_under_launch and issued_at < reconcile_ts:
        return None, (
            f"LAUNCH_AUTH {auth['launch_id']} issued at {auth['issued_at_utc']} "
            f"precedes verified reconciliation {rec_obj.get('ts_utc')}"
        )

    try:
        if not in_ist_window(now_utc, str(auth["allowed_window_ist"])):
            return None, f"current IST time is outside LAUNCH_AUTH allowed_window_ist {auth['allowed_window_ist']!r}"
    except Exception as e:
        return None, f"LAUNCH_AUTH {auth['launch_id']} invalid allowed_window_ist: {e}"

    if sender is not None and auth.get("sender"):
        if norm_addr(auth["sender"]) != norm_addr(sender):
            return None, f"LAUNCH_AUTH {auth['launch_id']} sender {auth['sender']!r} != {sender!r}"

    if (auth["list_sha256"] or "").lower() != list_sha256.lower():
        return None, f"LAUNCH_AUTH {auth['launch_id']} list_sha256 mismatch"
    auth_th = {str(k): str(v).lower() for k, v in (auth["template_hashes"] or {}).items()}
    expected_th = str(template_hashes.get(step, "")).lower()
    if auth_th.get(str(step)) != expected_th:
        return None, f"LAUNCH_AUTH {auth['launch_id']} template hash mismatch for T{step}"
    if int(auth["max_batch_cap"]) <= 0 or int(auth["daily_cap"]) <= 0:
        return None, f"LAUNCH_AUTH {auth['launch_id']} has non-positive caps"
    return auth, None


def launch_authorised(
    cohort: str,
    step: int | None = None,
    truth=None,
    now: datetime | None = None,
    *,
    list_sha256: str | None = None,
    template_hashes: dict[int, str] | None = None,
) -> bool:
    """Check cohort authorisation, rejecting historical LAUNCH directives once INVALIDATE_LAUNCH is present."""
    tdir = Path(truth) if truth else truth_dir()
    if stop_active(tdir):
        return False
    if step is not None and step not in (1, 2, 3):
        raise ValueError(f"invalid launch step {step!r}; expected 1, 2, 3 or None")

    inv_ts = latest_invalidate_launch_ts(tdir)
    if inv_ts is not None:
        if list_sha256 is not None and template_hashes is not None and step is not None:
            auth, _ = validate_launch_authorization(
                cohort, step, list_sha256=list_sha256, template_hashes=template_hashes, truth=tdir, now=now
            )
            return auth is not None
        # Without hash context, at least verify a non-expired LAUNCH_AUTH exists post-invalidation
        now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        for auth in load_launch_authorizations(tdir):
            if auth.get("cohort_id") == cohort:
                if parse_utc_ts(auth["issued_at_utc"]) > inv_ts and now_utc < parse_utc_ts(auth["expires_at_utc"]):
                    if step is None or step in [int(s) for s in auth.get("steps", [])]:
                        return True
        return False

    # Legacy path only if no INVALIDATE_LAUNCH boundary exists
    path = tdir / "decisions.md"
    prefix = re.compile(r"^LAUNCH:\s*" + re.escape(cohort) + r"(?:\s+(.*)|\s*$)")
    for line in path.read_text(encoding="utf-8").splitlines():
        match = prefix.match(line)
        if not match:
            continue
        scope = (match.group(1) or "").strip()
        if step is None:
            return True
        if step == 1:
            denies_t1 = re.search(
                r"(?:T1\b.{0,40}\b(?:not|never|no)\s+(?:authorized|authorised|scheduled|approved)|"
                r"(?:not|never|no)\s+(?:authorized|authorised|scheduled|approved).{0,40}\bT1\b)",
                line,
                re.I,
            )
            has_t2_or_t3 = re.search(r"(?<!\w)T[23](?!\w)", scope, re.I)
            historic_followup_exclusion = "follow-ups (t2/t3) are not scheduled" in line.casefold()
            if not denies_t1 and (
                historic_followup_exclusion
                or not has_t2_or_t3
                or re.search(r"(?:^|\s)(?:T1|ALL)(?:\s|$)", scope, re.I)
            ):
                return True
        if step in (2, 3):
            negative = (
                "follow-ups (t2/t3) are not scheduled" in line.casefold()
                or re.search(
                    r"(?:T" + str(step) + r"\b.{0,40}\b(?:not|never|no)\s+"
                    r"(?:authorized|authorised|scheduled|approved)|(?:not|never|no)\s+"
                    r"(?:authorized|authorised|scheduled|approved).{0,40}\bT" + str(step) + r"\b)",
                    line,
                    re.I,
                )
            )
            if not negative and re.search(r"(?:^|\s)(?:T" + str(step) + r"|ALL)(?:\s|$)", scope, re.I):
                return True
    return False


def resolved_event_ids(truth=None) -> set[str]:
    """Event ids a human has cleared: `RESOLVED: <event_id> [note]` lines in decisions.md."""
    path = (Path(truth) if truth else truth_dir()) / "decisions.md"
    out = set()
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("RESOLVED:"):
            rest = line.split(":", 1)[1].split()
            if rest:
                out.add(norm_msgid(rest[0]))
    return out


def resolved_attempt_decisions(truth=None) -> dict[str, tuple[str, str]]:
    """Parse `RESOLVED_ATTEMPT: <attempt_id> <reconciled_sent|reconciled_rejected> [note]` lines."""
    path = (Path(truth) if truth else truth_dir()) / "decisions.md"
    out: dict[str, tuple[str, str]] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("RESOLVED_ATTEMPT:"):
            parts = line.split(":", 1)[1].strip().split(None, 2)
            if len(parts) >= 2 and parts[1] in ("reconciled_sent", "reconciled_rejected"):
                out[parts[0]] = (parts[1], parts[2] if len(parts) > 2 else "")
    return out


def detect_cmp34_status(truth=None) -> str:
    """Detect whether historical E1_STAGE1 Batch 2 uncertainty (CMP-34) applies and whether it is triaged."""
    path = (Path(truth) if truth else truth_dir()) / "decisions.md"
    if not path.exists():
        return "NOT_APPLICABLE"
    text = path.read_text(encoding="utf-8")
    has_batch2 = False
    has_resolution = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("LAUNCH:") and "E1_STAGE1" in s and "BATCH:2" in s:
            has_batch2 = True
        if s.startswith(("RESOLVED: CMP-34", "RESOLVED_CMP34:", "CMP34_DECISION:")):
            has_resolution = True
    if not has_batch2:
        return "NOT_APPLICABLE"
    return "RESOLVED_TRIAGED" if has_resolution else "UNRESOLVED_BLOCKING"


# --- git (truth repo) -----------------------------------------------------------------------

def git(truth, *args, check=True) -> subprocess.CompletedProcess:
    p = subprocess.run(["git", "-C", str(truth), *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {p.stderr.strip() or p.stdout.strip()}")
    return p


def git_commit_owned(truth, paths: list[str], message: str) -> bool:
    """Commit only the specified owned paths if any of them have uncommitted changes.

    Returns True if a commit was created, False if all owned paths were already clean.
    Never commits unrelated already-staged files.
    """
    if not paths or not (Path(truth) / ".git").exists():
        return False
    status = git(truth, "status", "--porcelain", "--", *paths).stdout.strip()
    if not status:
        return False
    git(truth, "add", "--", *paths)
    git(truth, "commit", "--only", "-q", "-m", message, "--", *paths)
    return True


def paths_clean_and_tracked(truth, paths) -> list[str]:
    """Return the subset of `paths` (relative to the repo) that is modified, untracked or not committed."""
    bad = []
    for p in paths:
        tracked = git(truth, "ls-files", "--error-unmatch", "--", p, check=False).returncode == 0
        dirty = git(truth, "status", "--porcelain", "--", p).stdout.strip()
        if not tracked or dirty:
            bad.append(p)
    return bad


# --- credentials ----------------------------------------------------------------------------

def imap_credentials(env_path=None):
    """(host, user, password) for read-only IMAP, from .env; falls back to the SMTP login."""
    from dotenv import dotenv_values
    v = dotenv_values(env_path or APP_ROOT / ".env")
    user = v.get("IMAP_USERNAME") or v.get("SMTP_USERNAME")
    pw = v.get("IMAP_PASSWORD") or v.get("SMTP_PASSWORD")
    if not user or not pw:
        raise RuntimeError("no IMAP/SMTP credentials in .env")
    return v.get("IMAP_HOST") or "imap.gmail.com", user, pw


# --- mailbox (read-only by construction) ----------------------------------------------------

def verified_tls_context() -> ssl.SSLContext:
    """Return a strict TLS context enforcing certificate and hostname verification."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _parse_imap_fetch_meta(meta: bytes) -> tuple[str | None, datetime | None]:
    uid_m = re.search(rb"\bUID\s+(\d+)", meta or b"")
    uid = uid_m.group(1).decode("ascii") if uid_m else None
    internaldate: datetime | None = None
    try:
        tup = imaplib.Internaldate2tuple(meta)
        if tup is not None:
            internaldate = datetime.fromtimestamp(_time.mktime(tup), tz=timezone.utc)
    except Exception:
        internaldate = None
    return uid, internaldate


class ImapSource:
    """Protocol read-only IMAP client: uses EXAMINE (select readonly=True) + BODY.PEEK[]."""

    def __init__(self, client=None, creds=None, *, timeout: float = 30.0):
        if timeout <= 0 or timeout > 120:
            raise ValueError(f"IMAP timeout must be in (0, 120] seconds, got {timeout!r}")
        self.timeout = float(timeout)
        if client is None:
            host, user, pw = creds or imap_credentials()
            host = (host or "").strip()
            if not host:
                raise ValueError("IMAP host must not be empty")
            ctx = verified_tls_context()
            client = imaplib.IMAP4_SSL(host, 993, ssl_context=ctx, timeout=self.timeout)
            sock = getattr(client, "sock", None)
            if sock is not None and hasattr(sock, "settimeout"):
                sock.settimeout(self.timeout)
            client.login(user, pw)
        self.c = client

    def _examine_folder(self, folder: str) -> None:
        # imaplib.IMAP4.select(..., readonly=True) sends the protocol-level IMAP EXAMINE command
        typ, _ = self.c.select(f'"{folder}"', readonly=True)
        if typ != "OK":
            raise RuntimeError(f"cannot open mailbox folder {folder!r} read-only (EXAMINE)")

    def fetch_messages(self, folder: str, criteria=("ALL",), header_fields=None) -> list[Message]:
        """Parsed messages in `folder` matching IMAP search `criteria` via EXAMINE + BODY.PEEK[]."""
        self._examine_folder(folder)
        typ, data = self.c.search(None, *criteria)
        if typ != "OK":
            raise RuntimeError(f"IMAP search failed in {folder!r}")
        body_spec = ("BODY.PEEK[HEADER.FIELDS (" + " ".join(header_fields) + ")]") if header_fields else "BODY.PEEK[]"
        spec = f"(UID INTERNALDATE {body_spec})"
        out: list[Message] = []
        for num in (data[0] or b"").split():
            typ, parts = self.c.fetch(num, spec)
            if typ != "OK":
                raise RuntimeError(f"IMAP fetch failed in {folder!r} for message {num!r}")
            pair = next((p for p in parts if isinstance(p, tuple) and len(p) >= 2), None)
            if pair is None or pair[1] is None:
                raise RuntimeError(f"IMAP fetch returned no data in {folder!r} for message {num!r}")
            meta, raw = pair[0], pair[1]
            uid, internaldate = _parse_imap_fetch_meta(meta if isinstance(meta, bytes) else b"")
            msg = email.message_from_bytes(raw)
            msg._imap_folder = folder  # type: ignore[attr-defined]
            msg._imap_uid = uid  # type: ignore[attr-defined]
            msg._imap_internaldate = internaldate  # type: ignore[attr-defined]
            out.append(msg)
        return out

    def close(self):
        try:
            self.c.logout()
        except Exception:
            pass


def all_recipients(msg: Message, fields=("to", "cc", "bcc")) -> list[str]:
    """Lower-cased addresses from the given header fields."""
    vals = []
    for f in fields:
        vals.extend(str(v) for v in msg.get_all(f, []))
    seen, out = set(), []
    for _, a in getaddresses(vals):
        a = a.strip().lower()
        if a and "@" in a and a not in seen:
            seen.add(a)
            out.append(a)
    return out


def text_body(msg: Message) -> str:
    """Decoded text/plain body (first non-attachment text/plain part)."""
    for part in msg.walk():
        if part.get_content_type() == "text/plain" and part.get_content_disposition() != "attachment":
            payload = part.get_payload(decode=True)
            if payload is None:
                return ""
            return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    return ""


def dsn_original_messages(parts, parse_headers):
    for part in parts:
        if part.get_content_type() == "text/rfc822-headers":
            yield parse_headers(part.get_payload(decode=True) or b"")
        elif part.get_content_type() == "message/rfc822":
            payload = part.get_payload()
            if isinstance(payload, list):
                yield from (message for message in payload if isinstance(message, Message))


def parse_dsn(msg: Message):
    """Parse a delivery-status notification preserving per-recipient blocks, or return None if absent."""
    ds = next((p for p in msg.walk() if p.get_content_type() == "message/delivery-status"), None)
    if ds is None:
        return None
    blocks = ds.get_payload()
    blocks = blocks if isinstance(blocks, list) else []
    entries: list[dict[str, str]] = []
    actions, statuses, recipients = [], [], []
    for b in blocks:
        a = (b.get("Action") or "").strip().lower()
        st = (b.get("Status") or "").strip()
        diag = (b.get("Diagnostic-Code") or "").strip()
        block_rcpts: list[str] = []
        for h in ("Final-Recipient", "Original-Recipient"):
            v = b.get(h)
            if v:
                addr = norm_addr(v.split(";", 1)[-1])
                if addr and addr not in block_rcpts:
                    block_rcpts.append(addr)
                if addr and addr not in recipients:
                    recipients.append(addr)
        if a:
            actions.append(a)
            statuses.append(st)
        if a or block_rcpts or st:
            if block_rcpts:
                for addr in block_rcpts:
                    entries.append({"recipient": addr, "action": a, "status": st, "diagnostic": diag})
            elif a or st:
                entries.append({"recipient": "", "action": a, "status": st, "diagnostic": diag})
    action = "failed" if "failed" in actions else ("delayed" if "delayed" in actions else (actions[0] if actions else ""))
    status = next((s for a, s in zip(actions, statuses) if a == action), "")
    msgids = []
    for original in dsn_original_messages(msg.walk(), email.message_from_bytes):
        mid = norm_msgid(original.get("Message-ID"))
        if mid and mid not in msgids:
            msgids.append(mid)
    return {
        "action": action,
        "status": status,
        "recipients": recipients,
        "original_msgids": msgids,
        "entries": entries,
    }
