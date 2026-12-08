"""Loyalty points as a PN-counter CRDT.

Each store owns one counter row per account with two grow-only numbers: earned and burned.
balance = sum(earned) - sum(burned). Addition is commutative and ingest is exactly-once,
so balances converge whatever order stores upload in.

Negative-balance policy: an offline burn that drives the balance below 0 is accepted
(the customer already got the reward), the account is flagged, and ONLINE burns are
refused until later earns bring it back to >= 0. Earns repay the deficit automatically.
"""
from app import db
from app.giftcards import Declined, _api_event


def get(cur, account_id: str) -> dict:
    cur.execute("SELECT store_id, earned, burned FROM loyalty_counters WHERE account_id = %s ORDER BY store_id",
                (account_id,))
    counters = cur.fetchall()
    cur.execute("SELECT event_id, balance_after, action FROM loyalty_flags WHERE account_id = %s ORDER BY event_id",
                (account_id,))
    flags = cur.fetchall()
    balance = sum(c["earned"] - c["burned"] for c in counters)
    return {"account_id": account_id, "balance": balance, "counters": counters, "flags": flags,
            "burns_blocked": balance < 0}


def burn_online(account_id: str, points: int, key: str) -> dict:
    event_id = f"online:{key}"

    def tx(cur):
        db.lock_close_shared(cur)
        cur.execute("SELECT balance FROM loyalty_accounts WHERE account_id = %s FOR UPDATE", (account_id,))
        row = cur.fetchone()
        cur.execute("SELECT 1 FROM events WHERE event_id = %s", (event_id,))
        if cur.fetchone():
            return {"status": "approved", "replay": True, **get(cur, account_id)}
        balance = row["balance"] if row else 0
        if balance < 0:
            raise Declined("burns_blocked_negative_balance", balance=balance)
        if points <= 0 or balance < points:
            raise Declined("insufficient_points", balance=balance)
        _api_event(cur, {"event_id": event_id, "type": "loyalty_burn", "account_id": account_id,
                         "points": points, "store_id": None})
        return {"status": "approved", "replay": False, **get(cur, account_id)}
    return db.run_tx(tx)
