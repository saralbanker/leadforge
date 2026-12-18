"""Input validation shared by the offline Phase 2 entry points."""

from email import policy
from email.parser import BytesParser
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import time

from .store import canonical_json, require
from .validation import MESSAGE_ID, email

MAX_PAYLOAD = 256 * 1024
MAX_ARTIFACT = 16 * 1024 * 1024


def digest(raw):
    return sha256(raw).hexdigest()


def encode(obj):
    return canonical_json(obj).encode('utf-8')


def check_deadline(deadline):
    if time.monotonic() >= deadline:
        raise TimeoutError('Operation exceeded its total deadline')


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


def wire_address(raw):
    value = email(raw)
    require(value == raw, 'Noncanonical wire mailbox address')
    return value


def parse_mail(raw):
    return BytesParser(policy=policy.default).parsebytes(raw)


def header(message, name, *, optional=False):
    values = message.get_all(name, [])
    if optional and not values:
        return None
    require(len(values) == 1 and not getattr(values[0], 'defects', ()), f'Invalid {name} header')
    return values[0]


def address_header(message, name, *, synthetic=True):
    value = header(message, name)
    require(len(value.addresses) == 1 and all(group.display_name is None for group in value.groups),
            f'{name} must contain exactly one mailbox')
    address = value.addresses[0].addr_spec
    return synthetic_address(address) if synthetic else wire_address(address)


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
