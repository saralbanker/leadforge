"""Read-only IMAP with explicit UID-window coverage and bounded capture."""

from base64 import b64encode
from datetime import datetime, timedelta, timezone
import re

from .provider import TLSWire
from .synthetic import MAX_PAYLOAD, ProtocolError, digest

FOLDERS = {
    "sent": "[Gmail]/Sent Mail",
    "inbox": "INBOX",
    "spam": "[Gmail]/Spam",
    "all_mail": "[Gmail]/All Mail",
    "trash": "[Gmail]/Trash",
}
MAX_MAILBOX = 6 * 1024 * 1024
MAX_MESSAGES = 2048
MAX_PAGES = 2048
MAX_UID = 2**32 - 1
MAX_LINE = 32 * 1024
MONTHS = b"Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
FETCH = re.compile(rb'\* [1-9][0-9]* FETCH \((.*)\r\n', re.IGNORECASE)
LITERAL = re.compile(rb'BODY\[\] \{([0-9]{1,7})\}$', re.IGNORECASE)
FETCH_FIELD = re.compile(rb' *(?:(UID) ([0-9]+)|(INTERNALDATE) "([^"]+)"|(FLAGS) \([^()]*\))(?= |$)',
                         re.IGNORECASE)
EXISTS = re.compile(rb'\* (0|[1-9][0-9]{0,9}) EXISTS\r\n', re.IGNORECASE)
INTERNALDATE = re.compile(rb'([ 0-9][0-9])-([A-Za-z]{3})-([0-9]{4}) ([0-9]{2}):([0-9]{2}):([0-9]{2}) ([+-])([0-9]{2})([0-9]{2})')


class _Refused(ProtocolError):
    pass


def _uint(raw):
    if not 0 < len(raw) <= 10 or not raw.isdigit() or not 0 < int(raw) <= MAX_UID:
        raise ProtocolError("Invalid IMAP UID or UID epoch")
    return int(raw)


def _timestamp(raw):
    match = INTERNALDATE.fullmatch(raw)
    if match is None:
        raise ProtocolError("Invalid IMAP INTERNALDATE")
    day, month, year, hour, minute, second, sign, zone_hour, zone_minute = match.groups()
    try:
        if int(zone_hour) >= 24 or int(zone_minute) >= 60:
            raise ValueError("Invalid offset")
        offset = timedelta(hours=int(zone_hour), minutes=int(zone_minute))
        tz = timezone(offset if sign == b"+" else -offset)
        return int(datetime(int(year), MONTHS.index(month.title()) + 1, int(day), int(hour),
                            int(minute), int(second), tzinfo=tz).timestamp())
    except (ValueError, OverflowError) as error:
        raise ProtocolError("Invalid IMAP INTERNALDATE") from error


def _quote(value):
    return b'"' + value.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'


def _fields(attributes):
    fields = {}
    for line in attributes:
        pos = 0
        line = line.strip(b" ")
        while pos < len(line):
            match = FETCH_FIELD.match(line, pos)
            if match is None:
                raise ProtocolError("Unexpected IMAP FETCH attribute")
            uid, uid_value, received, received_value, flags = match.groups()
            key, value = (b"UID", uid_value) if uid else (
                (b"INTERNALDATE", received_value) if received else (flags.upper(), None))
            if key in fields:
                raise ProtocolError("Duplicate IMAP FETCH attribute")
            fields[key] = value
            pos = match.end()
    return fields


