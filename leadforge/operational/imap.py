"""Bounded, read-only IMAP for the local Phase 2 protocol fixture."""

from base64 import b64encode
from datetime import datetime, timedelta, timezone
import re

from .synthetic import FixtureWire, MAX_PAYLOAD, ProtocolError, digest

FOLDERS = {
    "sent": "[Gmail]/Sent Mail",
    "inbox": "INBOX",
    "spam": "[Gmail]/Spam",
    "all_mail": "[Gmail]/All Mail",
    "trash": "[Gmail]/Trash",
}
MAX_MAILBOX = 6 * 1024 * 1024
MAX_MESSAGES = 2048
MAX_UID = 2**32 - 1
MAX_LINE = 32 * 1024
MONTHS = b"Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
FETCH = re.compile(rb'\* [1-9][0-9]* FETCH \(UID ([0-9]+) INTERNALDATE "([^"]+)" BODY\[\] \{([0-9]+)\}\r\n')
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
        offset = timedelta(hours=int(zone_hour), minutes=int(zone_minute))
        tz = timezone(offset if sign == b"+" else -offset)
        return int(datetime(int(year), MONTHS.index(month.title()) + 1, int(day), int(hour),
                            int(minute), int(second), tzinfo=tz).timestamp())
    except (ValueError, OverflowError) as error:
        raise ProtocolError("Invalid IMAP INTERNALDATE") from error


class _IMAP(FixtureWire):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, hostname="imap.leadforge.test", **kwargs)
        self.tag = 0
        self.remaining_bytes = MAX_MAILBOX

    def command(self, command, *, fetch=False):
        tag = f"P{self.tag:05d}".encode()
        self.tag += 1
        deadline = self.command_deadline()
        self.send(tag + b" " + command + b"\r\n", deadline)
        replies = []
        fetched = None
        for _ in range(32):
            line = self.line(MAX_LINE, deadline)
            if line.startswith(tag + b" "):
                fields = line.split(maxsplit=2)
                if len(fields) < 2:
                    raise ProtocolError("Missing IMAP tagged status")
                status = fields[1]
                if status == b"OK":
                    return replies, line, fetched
                if status in {b"NO", b"BAD"}:
                    raise _Refused(f"IMAP {command.split()[0].decode()} returned {status.decode()}")
                raise ProtocolError("Unknown IMAP tagged status")
            if fetch and (match := FETCH.fullmatch(line)):
                uid, timestamp, size = match.groups()
                if fetched is not None or len(size) > 7 or not 0 < int(size) <= min(MAX_PAYLOAD, self.remaining_bytes):
                    raise ProtocolError("Missing, duplicate or oversized IMAP fetch literal")
                raw = self.literal(int(size), deadline)
                self.remaining_bytes -= len(raw)
                if self.line(MAX_LINE, deadline) != b")\r\n":
                    raise ProtocolError("Unexpected IMAP fetch literal suffix")
                fetched = dict(uid=_uint(uid), internaldate=_timestamp(timestamp), raw_b64=b64encode(raw).decode())
            elif line.startswith(b"* ") and not line.rstrip().endswith(b"}") and (
                not line.startswith(b"* BYE") or command == b"LOGOUT"
            ):
                if fetch and b" FETCH " in line:
                    raise ProtocolError("Unexpected IMAP FETCH response")
                replies.append(line)
            else:
                raise ProtocolError("Unexpected IMAP response")
        raise ProtocolError("Too many IMAP responses")

    def examine(self, folder):
        lines, status, _ = self.command(f'EXAMINE "{folder}"'.encode())
        if b"[READ-ONLY]" not in status:
            raise ProtocolError("IMAP folder was not confirmed read-only")
        epochs = []
        for flag in (b"UIDVALIDITY", b"UIDNEXT"):
            values = [match[1] for line in (*lines, status)
                      if (match := re.search(rb"\[" + flag + rb" ([0-9]+)\]", line))]
            if len(values) != 1:
                raise ProtocolError("Missing or duplicate IMAP UID metadata")
            epochs.append(_uint(values[0]))
        return tuple(epochs)

    def capture_folder(self, folder, capture):
        validity, next_uid = self.examine(folder)
        capture.update(uidvalidity=validity, uidnext=next_uid)
        if next_uid > 1:
            lines, _, _ = self.command(f"UID SEARCH UID 1:{next_uid - 1}".encode())
            searches = [line.split()[2:] for line in lines if line.split()[:2] == [b"*", b"SEARCH"]]
            if len(searches) != 1 or len(searches[0]) > MAX_MESSAGES:
                raise ProtocolError("Missing or oversized IMAP UID SEARCH result")
            uids = [_uint(raw) for raw in searches[0]]
            if len(set(uids)) != len(uids) or any(uid >= next_uid for uid in uids):
                raise ProtocolError("Conflicting IMAP UID SEARCH result")
            for uid in sorted(uids):
                _, _, item = self.command(f"UID FETCH {uid} (UID INTERNALDATE BODY.PEEK[])".encode(), fetch=True)
                if item is None or item["uid"] != uid:
                    raise ProtocolError("IMAP FETCH did not prove the requested UID")
                capture["messages"].append(item)
        final_validity, final_next = self.examine(folder)
        if final_validity != validity or final_next < next_uid:
            raise ProtocolError("IMAP UID epoch changed during inspection")
        capture["complete"] = True


def scan(store, *, fixture_socket, fixture_ca, account, deadline):
    folders = {role: dict(id=folder, complete=False, messages=[], unavailable="Folder not reached")
               for role, folder in FOLDERS.items()}
    unavailable = ["Deleted, purged or never-forwarded evidence may be unavailable"]
    peer = None
    try:
        with _IMAP(store, fixture_socket, fixture_ca, deadline=deadline) as wire:
            peer = digest(wire.socket.getpeercert(binary_form=True))
            if not wire.line(MAX_LINE, wire.command_deadline()).startswith(b"* OK "):
                raise ProtocolError("Expected an IMAP server greeting")
            wire.command(f'LOGIN "{account}" "fixture"'.encode())
            for capture in folders.values():
                capture["unavailable"] = ""
                try:
                    wire.capture_folder(capture["id"], capture)
                except _Refused as error:
                    capture["unavailable"] = str(error)
                except OSError as error:
                    capture["unavailable"] = str(error)
                    raise
            wire.command(b"LOGOUT")
    except OSError as error:
        unavailable.append(f"IMAP session: {error}")
        if all(capture["complete"] for capture in folders.values()):
            # Preserve captured evidence while recording a failed session.
            folders["trash"].update(complete=False, unavailable=str(error))
    return dict(format="leadforge-imap-capture-v1", account=account, folders=folders, unavailable=unavailable,
                peer_certificate_sha256=peer)
