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
import json
import os
import re
import subprocess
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
    "DSN_FAILED", "DSN_DELAYED", "DSN_OTHER", "UNMATCHED", "UNMATCHED_DSN",
    "MANUAL_SENT",
}
REPLY_EVENT_TYPES = {"REPLY", "UNSUBSCRIBE", "NEGATIVE_REPLY", "AMBIGUOUS_REPLY"}
STOP_EVENT_TYPES = {"DSN_FAILED"} | REPLY_EVENT_TYPES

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
    """Read attempts.csv strictly; raises if missing or header malformed."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"{p} does not exist")
    with open(p, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != ATTEMPTS_COLS:
            raise ValueError(f"{p.name}: header {reader.fieldnames!r} != expected {ATTEMPTS_COLS!r}")
        return list(reader)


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
    """All DNC rows, lower-cased. An unknown `kind` is an error: fail closed."""
    path = (Path(truth) if truth else truth_dir()) / "dnc.csv"
    rows = read_rows(path)
    for r in rows:
        if r["kind"] not in ("email", "domain"):
            raise ValueError(f"dnc.csv: unknown kind {r['kind']!r}")
        r["value"] = r["value"].strip().lower()
        if r["value"].startswith("%20"):
            r["value"] = r["value"][3:].strip()
    return rows


SEED_EXC_FILE = "seed_exceptions.csv"
SEED_EXC_COLS = ["value", "authorised_by", "decision_ref", "added_utc"]


def effective_dnc(dnc_rows: list, cohort: str, truth=None) -> list:
    """DNC rows as applied to `cohort` (E0 seed exceptions only lift bare PRIOR_SENT)."""
    if not re.match(r"^E0", cohort or ""):
        return dnc_rows
    path = (Path(truth) if truth else truth_dir()) / SEED_EXC_FILE
    if not path.exists():
        return dnc_rows
    rows = read_rows(path)
    for r in rows:
        if list(r.keys()) != SEED_EXC_COLS or not all((r.get(c) or "").strip() for c in SEED_EXC_COLS):
            raise ValueError(f"{SEED_EXC_FILE}: every row needs {SEED_EXC_COLS}")
    allowed = {norm_addr(r["value"]) for r in rows}
    return [
        r for r in dnc_rows
        if not (r["kind"] == "email" and r["reason"].strip().upper() == "PRIOR_SENT" and r["value"] in allowed)
    ]


def dnc_reasons(row: dict[str, str]) -> set[str]:
    return {p.strip().upper() for p in (row.get("reason") or "").split(";") if p.strip()}


def is_permanent_dnc_row(row: dict[str, str]) -> bool:
    """True iff the DNC row carries a permanent suppression reason (not bare PRIOR_SENT)."""
    return bool(dnc_reasons(row) & PERMANENT_DNC_REASONS)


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


def parse_freeze(md_path) -> dict:
    """Parse the fenced ```freeze block of a cohort file. Every key is required."""
    text = Path(md_path).read_text(encoding="utf-8")
    m = re.search(r"^```freeze[ \t]*\n(.*?)^```[ \t]*$", text, re.S | re.M)
    if not m:
        raise FreezeError(f"{md_path}: no ```freeze block")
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


# --- clock and calendar ---------------------------------------------------------------------