class _IMAP(TLSWire):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, hostname="imap.leadforge.test", **kwargs)
        self.tag = 0
        self.remaining_bytes = MAX_MAILBOX

    def command(self, command, *, fetch=False, deadline=None, oauth_response=None):
        tag = f"P{self.tag:05d}".encode()
        self.tag += 1
        deadline = self.command_deadline() if deadline is None else deadline
        self.send(tag + b" " + command + b"\r\n", deadline)
        replies = []
        fetched = None
        oauth_round = 0
        for _ in range(32):
            line = self.line(MAX_LINE, deadline)
            if line.startswith(tag + b" "):
                fields = line.split(maxsplit=2)
                if len(fields) < 2:
                    raise ProtocolError("Missing IMAP tagged status")
                status = fields[1].upper()
                if status == b"OK":
                    if oauth_response is not None and oauth_round != 1:
                        raise ProtocolError("Unexpected IMAP OAuth success")
                    return replies, line, fetched
                if status in {b"NO", b"BAD"}:
                    raise _Refused(f"IMAP {command.split()[0].decode()} returned {status.decode()}")
                raise ProtocolError("Unknown IMAP tagged status")
            if oauth_response is not None and line.rstrip(b"\r\n").split(b" ", 1)[0] == b"+":
                if oauth_round == 0 and line.strip() == b"+":
                    self.send(oauth_response + b"\r\n", deadline)
                elif oauth_round == 1 and line.strip() != b"+":
                    self.send(b"\r\n", deadline)
                else:
                    raise ProtocolError("Unexpected IMAP OAuth challenge")
                oauth_round += 1
            elif fetch and (match := FETCH.fullmatch(line)):
                attributes = match[1]
                literal = LITERAL.search(attributes)
                if literal is None:
                    if not attributes.endswith(b")") or b"FLAGS" not in _fields([attributes[:-1]]):
                        raise ProtocolError("Unexpected IMAP FETCH response")
                    continue
                size = int(literal[1])
                if (fetched is not None or not 0 < size <= min(MAX_PAYLOAD, self.remaining_bytes)
                        or (literal.start() and attributes[literal.start() - 1:literal.start()] != b" ")):
                    raise ProtocolError("Duplicate, malformed or oversized IMAP fetch literal")
                raw = self.literal(size, deadline)
                self.remaining_bytes -= len(raw)
                suffix = self.line(MAX_LINE, deadline)
                if not suffix.endswith(b")\r\n") or not suffix.startswith((b")", b" ")):
                    raise ProtocolError("Unexpected IMAP fetch literal suffix")
                fields = _fields([attributes[:literal.start()], suffix[:-3]])
                if not {b"UID", b"INTERNALDATE"} <= fields.keys():
                    raise ProtocolError("Missing IMAP FETCH UID or INTERNALDATE")
                fetched = dict(uid=_uint(fields[b"UID"]), internaldate=_timestamp(fields[b"INTERNALDATE"]),
                               raw_b64=b64encode(raw).decode())
            elif line.startswith(b"* ") and not line.rstrip().endswith(b"}") and (
                not line.upper().startswith(b"* BYE") or command == b"LOGOUT"
            ):
                if fetch and b" FETCH " in line.upper():
                    raise ProtocolError("Unexpected IMAP FETCH response")
                replies.append(line)
            else:
                raise ProtocolError("Unexpected IMAP response")
        raise ProtocolError("Too many IMAP responses")

    def examine(self, folder):
        lines, status, _ = self.command(b"EXAMINE " + _quote(folder.encode("ascii")))
        if not status.split(maxsplit=2)[-1].upper().startswith(b"[READ-ONLY]"):
            raise ProtocolError("IMAP folder was not confirmed read-only")
        epochs = []
        for flag in (b"UIDVALIDITY", b"UIDNEXT"):
            values = [match[1] for line in (*lines, status)
                      if (match := re.match(rb"[^ ]+ OK \[" + flag + rb" ([0-9]+)\]", line, re.IGNORECASE))]
            if len(values) != 1:
                raise ProtocolError("Missing or duplicate IMAP UID metadata")
            epochs.append(_uint(values[0]))
        counts = [int(match[1]) for line in lines if (match := EXISTS.fullmatch(line))]
        if self.provider is not None and (len(counts) != 1 or counts[0] >= epochs[1]):
            raise ProtocolError("Missing or invalid IMAP EXISTS count")
        return *epochs, counts[0] if self.provider is not None else None

    def verify_folder(self, capture):
        validity, next_uid, count = self.examine(capture["id"])
        if validity != capture["uidvalidity"] or next_uid < capture["uidnext"]:
            raise ProtocolError("IMAP UID epoch changed during inspection")
        if next_uid != capture["uidnext"] or count != capture.get("exists"):
            raise ProtocolError("IMAP folder changed during inspection")

    def capture_folder(self, capture, search_filter=None):
        validity, next_uid, count = self.examine(capture["id"])
        capture.update(uidvalidity=validity, uidnext=next_uid)
        if self.provider is not None:
            capture.update(exists=count, uid_scanned_through=0)
        # For an empty folder, one bounded SEARCH confirms the advertised count even after many expunges.
        page_size = self.provider.uid_page_size if self.provider is not None and count and search_filter is None else next_uid
        for page, start in enumerate(range(1, next_uid, page_size)):
            stop = min(start + page_size, next_uid) - 1
            remaining = MAX_MESSAGES - len(capture["messages"])
            if page >= MAX_PAGES:
                raise ProtocolError("IMAP folder exceeded its search page budget")
            query = f"UID SEARCH UID {start}:{stop}".encode()
            lines, _, _ = self.command(query if search_filter is None else query + b" " + search_filter)
            searches = [line.split()[2:] for line in lines if line.upper().split()[:2] == [b"*", b"SEARCH"]]
            if len(searches) != 1 or len(searches[0]) > remaining:
                raise ProtocolError("Missing or oversized IMAP UID SEARCH result")
            uids = [_uint(raw) for raw in searches[0]]
            if len(set(uids)) != len(uids) or any(not start <= uid <= stop for uid in uids):
                raise ProtocolError("Conflicting IMAP UID SEARCH result")
            for uid in sorted(uids):
                _, _, item = self.command(f"UID FETCH {uid} (UID INTERNALDATE BODY.PEEK[])".encode(), fetch=True)
                if item is None or item["uid"] != uid:
                    raise ProtocolError("IMAP FETCH did not prove the requested UID")
                capture["messages"].append(item)
            if self.provider is not None:
                capture["uid_scanned_through"] = stop
        if search_filter is None and count is not None and len(capture["messages"]) != count:
            raise ProtocolError("IMAP UID search did not cover the folder message count")
        self.verify_folder(capture)
        capture["complete"] = True


