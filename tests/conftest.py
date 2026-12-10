import os
import socket
import sys
from pathlib import Path
import pytest

LEADFORGE_ROOT = Path(__file__).resolve().parent.parent
if str(LEADFORGE_ROOT) not in sys.path:
    sys.path.insert(0, str(LEADFORGE_ROOT))


@pytest.fixture(scope="session", autouse=True)
def _skip_legacy_bootstrap():
    """Skip the legacy Excel re-import/rescoring pass for every test in this session."""
    os.environ["LEADFORGE_SKIP_BOOTSTRAP"] = "1"
    yield
    os.environ.pop("LEADFORGE_SKIP_BOOTSTRAP", None)


_MAIL_PORTS = {25, 465, 587, 2525, 143, 993}


class _LiveMailBlocked:
    """Stand-in for smtplib/imaplib clients that refuses to open a connection."""

    def __init__(self, *args, **kwargs):
        raise ConnectionRefusedError("live mail connections are blocked in tests")


@pytest.fixture(autouse=True)
def _block_live_mail(monkeypatch):
    """Never let a test talk to a real mail server (smtplib, imaplib, or mail ports)."""
    import imaplib
    import smtplib

    for name in ("SMTP", "SMTP_SSL", "LMTP"):
        monkeypatch.setattr(smtplib, name, _LiveMailBlocked)
    for name in ("IMAP4", "IMAP4_SSL"):
        monkeypatch.setattr(imaplib, name, _LiveMailBlocked)

    real_create_connection = socket.create_connection

    def guarded_create_connection(address, *args, **kwargs):
        host = address[0] if address else ""
        port = address[1] if len(address) > 1 else None
        if port in _MAIL_PORTS:
            raise ConnectionRefusedError(f"live mail connection to {address} blocked in tests")
        if os.environ.get("LEADFORGE_STRICT_OFFLINE") == "1" and host not in ("127.0.0.1", "localhost", "::1"):
            raise ConnectionRefusedError(f"outbound network connection to {address} blocked by LEADFORGE_STRICT_OFFLINE")
        return real_create_connection(address, *args, **kwargs)

    real_connect = socket.socket.connect

    def guarded_socket_connect(self, address):
        host = address[0] if isinstance(address, tuple) and address else ""
        port = address[1] if isinstance(address, tuple) and len(address) > 1 else None
        if port in _MAIL_PORTS:
            raise ConnectionRefusedError(f"live mail socket connect to {address!r} blocked in tests")
        if os.environ.get("LEADFORGE_STRICT_OFFLINE") == "1" and isinstance(address, tuple) and host not in ("127.0.0.1", "localhost", "::1", ""):
            raise ConnectionRefusedError(f"strict offline mode blocked socket connect to {address!r}")
        return real_connect(self, address)

    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    monkeypatch.setattr(socket.socket, "connect", guarded_socket_connect)
    yield


@pytest.fixture
def strict_network_isolation(monkeypatch):
    """Strict OS/socket-level network isolation blocking all non-loopback sockets (ACC-01)."""
    real_connect = socket.socket.connect

    def guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) and address else ""
        if host not in ("127.0.0.1", "localhost", "::1", ""):
            raise ConnectionRefusedError(f"strict network isolation blocked socket connect to {address!r}")
        return real_connect(self, address)

    monkeypatch.setenv("LEADFORGE_STRICT_OFFLINE", "1")
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    yield


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    """Point every test at a freshly migrated temp SQLite DB instead of the real leadforge.db."""
    from leadforge.database import initialize_database

    db_path = tmp_path / "test_leadforge.db"
    monkeypatch.setenv("LEADFORGE_DB_PATH", str(db_path))
    initialize_database()
    yield
