"""The single synthetic SMTP dispatch adapter for the Phase 2 sandbox."""

from dataclasses import dataclass
import re
import sqlite3
import time

from .store import Denied, Message, OperationalStore, require
from .synthetic import FixtureWire, MAX_PAYLOAD, ProtocolError, address_header, digest, header, message_id, parse_mail

GREETING = b'220 leadforge-synthetic ESMTP\r\n'
SMTP_TIMEOUT = 5.0
PAYLOAD_TIMEOUT = 0.5
REPLY_LINE = re.compile(rb'([2-5][0-9]{2})([ -])[\x20-\x7e\t]*\r\n')


@dataclass(frozen=True)
class DispatchResult:
    attempt: str
    state: str
    evidence: str


def _validated_wire_payload(approved, payload):
    require(type(approved) is Message and type(payload) is bytes and 0 < len(payload) <= MAX_PAYLOAD,
            'An approved message and bounded immutable payload are required')
    headers, separator, body = payload.partition(b'\r\n\r\n')
    require(headers and separator and body and payload.endswith(b'\r\n') and payload.isascii()
            and not re.search(rb'[^\x09\x0a\x0d\x20-\x7e]|(?<!\r)\n|\r(?!\n)', payload)
            and all(len(line) <= 998 for line in payload.split(b'\r\n')), 'Invalid SMTP wire bytes')
    mail = parse_mail(payload)
    require(not any(part.defects for part in mail.walk())
            and not any(key.lower() in {'cc', 'bcc'} or key.lower().startswith('resent-') for key in mail.keys()),
            'Malformed or ambiguous outbound headers')
    require(message_id(mail) == approved.id and approved.id.endswith('.test')
            and address_header(mail, 'From') == approved.sender and address_header(mail, 'To') == approved.recipient
            and message_id(mail, 'In-Reply-To', optional=True) == approved.in_reply_to
            and str(header(mail, 'Subject')) == approved.subject and digest(body) == approved.body_sha256
            and digest(payload) == approved.payload_sha256, 'Outbound bytes differ from approved identity')
    return re.sub(rb'(?m)^\.', b'..', payload) + b'.\r\n'


class _Rejected(Exception):
    pass


class _SMTP(FixtureWire):
    def reply(self, stage, expected, deadline):
        first = None
        for _ in range(32):
            line = self.line(512, deadline)
            match = REPLY_LINE.fullmatch(line)
            if not match or (first is not None and first != match[1]):
                raise ProtocolError(f'Malformed SMTP reply during {stage}')
            first = match[1]
            if match[2] == b' ':
                code = int(first)
                if 400 <= code <= 599:
                    raise _Rejected(f'{stage}: {line.decode("ascii").strip()}')
                if code not in expected:
                    raise ProtocolError(f'Unexpected SMTP reply during {stage}: {code}')
                return f'{stage}: {line.decode("ascii").strip()}'
        raise ProtocolError(f'SMTP reply has too many lines during {stage}')

    def command(self, command, stage, expected):
        if self.buffer:
            raise ProtocolError(f'Unsolicited SMTP reply before {stage}')
        deadline = self.command_deadline()
        self.send(command + b'\r\n', deadline)
        return self.reply(stage, expected, deadline)


def dispatch(store, launch_id, approved: Message, payload: bytes, *, fixture_socket, fixture_ca):
    """Dispatch through a local fixture's SMTP conversation with an exact one-use reservation."""
    require(type(store) is OperationalStore, 'Authoritative SQLite store required')
    require(store.status()['mode'] == 'sandbox', 'Candidate is held inactive')
    frame = _validated_wire_payload(approved, payload)
    deadline = time.monotonic() + SMTP_TIMEOUT
    wire = _SMTP(store, fixture_socket, fixture_ca, hostname='smtp.leadforge.test', deadline=deadline)
    attempt = store.reserve(launch_id, approved, require_reviewed=True)
    handoff = None
    payload_started = False
    try:
        with wire:
            if wire.line(512, wire.command_deadline()) != GREETING:
                raise ProtocolError('Synthetic SMTP greeting required')
            wire.command(b'EHLO leadforge.test', 'EHLO', {250})
            wire.command(b'AUTH PLAIN AGZpeHR1cmUAZml4dHVyZQ==', 'AUTH', {235})
            wire.command(f'MAIL FROM:<{approved.sender}>'.encode('ascii'), 'MAIL FROM', {250})
            wire.command(f'RCPT TO:<{approved.recipient}>'.encode('ascii'), 'RCPT TO', {250, 251})
            handoff = store.arm(attempt)
            wire.command(b'DATA', 'DATA', {354})
            if wire.buffer:
                raise ProtocolError('Unsolicited SMTP reply before payload')
            with store.payload_fence(handoff, payload=payload, envelope_sender=approved.sender,
                                     recipients=(approved.recipient,)):
                payload_started = True
                wire.send(frame, wire.command_deadline(PAYLOAD_TIMEOUT))
            evidence = wire.reply('Final DATA', {250}, wire.command_deadline())
            state = 'accepted'
    except _Rejected as exc:
        state, evidence = 'rejected', str(exc)
    except (Denied, OSError, sqlite3.Error) as exc:
        state = 'ambiguous' if payload_started else 'rejected'
        evidence = f'{"Payload outcome unknown" if payload_started else "Stopped before payload"}: {exc}'

    if handoff is None:
        store.cancel(attempt, evidence=evidence)
    else:
        store.record_result(handoff, state, evidence=evidence)
    return DispatchResult(attempt, state, evidence)
