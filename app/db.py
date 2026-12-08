"""Connection pool and a transaction runner that retries on deadlock/serialization errors.

Retrying a whole transaction is safe here because every write path is idempotent
(event_id is a primary key, so a retried batch can never be applied twice).
"""
import time
from pathlib import Path

import psycopg
from psycopg import errors
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app import config

_pool: ConnectionPool | None = None
RETRYABLE = (errors.DeadlockDetected, errors.SerializationFailure, errors.LockNotAvailable)
MAX_ATTEMPTS = 8


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(config.DATABASE_URL, min_size=2, max_size=config.POOL_MAX,
                               kwargs={"row_factory": dict_row}, open=True)
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def run_tx(fn, *, isolation: str | None = None, read_only: bool = False):
    """Run fn(cursor) in one transaction; retry the whole thing on transient conflicts."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        with pool().connection() as conn:
            try:
                with conn.transaction():
                    with conn.cursor() as cur:
                        if isolation or read_only:
                            mode = f"ISOLATION LEVEL {isolation}" if isolation else ""
                            ro = "READ ONLY" if read_only else ""
                            cur.execute(f"SET TRANSACTION {mode} {ro}")
                        return fn(cur)
            except RETRYABLE:
                if attempt == MAX_ATTEMPTS:
                    raise
                time.sleep(0.005 * attempt)


def init_schema() -> None:
    sql = (Path(__file__).parent / "schema.sql").read_text()
    with psycopg.connect(config.DATABASE_URL, autocommit=True) as conn:
        # serialise schema creation when two replicas start together
        conn.execute("SELECT pg_advisory_lock(999)")
        try:
            conn.execute(sql)
        finally:
            conn.execute("SELECT pg_advisory_unlock(999)")


# ---------------------------------------------------------------- advisory locks
# Lock namespace (classid): 0 = chain-wide close lock, 1 = per store.
def lock_close_shared(cur):
    cur.execute("SELECT pg_advisory_xact_lock_shared(0, 0)")


def lock_close_exclusive(cur):
    cur.execute("SELECT pg_advisory_xact_lock(0, 0)")


def lock_stores(cur, store_ids):
    # Sorted order => two transactions can never wait on each other in a cycle.
    for s in sorted(set(store_ids)):
        cur.execute("SELECT pg_advisory_xact_lock(1, hashtext(%s))", (s,))
