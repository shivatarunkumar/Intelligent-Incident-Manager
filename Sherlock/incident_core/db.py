"""Postgres connection (psycopg 3) for the IIM database: the incident store and the live event sink.

One connection per Database object, guarded by a lock (the store runs on the main thread, the event sink on its own
thread with its own Database). A dropped connection is reopened once before giving up.
"""

import json
import logging
import threading
from contextlib import contextmanager

log = logging.getLogger(__name__)


def jsonb(value):
    """A JSONB parameter that tolerates datetimes and other non-JSON values (rendered with str())."""
    from psycopg.types.json import Jsonb

    return None if value is None else Jsonb(value, dumps=lambda v: json.dumps(v, default=str))


class Database:
    def __init__(self, url: str):
        self.url = url
        self._conn = None
        self._lock = threading.RLock()

    def _connection(self):
        import psycopg
        from psycopg.rows import dict_row

        if self._conn is None or self._conn.closed:
            # No prepared statements: a migration while the agent runs must not break its queries.
            self._conn = psycopg.connect(self.url, autocommit=True, row_factory=dict_row, connect_timeout=5,
                                         prepare_threshold=None)
        return self._conn

    def _run(self, work):
        import psycopg

        with self._lock:
            for attempt in (1, 2):
                try:
                    return work(self._connection())
                except psycopg.OperationalError:
                    self.close()
                    if attempt == 2:
                        raise

    def execute(self, sql: str, params=None) -> None:
        self._run(lambda conn: conn.execute(sql, params))

    def one(self, sql: str, params=None):
        return self._run(lambda conn: conn.execute(sql, params).fetchone())

    def all(self, sql: str, params=None) -> list:
        return self._run(lambda conn: conn.execute(sql, params).fetchall())

    @contextmanager
    def transaction(self):
        """Yields a connection inside one transaction (committed on success, rolled back on error)."""
        with self._lock:
            conn = self._connection()
            with conn.transaction():
                yield conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:  # noqa: BLE001 - closing a broken connection
                    pass
                self._conn = None
