"""Restricted mail account profiles and deadline-bound TLS transport."""

from base64 import b64encode
from dataclasses import dataclass, field
from ipaddress import ip_address
import os
from pathlib import Path
import socket
import ssl
import stat
import time

from .store import Denied, require
from .synthetic import ProtocolError, check_deadline, decode, read_fixture
from .validation import DOMAIN, email

MAILBOX_ROLES = frozenset({"sent", "inbox", "spam", "all_mail", "trash"})
PAYLOAD_TIMEOUT = 0.5
GMAIL_ENDPOINTS = {"imap": ("imap.gmail.com", {(993, "implicit")}),
                   "smtp": ("smtp.gmail.com", {(465, "implicit"), (587, "starttls")})}
SPACEMAIL_HOST = "mail.spacemail.com"
SPACEMAIL_ENDPOINTS = {"imap": (SPACEMAIL_HOST, {(993, "implicit")}),
                       "smtp": (SPACEMAIL_HOST, {(465, "implicit")})}
SPACEMAIL_QUOTAS = {
    "provider": "Spacemail",
    "trial_hourly_cap": 20,
    "paid_hourly_cap": 500,
    "max_recipients_per_message": 50,
}


def google_submission(hostname):
    return hostname.lower().endswith((".gmail.com", ".google.com", ".googlemail.com"))


def spacemail_submission(hostname):
    host = (hostname or "").lower()
    return host == SPACEMAIL_HOST or host.endswith(".spacemail.com")


def provider_label(hostname):
    host = (hostname or "").lower()
    if spacemail_submission(host):
        return "Spacemail"
    if google_submission(host):
        return "Gmail"
    return host or "unconfigured"


def account_address(value):
    require(isinstance(value, str) and len(value) <= 254 and email(value) == value,
            "A canonical single account address is required")
    return value


def folder_names(folders):
    require(isinstance(folders, dict) and folders.keys() == MAILBOX_ROLES
            and all(isinstance(name, str) and 0 < len(name) <= 256 and name.isascii()
                    and name.isprintable() and name == name.strip() for name in folders.values())
            and len({name.casefold() for name in folders.values()}) == len(MAILBOX_ROLES)
            and folders["inbox"].upper() == "INBOX", "Distinct names for all five mailbox roles are required")
    return folders


@dataclass(frozen=True)
class Deadlines:
    connect: float = 2.0
    command: float = 2.0
    total: float = 10.0

    def __post_init__(self):
        require(all(type(value) in (int, float) and 0.01 <= value <= maximum
                    for value, maximum in ((self.connect, 30), (self.command, 60), (self.total, 240))),
                "Invalid provider deadlines")


def load_env_secret(path: Path, env_key: str, *, deadline: float | None = None) -> bytes:
    """Read one KEY=VALUE secret from an owner-only (0600) dotenv file without logging it."""
    if deadline is not None:
        check_deadline(deadline)
    if not isinstance(env_key, str) or not env_key.strip() or "=" in env_key:
        raise ProtocolError("Invalid credential key name")
    target = Path(path)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and info.st_mode & 0o077 == 0
                and info.st_size <= 16384,
                "Private owner-only credential file required",
            )
            content = stream.read(16385).decode("utf-8", errors="strict")
    except (OSError, ValueError, UnicodeDecodeError):
        raise ProtocolError("Provider credential unavailable") from None
    secret_str = None
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, sep, val = line.partition("=")
        if sep != "=":
            continue
        if key.strip() == env_key:
            cleaned = val.strip()
            if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"'", '"'}:
                cleaned = cleaned[1:-1]
            secret_str = cleaned
            break
    if not secret_str:
        raise ProtocolError("Configured credential key is missing")
    secret = secret_str.encode("ascii", errors="strict")
    if not (0 < len(secret) <= 4096 and all(32 <= byte <= 126 for byte in secret)):
        raise ProtocolError("Invalid provider secret")
    if deadline is not None:
        check_deadline(deadline)
    return secret


