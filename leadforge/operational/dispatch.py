"""SMTP submission through the authoritative SQLite dispatch fence."""

from base64 import b64encode
from dataclasses import dataclass
import re
import sqlite3
import time

from .provider import PAYLOAD_TIMEOUT, Provider, TLSWire
from .store import Denied, Message, OperationalStore, require
from .synthetic import MAX_PAYLOAD, ProtocolError, address_header, digest, header, message_id, parse_mail

GREETING = b'220 leadforge-synthetic ESMTP\r\n'
SMTP_TIMEOUT = 5.0
REPLY_LINE = re.compile(rb'([2-5][0-9]{2})(?:([ -])([\x20-\x7e\t]*))?\r\n')


@dataclass(frozen=True)
class DispatchResult:
    attempt: str
    state: str
    evidence: str


def _validated_wire_payload(approved, payload, *, synthetic, reply_to=None):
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
    require(message_id(mail) == approved.id and (not synthetic or approved.id.endswith('.test'))
            and address_header(mail, 'From', synthetic=synthetic) == approved.sender
            and address_header(mail, 'To', synthetic=synthetic) == approved.recipient
            and header(mail, 'Sender', optional=True) is None
            and ((reply_to is None and header(mail, 'Reply-To', optional=True) is None)
                 or address_header(mail, 'Reply-To', synthetic=synthetic) == (reply_to or approved.sender))
            and message_id(mail, 'In-Reply-To', optional=True) == approved.in_reply_to
            and str(header(mail, 'Subject')) == approved.subject and digest(body) == approved.body_sha256
            and digest(payload) == approved.payload_sha256, 'Outbound bytes differ from approved identity')
    return re.sub(rb'(?m)^\.', b'..', payload) + b'.\r\n'


class _Rejected(Exception):
    def __init__(self, stage, code, lines):
        self.permanent_rejection = None
        if stage in {'MAIL FROM', 'RCPT TO', 'DATA', 'Final DATA'}:
            diagnostic = '\n'.join(line.decode('ascii') for line in lines)
            if stage != 'MAIL FROM' and 500 <= code <= 599 and any(re.match(rb'(?:5\.7\.\d{1,3}|5\.1\.1)(?:\s|$)', line[4:])
                                         for line in lines):
                self.permanent_rejection = diagnostic
            super().__init__(f'{stage}: SMTP {diagnostic}')
        else:
            super().__init__(f'{stage}: SMTP {code}')


class _SMTP(TLSWire):
    def reply(self, stage, expected, deadline):
        first = None
        lines = []
        raw_lines = []
        for _ in range(32):
            line = self.line(512, deadline)
            match = REPLY_LINE.fullmatch(line)
            if not match or (first is not None and first != match[1]):
                raise ProtocolError(f'Malformed SMTP reply during {stage}')
            first = match[1]
            lines.append(match[3] or b'')
            raw_lines.append(line.removesuffix(b'\r\n'))
            if match[2] != b'-':
                code = int(first)
                if 400 <= code <= 599:
                    raise _Rejected(stage, code, raw_lines)
                if code not in expected:
                    raise ProtocolError(f'Unexpected SMTP reply during {stage}: {code}')
                return code, lines
        raise ProtocolError(f'SMTP reply has too many lines during {stage}')

    def command(self, command, stage, expected, *, deadline=None):
        if self.buffer:
            raise ProtocolError(f'Unsolicited SMTP reply before {stage}')
        deadline = self.command_deadline() if deadline is None else deadline
        self.send(command + b'\r\n', deadline)
        return self.reply(stage, expected, deadline)

    def ehlo(self):
        domain = (self.provider.account.rsplit('@', 1)[1] if self.provider and not self.provider.loopback
                  else 'leadforge.test')
        _, lines = self.command(b'EHLO ' + domain.encode('ascii'), 'EHLO', {250})
        return [line.upper().split() for line in lines[1:] if line.strip()]

    def authenticate(self):
        if self.provider is None:
            if self.line(512, self.command_deadline()) != GREETING:
                raise ProtocolError('Synthetic SMTP greeting required')
            self.ehlo()
            self.command(b'AUTH PLAIN AGZpeHR1cmUAZml4dHVyZQ==', 'AUTH', {235})
            return
        self.reply('Greeting', {220}, self.command_deadline())
        extensions = self.ehlo()
        if self.provider.tls == 'starttls':
            if [b'STARTTLS'] not in extensions:
                raise ProtocolError('SMTP server did not offer STARTTLS')
            deadline = self.command_deadline()
            self.command(b'STARTTLS', 'STARTTLS', {220}, deadline=deadline)
            self.start_tls(deadline)
            extensions = self.ehlo()
        mechanism = b'XOAUTH2' if self.provider.auth == 'xoauth2' else b'PLAIN'
        if not any(entry[0] == b'AUTH' and mechanism in entry[1:] for entry in extensions):
            raise ProtocolError(f'SMTP server did not offer AUTH {mechanism.decode()} over TLS')
        deadline = self.command_deadline()
        if mechanism == b'XOAUTH2':
            credential = self.provider.oauth_response(deadline)
        else:
            credential = b64encode(b'\0' + self.provider.login_account.encode('ascii')
                                   + b'\0' + self.provider.password(deadline))
        command = b'AUTH ' + mechanism
        if len(command) + len(credential) + 3 > 512:
            self.command(command, 'AUTH challenge', {334}, deadline=deadline)
            command = credential
        else:
            command += b' ' + credential
        expected = {235, 334} if mechanism == b'XOAUTH2' else {235}
        code, _ = self.command(command, 'AUTH', expected, deadline=deadline)
        if code == 334:
            self.command(b'', 'AUTH', {235}, deadline=deadline)
            raise ProtocolError('Unexpected SMTP success after an OAuth error challenge')


