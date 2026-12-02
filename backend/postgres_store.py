"""PostgreSQL cache connections, transactions, and retention."""
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, Full, LifoQueue
from threading import Lock

import psycopg
from psycopg.rows import tuple_row

from postgres_batch import COMMANDS, TransactionBatch
from postgres_errors import StorageConflict, StorageError
from postgres_lease import Lease
from postgres_statements import Statements


class PostgresStore:
    def __init__(self, connect, ttl):
        self.connect = connect
        self.ttl_seconds = ttl
        self.idle = LifoQueue(maxsize=8)
        self.schema_lock = Lock()
        self.initialized = False

    @contextmanager
    def transaction(self):
        connection = None
        try:
            try:
                connection = self.idle.get_nowait()
            except Empty:
                connection = self.connect()
            with connection.transaction(), connection.cursor(row_factory=tuple_row) as cursor:
                yield cursor
        except (psycopg.errors.SerializationFailure, psycopg.errors.DeadlockDetected) as exc:
            raise StorageConflict() from exc
        except psycopg.Error as exc:
            raise StorageError() from exc
        finally:
            if connection is not None:
                if connection.closed or connection.broken:
                    connection.close()
                else:
                    try:
                        self.idle.put_nowait(connection)
                    except Full:
                        connection.close()

    def ensure_schema(self):
        if self.initialized:
            return
        with self.schema_lock:
            if not self.initialized:
                with self.transaction() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(67513914680342)")
                    cursor.execute("""
                        SELECT to_regclass('pms_cache_entries'), to_regclass('pms_cache_items'),
                               to_regclass('pms_daily_metrics')
                    """)
                    if None in cursor.fetchone():
                        cursor.execute(Path(__file__).with_name("postgres_cache.sql").read_text(encoding="utf-8"))
                self.initialized = True

    @contextmanager
    def batch(self):
        self.ensure_schema()
        with self.transaction() as cursor:
            yield TransactionBatch(Statements(cursor, self.ttl_seconds))

    def __getattr__(self, name):
        if name not in COMMANDS:
            raise AttributeError(name)

        def call(*args, **kwargs):
            with self.batch() as batch:
                getattr(batch, name)(*args, **kwargs)
                return batch.execute()[0]

        return call

    def lock(self, name, *, timeout, blocking=True, blocking_timeout=None):
        return Lease(self, name, timeout, blocking, blocking_timeout)

    def purge_expired(self, limit=100):
        self.ensure_schema()
        with self.transaction() as cursor:
            cursor.execute("""
                WITH expired AS (
                    SELECT id FROM pms_cache_entries WHERE expires_at <= now()
                    ORDER BY expires_at LIMIT %s FOR UPDATE SKIP LOCKED
                )
                DELETE FROM pms_cache_entries WHERE id IN (SELECT id FROM expired)
            """, (limit,))
            removed = cursor.rowcount
            if cursor.execute("SELECT to_regclass('hotel_knowledge_corpora')").fetchone()[0]:
                cursor.execute("""
                    WITH expired AS (
                        SELECT scope FROM hotel_knowledge_corpora WHERE expires_at <= now()
                        ORDER BY expires_at LIMIT %s FOR UPDATE SKIP LOCKED
                    )
                    DELETE FROM hotel_knowledge_corpora WHERE scope IN (SELECT scope FROM expired)
                """, (limit,))
                removed += cursor.rowcount
            return removed

    def snapshot_metadata(self, key, summary_day):
        names = (key, key + ":error", key + ":writer", key + ":pending",
                 f"{key}:daily:{summary_day}" if summary_day is not None else None)
        with self.batch() as batch:
            return batch.statements.run("""
                WITH entries AS (
                    SELECT * FROM pms_cache_entries
                    WHERE name = ANY(%s) AND expires_at > statement_timestamp()
                )
                SELECT COALESCE((
                    SELECT jsonb_object_agg(i.field, i.value)
                    FROM entries e JOIN pms_cache_items i ON i.entry_id = e.id
                    WHERE e.name = %s AND i.field IN ('@snapshot', '@event', '@polled_through', '@revision')
                ), '{}'::jsonb),
                (SELECT value FROM entries WHERE name = %s),
                EXISTS (SELECT 1 FROM entries WHERE name = %s),
                (SELECT count(*) FROM entries e JOIN pms_cache_items i ON i.entry_id = e.id WHERE e.name = %s),
                COALESCE((SELECT round(extract(epoch FROM expires_at - statement_timestamp()))::int
                          FROM entries WHERE name = %s), -2),
                (SELECT value FROM entries WHERE name = %s)
            """, (list(names), *names[:4], key, names[4])).fetchone()