def ist_now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Kolkata"))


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
                obj = json.loads(raw)
                obj["_source"] = f"decisions.md:{idx}"
                auths.append(obj)
    jsonl = tdir / "authorizations.jsonl"
    if jsonl.exists():
        for idx, line in enumerate(jsonl.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            obj = json.loads(line)
            obj["_source"] = f"authorizations.jsonl:{idx}"
            auths.append(obj)
    return auths


def validate_launch_authorization(
    cohort: str,
    step: int,
    *,
    list_sha256: str,
    template_hashes: dict[int, str],
    truth=None,
    now: datetime | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate post-recovery structured launch authorization bound to content/hashes/caps/expiry.

    Returns (matched_auth_dict, None) on pass, or (None, refusal_reason) on failure.
    Historical `LAUNCH:` lines prior to `INVALIDATE_LAUNCH` are strictly rejected.
    """
    tdir = Path(truth) if truth else truth_dir()
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if stop_active(tdir):
        return None, "STOP is active in decisions.md"

    inv_ts = latest_invalidate_launch_ts(tdir)
    auths = load_launch_authorizations(tdir)
    required_keys = (
        "launch_id", "cohort_id", "steps", "batch_id",
        "list_sha256", "template_hashes", "max_batch_cap",
        "daily_cap", "allowed_window_ist", "issued_at_utc", "expires_at_utc",
    )

    best_match: dict[str, Any] | None = None
    last_reason = (
        f"no valid post-recovery LAUNCH_AUTH for cohort={cohort} step=T{step}"
        + (" (historical LAUNCH lines invalidated)" if inv_ts else "")
    )
    for auth in reversed(auths):
        if auth.get("cohort_id") != cohort:
            continue
        missing = [k for k in required_keys if k not in auth]
        if missing:
            last_reason = f"LAUNCH_AUTH {auth.get('launch_id', '?')} missing fields {missing}"
            continue
        steps_allowed = [int(s) for s in auth["steps"]]
        if step not in steps_allowed:
            continue
        issued_at = parse_utc_ts(auth["issued_at_utc"])
        expires_at = parse_utc_ts(auth["expires_at_utc"])
        if inv_ts is not None and issued_at <= inv_ts:
            last_reason = f"LAUNCH_AUTH {auth['launch_id']} issued at {auth['issued_at_utc']} is prior to INVALIDATE_LAUNCH"
            continue
        if now_utc >= expires_at:
            last_reason = f"LAUNCH_AUTH {auth['launch_id']} expired at {auth['expires_at_utc']}"
            continue
        if (auth["list_sha256"] or "").lower() != list_sha256.lower():
            last_reason = f"LAUNCH_AUTH {auth['launch_id']} list_sha256 mismatch"
            continue
        auth_th = {str(k): str(v).lower() for k, v in (auth["template_hashes"] or {}).items()}
        expected_th = str(template_hashes.get(step, "")).lower()
        if auth_th.get(str(step)) != expected_th:
            last_reason = f"LAUNCH_AUTH {auth['launch_id']} template hash mismatch for T{step}"
            continue
        if int(auth["max_batch_cap"]) <= 0 or int(auth["daily_cap"]) <= 0:
            last_reason = f"LAUNCH_AUTH {auth['launch_id']} has non-positive caps"
            continue
        best_match = auth
        break

    if best_match is not None:
        return best_match, None
    return None, last_reason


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
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("RESOLVED:"):
            rest = line.split(":", 1)[1].split()
            if rest:
                out.add(norm_msgid(rest[0]))
    return out


# --- git (truth repo) -----------------------------------------------------------------------

def git(truth, *args, check=True) -> subprocess.CompletedProcess:
    p = subprocess.run(["git", "-C", str(truth), *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {p.stderr.strip() or p.stdout.strip()}")
    return p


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

class ImapSource:
    """Protocol read-only IMAP client: uses EXAMINE (select readonly=True) + BODY.PEEK[]."""

    def __init__(self, client=None, creds=None):
        if client is None:
            host, user, pw = creds or imap_credentials()
            client = imaplib.IMAP4_SSL(host, 993)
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
        spec = ("BODY.PEEK[HEADER.FIELDS (" + " ".join(header_fields) + ")]") if header_fields else "BODY.PEEK[]"
        out: list[Message] = []
        for num in (data[0] or b"").split():
            typ, parts = self.c.fetch(num, f"({spec})")
            if typ != "OK":
                raise RuntimeError(f"IMAP fetch failed in {folder!r} for message {num!r}")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
            if raw is None:
                raise RuntimeError(f"IMAP fetch returned no data in {folder!r} for message {num!r}")
            out.append(email.message_from_bytes(raw))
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


def parse_dsn(msg: Message):
    """Parse a delivery-status notification, or return None if absent."""
    ds = next((p for p in msg.walk() if p.get_content_type() == "message/delivery-status"), None)
    if ds is None:
        return None
    blocks = ds.get_payload()
    blocks = blocks if isinstance(blocks, list) else []
    actions, statuses, recipients = [], [], []
    for b in blocks:
        a = (b.get("Action") or "").strip().lower()
        if a:
            actions.append(a)
            statuses.append((b.get("Status") or "").strip())
        for h in ("Final-Recipient", "Original-Recipient"):
            v = b.get(h)
            if v:
                addr = v.split(";", 1)[-1].strip().lower()
                if addr and addr not in recipients:
                    recipients.append(addr)
    action = "failed" if "failed" in actions else ("delayed" if "delayed" in actions else (actions[0] if actions else ""))
    status = next((s for a, s in zip(actions, statuses) if a == action), "")
    msgids = []
    for p in msg.walk():
        ct = p.get_content_type()
        inner = []
        if ct == "text/rfc822-headers":
            payload = p.get_payload(decode=True) or b""
            inner = [email.message_from_bytes(payload)]
        elif ct == "message/rfc822":
            inner = [x for x in (p.get_payload() or []) if isinstance(x, Message)]
        for m in inner:
            mid = norm_msgid(m.get("Message-ID"))
            if mid and mid not in msgids:
                msgids.append(mid)
    return {"action": action, "status": status, "recipients": recipients, "original_msgids": msgids}
