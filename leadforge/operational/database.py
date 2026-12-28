"""SQLite connections, validation and isolated snapshot publication."""

from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import tempfile
import time

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "migrations_v2"
SCHEMA_NAMES = ("v2_001_lean_operational.sql", "v2_002_operational_authority.sql")
APPLICATION_ID = 1279676240
VERSION = 2
LEGACY_OWNER_VERSION = 3
OWNER_VERSION = 4
BUSY_SECONDS = 1.0


def connect(path, *, readonly=False):
    mode = "ro" if readonly else "rw"
    conn = sqlite3.connect(
        Path(path).absolute().as_uri() + f"?mode={mode}",
        uri=True, isolation_level=None, timeout=BUSY_SECONDS,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = FULL")
        return conn
    except BaseException:
        conn.close()
        raise


def require_schema(conn):
    if (
        conn.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
        or conn.execute("PRAGMA user_version").fetchone()[0] not in (VERSION, LEGACY_OWNER_VERSION, OWNER_VERSION)
    ):
        raise ValueError("Unsupported operational database schema")


def validate(conn):
    require_schema(conn)
    if [row[0] for row in conn.execute("PRAGMA integrity_check")] != ["ok"]:
        raise ValueError("SQLite integrity check failed")
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("SQLite foreign key check failed")


@contextmanager
def transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


@contextmanager
def publish_new(destination):
    """Stage on the destination filesystem and publish without replacing an existing file."""
    target = Path(destination)
    with tempfile.TemporaryDirectory(prefix=".operational-", dir=target.parent) as temp:
        staged = Path(temp) / "stage.db"
        staged.touch(mode=0o600, exist_ok=False)
        yield staged
        with staged.open("rb") as checkpoint:
            os.fsync(checkpoint.fileno())
        os.link(staged, target)
        fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def schema_inputs():
    return {name: (SCHEMA_DIR / name).read_bytes() for name in SCHEMA_NAMES}


def create_owner_control(conn):
    conn.execute(Path(__file__).with_name("owner_control.sql").read_text(encoding="utf-8"))
    conn.execute(f"PRAGMA user_version = {OWNER_VERSION}")


def migrate_owner_control(conn):
    """Lift the old owner cap constraint while preserving the control row."""
    if conn.execute("PRAGMA user_version").fetchone()[0] == LEGACY_OWNER_VERSION:
        conn.execute("ALTER TABLE control RENAME TO legacy_owner_control")
        create_owner_control(conn)
        conn.execute("INSERT INTO control SELECT * FROM legacy_owner_control")
        conn.execute("DROP TABLE legacy_owner_control")


def initialize(conn, schemas, *, mode, invalidated_through, daily_cap=None, pacing_seconds=None):
    for name in SCHEMA_NAMES:
        conn.executescript(schemas[name].decode("utf-8"))
    if mode == "owner":
        conn.executescript(Path(__file__).with_name("owner_schema.sql").read_text(encoding="utf-8"))
        create_owner_control(conn)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute(
        """INSERT INTO control(id, mode, stopped, invalidated_through, daily_cap, pacing_seconds)
           VALUES (1, ?, 1, ?, ?, ?)""",
        (mode, invalidated_through, daily_cap, pacing_seconds),
    )


def copy_snapshot(source, destination, *, restore=False):
    """Use SQLite's snapshot API, validate and publish a new private standalone database."""
    with publish_new(destination) as staged:
        with closing(connect(source, readonly=True)) as src, closing(connect(staged)) as dest:
            require_schema(src)
            # Bound retries even if another process holds an exclusive SQLite lock.
            deadline = time.monotonic() + 5

            def bounded(status, remaining, total):
                if status != sqlite3.SQLITE_DONE and time.monotonic() > deadline:
                    raise TimeoutError("SQLite backup deadline exceeded")

            src.backup(dest, pages=128, progress=bounded, sleep=0.025)
            validate(dest)
            if restore:
                state = dest.execute("SELECT mode, stopped FROM control WHERE id=1").fetchone()
                if tuple(state) != ("candidate", 1):
                    raise ValueError("Only stopped candidate snapshots can be restored")
            dest.execute("PRAGMA journal_mode = WAL" if restore else "PRAGMA journal_mode = DELETE")
