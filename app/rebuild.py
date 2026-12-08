"""Rebuild every read model from the log, snapshots, and a canonical SHA-256 over the totals.

Replay merges events and day_close_log by their shared sequence (seq). Per store, seq
order equals the order the live system applied things (the store lock is held while
seq is assigned), and each event carries the booked_date fixed at ingest. Replay never
reads the wall clock, so the same log always produces byte-identical totals.

Snapshots (Level 3): a snapshot copies every read model at log position S while holding
the EXCLUSIVE close lock. Every writer of the log holds that lock in SHARED mode, so
when the snapshot runs, nothing with seq <= S is still uncommitted. A rebuild then
loads the snapshot and replays only rows with seq > S: cost is O(events since snapshot),
not O(all events). The day closer takes a snapshot after every chain close.
"""
import hashlib

from app import db, projector

READ_MODELS = ["stores", "sales", "parked", "store_days", "adjustments", "giftcards", "giftcard_flags",
               "loyalty_counters", "loyalty_accounts", "loyalty_flags"]
SNAP = {t: f"snap_{t}" for t in READ_MODELS + ["close_state"]}


def _replay_from(cur, after_seq: int) -> int:
    cur.execute("""
        SELECT 'e' AS src, seq, event_id, type, store_id, business_date, booked_date, payload
          FROM events WHERE seq > %(s)s
        UNION ALL
        SELECT 'c', seq, NULL, NULL, store_id, business_date, NULL, NULL
          FROM day_close_log WHERE seq > %(s)s
        ORDER BY seq""", {"s": after_seq})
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


def _clear(cur):
    cur.execute("TRUNCATE " + ", ".join(READ_MODELS))
    cur.execute("UPDATE close_state SET closed_through = NULL WHERE id = 1")
    cur.execute("UPDATE giftcard_leases SET used = 0")


def replay(cur) -> int:
    """Full replay from an empty state."""
    _clear(cur)
    return _replay_from(cur, 0)


def _snapshot_seq(cur) -> int | None:
    cur.execute("SELECT to_regclass('snapshot_meta') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return None
    cur.execute("SELECT seq FROM snapshot_meta WHERE id = 1")
    row = cur.fetchone()
    return row["seq"] if row else None


def take_snapshot() -> dict:
    def tx(cur):
        db.lock_close_exclusive(cur)
        cur.execute("LOCK TABLE events, day_close_log IN SHARE MODE")
        cur.execute("SELECT GREATEST((SELECT COALESCE(MAX(seq), 0) FROM events), "
                    "(SELECT COALESCE(MAX(seq), 0) FROM day_close_log)) AS s")
        seq = cur.fetchone()["s"]
        for src, dst in SNAP.items():
            cur.execute(f"CREATE TABLE IF NOT EXISTS {dst} (LIKE {src})")
            cur.execute(f"TRUNCATE {dst}")
            cur.execute(f"INSERT INTO {dst} SELECT * FROM {src}")
        cur.execute("CREATE TABLE IF NOT EXISTS snap_lease_used (card_id TEXT, store_id TEXT, used BIGINT)")
        cur.execute("TRUNCATE snap_lease_used")
        cur.execute("INSERT INTO snap_lease_used SELECT card_id, store_id, used FROM giftcard_leases")
        cur.execute("CREATE TABLE IF NOT EXISTS snapshot_meta (id INT PRIMARY KEY, seq BIGINT, "
                    "sha256 TEXT, taken_at TIMESTAMPTZ DEFAULT now())")
        h = totals_hash(cur)
        cur.execute("""INSERT INTO snapshot_meta (id, seq, sha256) VALUES (1, %s, %s)
                       ON CONFLICT (id) DO UPDATE SET seq = EXCLUDED.seq, sha256 = EXCLUDED.sha256,
                       taken_at = now()""", (seq, h))
        return {"snapshot_seq": seq, "sha256": h}
    return db.run_tx(tx)


def rebuild(mode: str = "snapshot") -> dict:
    """mode='snapshot' loads the latest snapshot and replays the tail; mode='full' replays everything."""
    def tx(cur):
        db.lock_close_exclusive(cur)
        # block new log writes for the duration; readers keep seeing the old models until commit
        cur.execute("LOCK TABLE events, day_close_log IN SHARE MODE")
        snap = _snapshot_seq(cur) if mode == "snapshot" else None
        _clear(cur)
        if snap is None:
            n = _replay_from(cur, 0)
        else:
            for src, dst in SNAP.items():
                if src == "close_state":
                    cur.execute("UPDATE close_state SET closed_through = "
                                "(SELECT closed_through FROM snap_close_state WHERE id = 1) WHERE id = 1")
                else:
                    cur.execute(f"INSERT INTO {src} SELECT * FROM {dst}")
            cur.execute("""UPDATE giftcard_leases l SET used = s.used FROM snap_lease_used s
                           WHERE s.card_id = l.card_id AND s.store_id = l.store_id""")
            n = _replay_from(cur, snap)
        return {"mode": "snapshot" if snap is not None else "full", "snapshot_seq": snap,
                "replayed": n, "sha256": totals_hash(cur)}
    return db.run_tx(tx)


def drop_snapshot(cur) -> None:
    for dst in list(SNAP.values()) + ["snap_lease_used", "snapshot_meta"]:
        cur.execute(f"DROP TABLE IF EXISTS {dst}")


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
