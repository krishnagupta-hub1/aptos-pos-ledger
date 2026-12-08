"""Batch ingest: exactly-once effects on top of at-least-once delivery.

One batch = one transaction:
  1. shared chain-close lock (day close takes it exclusively, so closes and ingest serialise)
  2. per-store advisory locks in sorted order (no global lock on the ledger)
  3. INSERT ... ON CONFLICT (event_id) DO NOTHING RETURNING seq  -> only new events are projected
  4. applied_batches row written in the same transaction (lets readers prove atomicity)
Deadlocks / serialisation failures retry the whole transaction (safe: steps are idempotent).
"""
import json

from psycopg.types.json import Jsonb

from app import clock, db, projector


def _prepare(ev: dict) -> dict:
    ev = dict(ev)
    ev["business_date"] = clock.business_date(ev["occurred_at"]) if ev.get("store_id") else None
    return ev


def insert_and_apply(cur, ev: dict, batch_id: str, today) -> tuple[bool, int]:
    """Insert one prepared event into the log; project it if it is new. Returns (is_new, effect)."""
    store = ev.get("store_id")
    booked = None
    if store and ev["type"] in projector.STORE_EVENTS:
        booked = projector.booked_date_for(projector.last_closed(cur, store), today)
    payload = {k: v for k, v in ev.items() if k not in ("business_date", "booked_date")}
    payload["occurred_at"] = ev["occurred_at"].isoformat()
    cur.execute(
        """INSERT INTO events (event_id, type, store_id, terminal_id, occurred_at, business_date,
                               booked_date, payload, batch_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (event_id) DO NOTHING RETURNING seq""",
        (ev["event_id"], ev["type"], store, ev.get("terminal_id"), ev["occurred_at"],
         ev["business_date"], booked, Jsonb(payload), batch_id))
    if cur.fetchone() is None:
        return False, 0
    ev["booked_date"] = booked
    return True, projector.apply(cur, ev)


def ingest_batch(batch_id: str, events: list[dict]) -> dict:
    prepared = [_prepare(e) for e in events]
    # deterministic processing order inside a batch
    prepared.sort(key=lambda e: (e.get("store_id") or "", e["event_id"]))

    def tx(cur):
        db.lock_close_shared(cur)
        db.lock_stores(cur, [e["store_id"] for e in prepared if e.get("store_id")])
        today = clock.business_date(clock.now(cur))
        new = dup = delta = 0
        for ev in prepared:
            is_new, effect = insert_and_apply(cur, ev, batch_id, today)
            if is_new:
                new += 1
                delta += effect
            else:
                dup += 1
        cur.execute("""INSERT INTO applied_batches (batch_id, new_events, duplicates, net_delta)
                       VALUES (%s, %s, %s, %s) ON CONFLICT (batch_id) DO NOTHING""",
                    (batch_id, new, dup, delta))
        return {"batch_id": batch_id, "accepted": new, "duplicates": dup}

    return db.run_tx(tx)


def json_default(o):
    return o.isoformat() if hasattr(o, "isoformat") else str(o)


def dumps(o) -> str:
    return json.dumps(o, default=json_default, sort_keys=True)