def preflight_smtp_auth(
    *,
    hostname: str,
    port: int,
    login: str,
    secret_file: Path,
    secret_env_key: str = "GMAIL_APP_PASSWORD",
    timeout: float = 10.0,
) -> dict:
    """Verify TLS + EHLO + SMTP AUTH only. Never issues MAIL FROM, RCPT TO, or DATA."""
    account_address(login)
    require(isinstance(hostname, str) and DOMAIN.fullmatch(hostname), "Valid DNS hostname required")
    require(type(port) is int and 0 < port <= 65535, "Valid port required")
    require(os.environ.get("LEADFORGE_STRICT_OFFLINE") != "1", "Live provider connectivity is disabled")
    started = time.monotonic()
    deadline = started + max(1.0, min(float(timeout), 30.0))
    t0 = time.monotonic()
    secret = load_env_secret(secret_file, secret_env_key, deadline=deadline)
    cred_s = round(time.monotonic() - t0, 5)
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    t1 = time.monotonic()
    raw_sock = socket.create_connection((hostname, port), timeout=max(0.1, deadline - time.monotonic()))
    try:
        tls_sock = ctx.wrap_socket(raw_sock, server_hostname=hostname)
        tls_version = tls_sock.version()
        with tls_sock:
            tls_sock.settimeout(max(0.1, deadline - time.monotonic()))
            with tls_sock.makefile("rb") as reader:
                greeting = reader.readline(1024)
                connect_s = round(time.monotonic() - t1, 5)
                if not greeting.startswith(b"220"):
                    raise ProtocolError("Unexpected SMTP greeting")
                t2 = time.monotonic()
                tls_sock.sendall(b"EHLO leadforge.local\r\n")
                ehlo_code = 0
                while True:
                    line = reader.readline(1024)
                    if not line:
                        raise ProtocolError("Provider closed connection during EHLO")
                    if len(line) >= 4 and line[:3].isdigit():
                        ehlo_code = int(line[:3])
                        if line[3:4] != b"-":
                            break
                ehlo_s = round(time.monotonic() - t2, 5)
                if ehlo_code != 250:
                    raise ProtocolError(f"Unexpected EHLO status: {ehlo_code}")
                t3 = time.monotonic()
                cred = b64encode(b"\0" + login.encode("ascii") + b"\0" + secret)
                tls_sock.sendall(b"AUTH PLAIN " + cred + b"\r\n")
                auth_line = reader.readline(1024)
                auth_s = round(time.monotonic() - t3, 5)
                auth_code = int(auth_line[:3]) if len(auth_line) >= 3 and auth_line[:3].isdigit() else 0
                enhanced = ""
                parts = auth_line.decode("ascii", errors="replace").split()
                if len(parts) >= 2 and parts[1].count(".") == 2:
                    enhanced = parts[1]
                try:
                    tls_sock.sendall(b"QUIT\r\n")
                except OSError:
                    pass
                return {
                    "operation": "SMTP AUTH preflight only",
                    "mail_transaction_commands": 0,
                    "hostname": hostname,
                    "port": port,
                    "login": login,
                    "tls": tls_version,
                    "credential_load_seconds": cred_s,
                    "connection_tls_greeting_seconds": connect_s,
                    "ehlo_smtp_code": ehlo_code,
                    "ehlo_seconds": ehlo_s,
                    "authentication_seconds": auth_s,
                    "smtp_auth_code": auth_code,
                    "enhanced_status": enhanced,
                    "outcome": "authenticated" if auth_code == 235 else "rejected",
                    "total_seconds": round(time.monotonic() - started, 5),
                }
    except Exception:
        try:
            raw_sock.close()
        except OSError:
            pass
        raise


