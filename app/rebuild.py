"""Rebuild every read model from the log, and a canonical SHA-256 over the totals.

Replay merges events and day_close_log by their shared sequence (seq). Per store, seq
order equals the order the live system applied things (the store lock is held while
seq is assigned), and each event carries the booked_date fixed at ingest. Replay never
reads the wall clock, so the same log always produces byte-identical totals.
"""
import hashlib

from app import db, projector

READ_MODELS = ["stores", "sales", "parked", "store_days", "adjustments", "giftcards", "giftcard_flags",
               "loyalty_counters", "loyalty_accounts", "loyalty_flags"]


def replay(cur) -> int:
    cur.execute("TRUNCATE " + ", ".join(READ_MODELS))
    cur.execute("UPDATE close_state SET closed_through = NULL WHERE id = 1")
    cur.execute("UPDATE giftcard_leases SET used = 0")
    cur.execute("""
        SELECT 'e' AS src, seq, event_id, type, store_id, business_date, booked_date, payload FROM events
        UNION ALL
        SELECT 'c', seq, NULL, NULL, store_id, business_date, NULL, NULL FROM day_close_log
        ORDER BY seq""")
    rows = cur.fetchall()
    for r in rows:
        if r["src"] == "c":
            if r["store_id"] == "*":
                projector.close_chain_through(cur, r["business_date"])
            else:
                projector.close_store_through(cur, r["store_id"], r["business_date"])
            continue
        ev = dict(r["payload"])
        ev.update(event_id=r["event_id"], type=r["type"], store_id=r["store_id"],
                  business_date=r["business_date"], booked_date=r["booked_date"])
        projector.apply(cur, ev)
    return len(rows)


def rebuild() -> dict:
    def tx(cur):
        db.lock_close_exclusive(cur)
        # block new log writes for the duration; readers keep seeing the old models until commit
        cur.execute("LOCK TABLE events, day_close_log IN SHARE MODE")
        n = replay(cur)
        return {"replayed": n, "sha256": totals_hash(cur)}
    return db.run_tx(tx)


def totals_hash(cur) -> str:
    h = hashlib.sha256()
    cur.execute("""SELECT store_id, business_date, sales, returns, voids, adj_in, closed
                   FROM store_days ORDER BY store_id, business_date""")
    for r in cur.fetchall():
        h.update(f"D|{r['store_id']}|{r['business_date']}|{r['sales']}|{r['returns']}|{r['voids']}|"
                 f"{r['adj_in']}|{int(r['closed'])}\n".encode())
    cur.execute("""SELECT store_id, source_event_id, kind, booked_date, original_date, amount
                   FROM adjustments ORDER BY store_id, source_event_id, kind""")
    for r in cur.fetchall():
        h.update(f"A|{r['store_id']}|{r['source_event_id']}|{r['kind']}|{r['booked_date']}|"
                 f"{r['original_date']}|{r['amount']}\n".encode())
    return h.hexdigest()


def current_hash() -> str:
    return db.run_tx(totals_hash, isolation="REPEATABLE READ", read_only=True)
