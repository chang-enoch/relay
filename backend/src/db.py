"""Database access: SQLite for local development and tests, Postgres in production.

One connection, numbered SQL migrations, and a transaction helper that appends replay
events and publishes them only after commit. The SQL is written once with `?`
placeholders; the Postgres connection translates them, so every query runs on both.
"""

import json
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
MIGRATION_LOCK = 7_301_942  # Postgres advisory lock: instances starting together migrate one at a time

# A duplicate insert, on either database.
IntegrityError = (sqlite3.IntegrityError, psycopg.IntegrityError)


def iso(dt: datetime) -> str:
    """UTC timestamp as ISO 8601 with a Z suffix, the format stored everywhere."""
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now() -> str:
    return iso(datetime.now(UTC))


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), default=str)


def is_postgres(url: str) -> bool:
    return url.startswith(("postgres://", "postgresql://"))


class Row(dict):
    """A Postgres row that reads like sqlite3.Row: by column name or by position."""

    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _row_factory(cursor: psycopg.Cursor):
    names = [c.name for c in cursor.description or ()]
    return lambda values: Row(zip(names, values))


class PostgresConnection:
    """The slice of the sqlite3.Connection API the app uses, over psycopg."""

    def __init__(self, url: str, **kwargs):
        self.url, self.kwargs = url, kwargs
        self._conn = self._open()

    def _open(self) -> psycopg.Connection:
        # Autocommit, so transactions are exactly the BEGIN/COMMIT the app issues.
        return psycopg.connect(self.url, autocommit=True, row_factory=_row_factory, **self.kwargs)

    def ensure(self) -> None:
        """Reconnect if the server dropped us (a failover or restart), outside a transaction."""
        if self._conn.closed or self._conn.broken:
            self._conn = self._open()

    def execute(self, sql: str, params: tuple | list = ()) -> psycopg.Cursor:
        return self._conn.execute(sql.replace("%", "%%").replace("?", "%s"), params)


def connect(url: str, **pg_kwargs) -> sqlite3.Connection | PostgresConnection:
    if is_postgres(url):
        conn = PostgresConnection(url, **pg_kwargs)
        conn.execute("SELECT pg_advisory_lock(?)", (MIGRATION_LOCK,))
        try:
            migrate(conn)
        finally:
            conn.execute("SELECT pg_advisory_unlock(?)", (MIGRATION_LOCK,))
        return conn
    conn = sqlite3.connect(url, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    return conn


def migrate(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY)")
    applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        version = int(path.name.split("_", 1)[0])
        if version in applied:
            continue
        conn.execute("BEGIN")
        try:
            for statement in path.read_text().split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute("INSERT INTO schema_migrations (version) VALUES (?)", (version,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


class Tx:
    """An open transaction. emit() records a replay event; events are published after commit."""

    def __init__(self, conn):
        self.conn = conn
        self.events: list[dict] = []

    def execute(self, sql: str, params: tuple | list = ()):
        return self.conn.execute(sql, params)

    def one(self, sql: str, params: tuple | list = ()) -> Row | None:
        return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple | list = ()) -> list[Row]:
        return self.conn.execute(sql, params).fetchall()

    def next_sequence(self, session_id: str) -> int:
        # Also locks the session row until commit, so concurrent writers to one room
        # (on any instance) take sequence numbers strictly in turn.
        row = self.one(
            "UPDATE sessions SET event_seq = event_seq + 1 WHERE id = ? RETURNING event_seq",
            (session_id,),
        )
        if row is None:
            raise LookupError("session not found")
        return row[0]

    def emit(self, session_id: str, type_: str, payload: dict, visibility: str = "shared") -> dict:
        seq = self.next_sequence(session_id)
        event = {
            "id": new_id("evt"),
            "sequence": seq,
            "timestamp": now(),
            "type": type_,
            "payload": payload,
            "visibility": visibility,
        }
        self.execute(
            "INSERT INTO events (id, session_id, sequence, timestamp, type, payload, visibility)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (event["id"], session_id, seq, event["timestamp"], type_, dumps(payload), visibility),
        )
        event["session_id"] = session_id
        self.events.append(event)
        return event


class Database:
    """`url` is a SQLite file path or a postgresql:// URL."""

    def __init__(self, url: str, publish: Callable[[list[dict]], None] | None = None, **pg_kwargs):
        self.postgres = is_postgres(url)
        self.conn = connect(url, **pg_kwargs)
        self.publish = publish or (lambda events: None)

    def _ready(self):
        if self.postgres:
            self.conn.ensure()
        return self.conn

    @contextmanager
    def tx(self) -> Iterator[Tx]:
        """BEGIN ... COMMIT; publish emitted events only once committed."""
        conn = self._ready()
        tx = Tx(conn)
        # SQLite: take the write lock up front. Postgres: row locks do the same job.
        conn.execute("BEGIN" if self.postgres else "BEGIN IMMEDIATE")
        try:
            yield tx
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        if tx.events:
            self.publish(tx.events)

    def execute(self, sql: str, params: tuple | list = ()):
        return self._ready().execute(sql, params)

    def one(self, sql: str, params: tuple | list = ()) -> Row | None:
        return self._ready().execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple | list = ()) -> list[Row]:
        return self._ready().execute(sql, params).fetchall()


def purge_expired(db: Database, days: int) -> int:
    cutoff = iso(datetime.now(UTC) - timedelta(days=days))
    return db.execute("DELETE FROM sessions WHERE created_at < ?", (cutoff,)).rowcount


def row_dict(row, json_fields: tuple[str, ...] = ()) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for f in json_fields:
        if d.get(f) is not None:
            d[f] = json.loads(d[f])
    return d