@dataclass(frozen=True)
class Provider:
    protocol: str
    account: str
    hostname: str
    address: str
    port: int
    tls: str
    secret_file: Path = field(repr=False)
    ca_file: Path | None = None
    deadlines: Deadlines = Deadlines()
    folders: tuple[tuple[str, str], ...] = ()
    uid_page_size: int = 512
    login: str | None = None
    auth: str = "password"
    secret_env_key: str | None = None

    def __post_init__(self):
        account_address(self.account)
        require(self.protocol in {"smtp", "imap"} and self.tls in {"implicit", "starttls"}
                and (self.protocol == "smtp" or self.tls == "implicit"), "Unsupported provider protocol or TLS mode")
        require(isinstance(self.hostname, str) and len(self.hostname) <= 253
                and DOMAIN.fullmatch(self.hostname), "A DNS TLS hostname is required")
        require(isinstance(self.address, str), "A numeric loopback provider address is required")
        try:
            address = ip_address(self.address)
        except ValueError:
            raise Denied("A numeric loopback provider address is required") from None
        hostname, endpoints = GMAIL_ENDPOINTS[self.protocol]
        sm_host, sm_endpoints = SPACEMAIL_ENDPOINTS[self.protocol]
        require(self.auth in {"password", "xoauth2"}
                or (self.auth == "app_password" and (self.protocol == "imap" or address.is_global)),
                "Unsupported provider authentication")
        gmail = self.hostname == hostname and self.auth in {"xoauth2", "app_password"}
        spacemail = self.hostname == sm_host and self.auth == "password" and (self.port, self.tls) in sm_endpoints
        independent = (self.protocol == "smtp"
                       and not google_submission(self.hostname)
                       and not spacemail_submission(self.hostname)
                       and self.auth == "password")
        allowed_endpoint = (self.port, self.tls) in (sm_endpoints if spacemail else endpoints)
        require(getattr(address, "scope_id", None) is None and (address.is_loopback or (
                address.is_global and not address.is_multicast and (gmail or spacemail or independent)
                and allowed_endpoint and self.ca_file is None)),
                "Live provider connectivity is disabled")
        account_address(self.login_account)
        require(type(self.port) is int and 0 < self.port <= 65535 and type(self.deadlines) is Deadlines
                and isinstance(self.secret_file, Path) and self.secret_file.is_absolute()
                and (self.ca_file is None or isinstance(self.ca_file, Path) and self.ca_file.is_absolute()),
                "Invalid provider port, deadline or file path")
        require(type(self.folders) is tuple and type(self.uid_page_size) is int and 1 <= self.uid_page_size <= 2048,
                "Invalid mailbox configuration")
        if self.protocol == "imap":
            require(len(self.folders) == len(MAILBOX_ROLES), "All five mailbox roles are required")
            folder_names(dict(self.folders))
        else:
            require(not self.folders, "SMTP does not accept mailbox folders")

    @classmethod
    def load(cls, path, *, protocol, owner_hostname=None):
        """Load an explicit profile. There is no environment or legacy settings fallback."""
        try:
            config = decode(read_fixture(path, limit=16 * 1024, deadline=time.monotonic() + 2))
            require(isinstance(config, dict), "Provider configuration must be an object")
            if owner_hostname is not None:
                require(protocol == "smtp" and config.get("hostname") == owner_hostname
                        and os.environ.get("LEADFORGE_STRICT_OFFLINE") != "1", "Owner SMTP profile mismatch")
                if "address" not in config:
                    addresses = socket.getaddrinfo(owner_hostname, None, type=socket.SOCK_STREAM)
                    config["address"] = next((item[4][0] for item in addresses if ip_address(item[4][0]).is_global), None)
            paths = {key: Path(config.pop(key)) for key in ("secret_file", "ca_file") if key in config}
            bounds = Deadlines(**config.pop("deadlines", {}))
            folders = tuple(folder_names(config.pop("folders")).items()) if "folders" in config else ()
            return cls(protocol=protocol, deadlines=bounds, folders=folders, **paths, **config)
        except (ValueError, OSError, TypeError, AttributeError, RecursionError):
            raise Denied("Invalid or restricted provider configuration") from None

    def password(self, deadline):
        """Read the single account credential without carrying it in profile or evidence bytes."""
        if self.secret_env_key is not None:
            return load_env_secret(self.secret_file, self.secret_env_key, deadline=deadline)
        check_deadline(deadline)
        try:
            fd = os.open(self.secret_file, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                        and info.st_mode & 0o077 == 0 and info.st_size <= 4098, "Private provider secret required")
                secret = stream.read(4099).removesuffix(b"\n").removesuffix(b"\r")
                require(0 < len(secret) <= 4096 and secret.isascii()
                        and all(32 <= byte <= 126 for byte in secret), "Invalid provider secret")
        except (OSError, ValueError):
            raise ProtocolError("Provider credential unavailable") from None
        check_deadline(deadline)
        return secret

    @property
    def login_account(self):
        return self.account if self.login is None else self.login

    @property
    def loopback(self):
        return ip_address(self.address).is_loopback

    def oauth_response(self, deadline):
        return b64encode(b"user=" + self.login_account.encode("ascii") + b"\x01auth=Bearer "
                         + self.password(deadline) + b"\x01\x01")


