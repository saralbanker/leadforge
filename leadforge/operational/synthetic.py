"""Input validation shared by the offline Phase 2 entry points."""

from email import policy
from email.parser import BytesParser
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import ssl
import stat
import time

from .store import canonical_json, require
from .validation import MESSAGE_ID, email

MAX_PAYLOAD = 256 * 1024
MAX_ARTIFACT = 16 * 1024 * 1024
CONNECT_TIMEOUT = 2.0
COMMAND_TIMEOUT = 2.0


def digest(raw):
    return sha256(raw).hexdigest()


def encode(obj):
    return canonical_json(obj).encode('utf-8')


def check_deadline(deadline):
    if time.monotonic() >= deadline:
        raise TimeoutError('Synthetic operation exceeded its total deadline')


def read_fixture(path, *, limit=MAX_ARTIFACT, deadline):
    """Read one bounded local file; refuse symlinks, devices and blocking pipes."""
    check_deadline(deadline)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        metadata = os.fstat(stream.fileno())
        require(stat.S_ISREG(metadata.st_mode) and metadata.st_size <= limit,
                'Fixture must be a bounded regular file')
        raw = stream.read(limit + 1)
        require(len(raw) <= limit, 'Fixture exceeds size limit')
    check_deadline(deadline)
    return raw


def write_artifact(path, raw):
    from .database import publish_new

    with publish_new(Path(path)) as staged:
        staged.write_bytes(raw)


def decode(raw):
    def unique_pairs(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), 'Duplicate JSON keys')
        return obj

    def invalid_constant(_value):
        require(False, 'Nonfinite JSON value')

    return json.loads(raw.decode('utf-8'), object_pairs_hook=unique_pairs, parse_constant=invalid_constant)


def synthetic_address(raw):
    value = email(raw)
    require(value == raw.lower() and value.endswith('.test'), 'Synthetic .test address required')
    return value


def parse_mail(raw):
    return BytesParser(policy=policy.default).parsebytes(raw)


def header(message, name, *, optional=False):
    values = message.get_all(name, [])
    if optional and not values:
        return None
    require(len(values) == 1 and not getattr(values[0], 'defects', ()), f'Invalid {name} header')
    return values[0]


def address_header(message, name):
    value = header(message, name)
    require(len(value.addresses) == 1 and all(group.display_name is None for group in value.groups),
            f'{name} must contain exactly one mailbox')
    return synthetic_address(value.addresses[0].addr_spec)


def message_id(message, name='Message-ID', *, optional=False):
    value = header(message, name, optional=optional)
    if value is None:
        return None
    value = str(value).strip()
    require(value.startswith('<') and value.endswith('>') and MESSAGE_ID.fullmatch(value[1:-1]),
            f'Invalid exact {name}')
    return value[1:-1]


class ProtocolError(OSError):
    pass


class FixtureWire:
    """Verified TLS over a local fixture socket, with monotonic bounds on every read/write."""

    def __init__(self, store, endpoint, ca_file, *, hostname, deadline):
        endpoint = Path(endpoint).absolute()
        require(endpoint.parent.resolve() == store.path.parent and endpoint.name.endswith('.sock'),
                'Synthetic socket must be beside the scratch database')
        self.endpoint = endpoint
        self.hostname = hostname
        self.deadline = deadline
        ca = read_fixture(ca_file, limit=64 * 1024, deadline=deadline).decode('ascii')
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.load_verify_locations(cadata=ca)
        self.buffer = b''

    def __enter__(self):
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        deadline = self.command_deadline(CONNECT_TIMEOUT)
        try:
            connection.settimeout(self.remaining(deadline))
            connection.connect(str(self.endpoint))
            self.socket = self.context.wrap_socket(connection, server_hostname=self.hostname,
                                                   do_handshake_on_connect=False)
            try:
                self.socket.settimeout(self.remaining(deadline))
                self.socket.do_handshake()
            except BaseException:
                self.socket.close()
                raise
        finally:
            connection.close()
        return self

    def __exit__(self, *_exc):
        self.socket.close()

    def command_deadline(self, limit=COMMAND_TIMEOUT):
        return min(self.deadline, time.monotonic() + limit)

    def remaining(self, deadline):
        remaining = min(deadline, self.deadline) - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Synthetic protocol deadline exceeded')
        return remaining

    def send(self, payload, deadline):
        # SSLSocket.sendall may restart its timeout on every partial write.
        pending = memoryview(payload)
        while pending:
            self.socket.settimeout(self.remaining(deadline))
            amount = self.socket.send(pending[:16384])
            if not amount:
                raise ProtocolError('Synthetic provider stopped accepting writes')
            pending = pending[amount:]

    def _receive(self, size, deadline):
        self.socket.settimeout(self.remaining(deadline))
        chunk = self.socket.recv(size)
        if not chunk:
            raise ProtocolError('Synthetic provider closed the connection')
        return chunk

    def line(self, limit, deadline):
        while b'\r\n' not in self.buffer:
            if len(self.buffer) >= limit:
                raise ProtocolError('Protocol reply line exceeds limit')
            self.buffer += self._receive(min(4096, limit - len(self.buffer)), deadline)
        line, self.buffer = self.buffer.split(b'\r\n', 1)
        if len(line) + 2 > limit:
            raise ProtocolError('Protocol reply line exceeds limit')
        return line + b'\r\n'

    def literal(self, size, deadline):
        chunks = [self.buffer[:size]]
        self.buffer = self.buffer[size:]
        remaining = size - len(chunks[0])
        while remaining:
            chunk = self._receive(min(65536, remaining), deadline)
            chunks.append(chunk)
            remaining -= len(chunk)
        return b''.join(chunks)
