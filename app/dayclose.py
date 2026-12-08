"""Day close at 02:00.

A chain close is one transaction under the EXCLUSIVE close lock: every store is frozen
through the same date atomically, and the action is appended to day_close_log so a
rebuild replays it at the same position. Ingest holds the same lock in SHARED mode,
so an event is either fully before a close (counts in the day) or fully after it
(becomes an adjustment) - never half.

Every replica runs the loop; pg_try_advisory_lock elects one worker at a time.
If that replica dies, its session lock is released and another takes over.
"""
import logging
import threading
from datetime import timedelta

import psycopg

from app import clock, config, db, projector

log = logging.getLogger("dayclose")
LEADER_LOCK = 4242


def close_chain_through(through) -> int:
    def tx(cur):
        db.lock_close_exclusive(cur)
        cur.execute("SELECT closed_through FROM close_state WHERE id = 1")
        current = cur.fetchone()["closed_through"]
        if current is not None and current >= through:
            return 0
        n = projector.close_chain_through(cur, through)
        cur.execute("INSERT INTO day_close_log (store_id, business_date) VALUES ('*', %s)", (through,))
        return n
    return db.run_tx(tx)


def close_store_through(store_id: str, through) -> bool:
    def tx(cur):
        db.lock_close_shared(cur)
        db.lock_stores(cur, [store_id])
        changed = projector.close_store_through(cur, store_id, through)
        if changed:
            cur.execute("INSERT INTO day_close_log (store_id, business_date) VALUES (%s, %s)",
                        (store_id, through))
        return changed
    return db.run_tx(tx)


def close_due() -> dict:
    """Close every business day that has fully ended according to the shared clock."""
    def read(cur):
        return clock.business_date(clock.now(cur))
    today = db.run_tx(read)
    through = today - timedelta(days=1)
    closed = close_chain_through(through)
    result = {"closed_through": through.isoformat(), "stores_closed": closed}
    if closed and config.SNAPSHOT_ON_CLOSE:
        from app import rebuild          # local import: rebuild depends on projector, not on us
        result["snapshot"] = rebuild.take_snapshot()
    return result


class Closer(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="day-closer")
        self.stop = threading.Event()

    def run(self):
        conn = None
        while not self.stop.wait(config.CLOSER_INTERVAL_S):
            try:
                if conn is None or conn.closed:
                    conn = psycopg.connect(config.DATABASE_URL, autocommit=True)
                got = conn.execute("SELECT pg_try_advisory_lock(%s)", (LEADER_LOCK,)).fetchone()[0]
                if got:
                    close_due()
            except Exception:  # keep the loop alive; next tick retries
                log.exception("day close tick failed")
                conn = None