class TLSWire:
    """One protocol connection with a monotonic deadline across each I/O operation."""

    def __init__(self, store, endpoint, ca_file, *, hostname, deadline, provider=None, historical_inspection=False, owner_submission=False):
        self.provider = provider
        if provider is None:
            endpoint = Path(endpoint).absolute()
            require(endpoint.parent.resolve() == store.path.parent and endpoint.name.endswith(".sock"),
                    "Synthetic socket must be beside the scratch database")
            self.family, self.endpoint = socket.AF_UNIX, str(endpoint)
            self.hostname = hostname
            self.bounds = Deadlines()
        else:
            if not provider.loopback:
                permitted = (historical_inspection and provider.protocol == "imap") or (
                    owner_submission and provider.protocol == "smtp" and store.status()["mode"] == "owner")
                require(permitted and os.environ.get("LEADFORGE_STRICT_OFFLINE") != "1",
                        "Live provider connectivity is disabled")
            address = ip_address(provider.address)
            self.family = socket.AF_INET if address.version == 4 else socket.AF_INET6
            self.endpoint = (str(address), provider.port)
            self.hostname, ca_file, self.bounds = provider.hostname, provider.ca_file, provider.deadlines
        self.deadline = deadline
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.hostname_checks_common_name = False
        if ca_file is None and provider is not None:
            self.context.load_default_certs()
        else:
            ca = read_fixture(ca_file, limit=64 * 1024, deadline=deadline).decode("ascii")
            self.context.load_verify_locations(cadata=ca)
        self.buffer = b""

    def __enter__(self):
        deadline = self.command_deadline(self.bounds.connect)
        self.socket = socket.socket(self.family, socket.SOCK_STREAM)
        try:
            self.socket.settimeout(self.remaining(deadline))
            self.socket.connect(self.endpoint)
            if self.provider is None or self.provider.tls == "implicit":
                self.start_tls(deadline)
        except BaseException:
            self.socket.close()
            raise
        return self

    def start_tls(self, deadline):
        if self.buffer:
            raise ProtocolError("Unsolicited plaintext before TLS handshake")
        self.socket = self.context.wrap_socket(self.socket, server_hostname=self.hostname,
                                               do_handshake_on_connect=False)
        self.socket.settimeout(self.remaining(deadline))
        self.socket.do_handshake()

    def __exit__(self, *_exc):
        self.socket.close()

    def command_deadline(self, limit=None):
        return min(self.deadline, time.monotonic() + (self.bounds.command if limit is None else limit))

    def remaining(self, deadline):
        remaining = min(deadline, self.deadline) - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Provider protocol deadline exceeded")
        return remaining

    def send(self, payload, deadline):
        # SSLSocket.sendall may restart its timeout on every partial write.
        pending = memoryview(payload)
        while pending:
            self.socket.settimeout(self.remaining(deadline))
            amount = self.socket.send(pending[:16384])
            if not amount:
                raise ProtocolError("Provider stopped accepting writes")
            pending = pending[amount:]

    def _receive(self, size, deadline):
        self.socket.settimeout(self.remaining(deadline))
        chunk = self.socket.recv(size)
        if not chunk:
            raise ProtocolError("Provider closed the connection")
        return chunk

    def line(self, limit, deadline):
        self.remaining(deadline)
        while b"\r\n" not in self.buffer:
            if len(self.buffer) >= limit:
                raise ProtocolError("Protocol reply line exceeds limit")
            self.buffer += self._receive(min(4096, limit - len(self.buffer)), deadline)
        line, self.buffer = self.buffer.split(b"\r\n", 1)
        if len(line) + 2 > limit:
            raise ProtocolError("Protocol reply line exceeds limit")
        return line + b"\r\n"

    def literal(self, size, deadline):
        self.remaining(deadline)
        chunks = [self.buffer[:size]]
        self.buffer = self.buffer[size:]
        remaining = size - len(chunks[0])
        while remaining:
            chunk = self._receive(min(65536, remaining), deadline)
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