def dispatch(store, launch_id, approved: Message, payload: bytes, *, fixture_socket=None, fixture_ca=None, provider=None,
             owner_digest=None):
    """Submit through either transport with the same exact one-use reservation."""
    require(type(store) is OperationalStore, 'Authoritative SQLite store required')
    owner_submission = owner_digest is not None
    mode = store.status()['mode']
    require(mode == ('owner' if owner_submission else 'sandbox'), 'Candidate is held inactive or wrong dispatch mode')
    require((provider is None and fixture_socket is not None and fixture_ca is not None)
            or (type(provider) is Provider and provider.protocol == 'smtp'
                and fixture_socket is None and fixture_ca is None), 'Choose one SMTP transport')
    reply_to = None
    if owner_submission:
        from .owner import validate_submission

        require(provider is not None, 'Owner submission requires a live SMTP profile')
        reply_to = validate_submission(store, provider, launch_id, approved, owner_digest)
    else:
        require(provider is None or provider.loopback, 'Live provider connectivity is disabled')
        require(provider is None or approved.sender == provider.account, 'SMTP account differs from approved sender')
    frame = _validated_wire_payload(approved, payload, synthetic=provider is None, reply_to=reply_to)
    deadline = time.monotonic() + (SMTP_TIMEOUT if provider is None else provider.deadlines.total)
    wire = _SMTP(store, fixture_socket, fixture_ca, hostname='smtp.leadforge.test', deadline=deadline,
                 provider=provider, owner_submission=owner_submission)
    attempt = store.reserve(launch_id, approved, require_reviewed=True,
                            mailbox_format='leadforge-imap-capture-v1' if provider is None
                            else 'leadforge-imap-capture-v2',
                            mailbox_login=None if provider is None else provider.login_account)
    handoff = None
    payload_started = False
    permanent_rejection = None
    try:
        with wire:
            wire.authenticate()
            wire.command(f'MAIL FROM:<{approved.sender}>'.encode('ascii'), 'MAIL FROM', {250})
            wire.command(f'RCPT TO:<{approved.recipient}>'.encode('ascii'), 'RCPT TO', {250, 251})
            handoff = store.arm(attempt)
            wire.command(b'DATA', 'DATA', {354})
            if wire.buffer:
                raise ProtocolError('Unsolicited SMTP reply before payload')
            if owner_submission:
                validate_submission(store, provider, launch_id, approved, owner_digest)
            with store.payload_fence(handoff, payload=payload, envelope_sender=approved.sender,
                                     recipients=(approved.recipient,)):
                payload_deadline = wire.command_deadline(PAYLOAD_TIMEOUT)
                wire.remaining(payload_deadline)
                payload_started = True
                wire.send(frame, payload_deadline)
            code, _ = wire.reply('Final DATA', {250}, wire.command_deadline())
            evidence = f'Final DATA: SMTP {code}'
            state = 'accepted'
    except _Rejected as exc:
        state, evidence = 'rejected', str(exc)
        permanent_rejection = exc.permanent_rejection
        if owner_submission:
            from .deliverability import classify_failure

            if classify_failure("", evidence) == "authentication_rejection":
                permanent_rejection = evidence
    except (Denied, OSError, sqlite3.Error) as exc:
        state = 'ambiguous' if payload_started else 'rejected'
        evidence = f'{"Payload outcome unknown" if payload_started else "Stopped before payload"}: {exc}'

    if handoff is None:
        store.cancel(attempt, evidence=evidence, permanent_rejection=permanent_rejection)
    else:
        store.record_result(handoff, state, evidence=evidence, permanent_rejection=permanent_rejection)
    return DispatchResult(attempt, state, evidence)