def scan(store, *, fixture_socket=None, fixture_ca=None, account, deadline, provider=None, date_window=None):
    names = FOLDERS if provider is None else dict(provider.folders)
    folders = {role: dict(id=folder, complete=False, messages=[], unavailable="Folder not reached")
               for role, folder in names.items()}
    unavailable = ["Deleted, purged or never-forwarded evidence may be unavailable"]
    peer = None
    search_filter = None
    if date_window is not None:
        since, before = [f"{day.day}-{MONTHS[day.month - 1].decode()}-{day.year:04d}" for day in date_window]
        search_filter = f"SINCE {since} BEFORE {before}".encode()
    try:
        with _IMAP(store, fixture_socket, fixture_ca, deadline=deadline, provider=provider,
                   historical_inspection=date_window is not None) as wire:
            peer = digest(wire.socket.getpeercert(binary_form=True))
            if not wire.line(MAX_LINE, wire.command_deadline()).upper().startswith(b"* OK "):
                raise ProtocolError("Expected an IMAP server greeting")
            deadline = wire.command_deadline()
            if provider is not None and provider.auth == "xoauth2":
                wire.command(b"AUTHENTICATE XOAUTH2", oauth_response=provider.oauth_response(deadline), deadline=deadline)
            else:
                secret = b"fixture" if provider is None else provider.password(deadline)
                login = account if provider is None else provider.login_account
                wire.command(b"LOGIN " + _quote(login.encode("ascii")) + b" " + _quote(secret), deadline=deadline)
            for capture in folders.values():
                capture["unavailable"] = ""
                try:
                    wire.capture_folder(capture, search_filter)
                except _Refused as error:
                    capture["unavailable"] = str(error)
                except OSError as error:
                    capture["unavailable"] = str(error)
                    raise
            if provider is not None:
                # A folder can grow while another folder is being read.
                for capture in folders.values():
                    if capture["complete"]:
                        try:
                            wire.verify_folder(capture)
                        except (ProtocolError, TimeoutError) as error:
                            capture.update(complete=False, unavailable=str(error))
            wire.command(b"LOGOUT")
    except OSError as error:
        unavailable.append(f"IMAP session: {error}")
        if all(capture["complete"] for capture in folders.values()):
            # Preserve captured evidence while recording a failed session.
            folders["trash"].update(complete=False, unavailable=str(error))
    result = dict(format="leadforge-imap-capture-v1", account=account, folders=folders, unavailable=unavailable,
                  peer_certificate_sha256=peer)
    if provider is not None:
        result.update(format="leadforge-imap-capture-v2", tls_hostname=provider.hostname, login=provider.login_account)
    if date_window is not None:
        result.update(format="leadforge-imap-history-v1", since=date_window[0].isoformat(),
                      before=date_window[1].isoformat())
    return result
