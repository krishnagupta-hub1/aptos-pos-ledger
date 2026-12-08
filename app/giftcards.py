"""Gift cards: exact online redemption + escrow leases that bound offline overspend.

Invariant J (checked under the card's row lock on every lease grant and online redeem):

    balance - sum(lease.granted - lease.used) >= -overspend_limit

Offline terminals may only spend what their lease still has left. Therefore the total
offline spend is <= sum(granted), so after every offline redeem has been uploaded,
balance >= -overspend_limit. The worst-case overspend per card is the configured limit.
"""
from datetime import timezone

from app import clock, db
from app.ingest import insert_and_apply


class Declined(Exception):
    def __init__(self, reason: str, **info):
        super().__init__(reason)
        self.reason = reason
        self.info = info


def _lock_card(cur, card_id):
    cur.execute("SELECT * FROM giftcards WHERE card_id = %s FOR UPDATE", (card_id,))
    card = cur.fetchone()
    if card is None:
        raise Declined("unknown_card")
    cur.execute("SELECT COALESCE(SUM(granted - used), 0) AS reserved FROM giftcard_leases WHERE card_id = %s",
                (card_id,))
    card["reserved"] = int(cur.fetchone()["reserved"])
    return card


def _api_event(cur, ev: dict):
    """Write an API-originated event to the log and project it (same path as batch ingest)."""
    ev["occurred_at"] = clock.now(cur).astimezone(timezone.utc)
    ev["business_date"] = clock.business_date(ev["occurred_at"]) if ev.get("store_id") else None
    if ev.get("store_id"):
        db.lock_stores(cur, [ev["store_id"]])
    is_new, _ = insert_and_apply(cur, ev, "api:" + ev["event_id"], clock.business_date(ev["occurred_at"]))
    if is_new:
        cur.execute("""INSERT INTO applied_batches (batch_id, new_events, duplicates, net_delta)
                       VALUES (%s, 1, 0, 0) ON CONFLICT DO NOTHING""", ("api:" + ev["event_id"],))
    return is_new


def issue(card_id: str, amount: int, overspend_limit: int | None = None) -> dict:
    def tx(cur):
        db.lock_close_shared(cur)
        ev = {"event_id": f"issue:{card_id}", "type": "giftcard_issue", "card_id": card_id, "amount": amount}
        if overspend_limit is not None:
            ev["overspend_limit"] = overspend_limit
        _api_event(cur, ev)
        return get(cur, card_id)
    return db.run_tx(tx)


def grant_lease(card_id: str, store_id: str, amount: int, max_per_store: int) -> dict:
    def tx(cur):
        card = _lock_card(cur, card_id)
        cur.execute("SELECT granted, used FROM giftcard_leases WHERE card_id = %s AND store_id = %s",
                    (card_id, store_id))
        lease = cur.fetchone() or {"granted": 0, "used": 0}
        outstanding = lease["granted"] - lease["used"] + amount
        if amount <= 0 or outstanding > max_per_store:
            raise Declined("lease_above_store_cap", cap=max_per_store)
        if card["balance"] - (card["reserved"] + amount) < -card["overspend_limit"]:
            raise Declined("lease_exceeds_overspend_bound", balance=card["balance"],
                           reserved=card["reserved"], limit=card["overspend_limit"])
        cur.execute("""INSERT INTO giftcard_leases (card_id, store_id, granted) VALUES (%s, %s, %s)
                       ON CONFLICT (card_id, store_id) DO UPDATE SET granted = giftcard_leases.granted + %s
                       RETURNING granted, used""", (card_id, store_id, amount, amount))
        row = cur.fetchone()
        return {"card_id": card_id, "store_id": store_id, "granted": row["granted"], "used": row["used"],
                "available_offline": row["granted"] - row["used"]}
    return db.run_tx(tx)


def release_lease(card_id: str, store_id: str) -> dict:
    """Store is back online and has uploaded everything: return the unused part of its lease."""
    def tx(cur):
        _lock_card(cur, card_id)
        cur.execute("""UPDATE giftcard_leases SET granted = used WHERE card_id = %s AND store_id = %s
                       RETURNING granted, used""", (card_id, store_id))
        row = cur.fetchone()
        return {"card_id": card_id, "store_id": store_id, "released": row is not None}
    return db.run_tx(tx)


def redeem_online(card_id: str, amount: int, key: str, store_id: str | None = None) -> dict:
    event_id = f"online:{key}"

    def tx(cur):
        db.lock_close_shared(cur)
        card = _lock_card(cur, card_id)
        cur.execute("SELECT payload FROM events WHERE event_id = %s", (event_id,))
        if cur.fetchone():                           # idempotent replay of an accepted redeem
            return {"status": "approved", "event_id": event_id, "replay": True, **get(cur, card_id)}
        after = card["balance"] - amount
        if amount <= 0 or after < 0:
            raise Declined("insufficient_balance", balance=card["balance"])
        if after - card["reserved"] < -card["overspend_limit"]:
            raise Declined("balance_reserved_by_offline_leases", balance=card["balance"],
                           reserved=card["reserved"])
        _api_event(cur, {"event_id": event_id, "type": "giftcard_redeem", "mode": "online",
                         "card_id": card_id, "amount": amount, "store_id": store_id})
        return {"status": "approved", "event_id": event_id, "replay": False, **get(cur, card_id)}
    return db.run_tx(tx)


def get(cur, card_id: str) -> dict:
    cur.execute("SELECT card_id, issued, balance, overspend_limit, flagged, overspend FROM giftcards "
                "WHERE card_id = %s", (card_id,))
    card = cur.fetchone()
    if card is None:
        raise Declined("unknown_card")
    cur.execute("SELECT store_id, granted, used FROM giftcard_leases WHERE card_id = %s ORDER BY store_id",
                (card_id,))
    card["leases"] = cur.fetchall()
    cur.execute("SELECT event_id, store_id, balance_after, reason FROM giftcard_flags WHERE card_id = %s "
                "ORDER BY event_id", (card_id,))
    card["flags"] = cur.fetchall()
    return card
