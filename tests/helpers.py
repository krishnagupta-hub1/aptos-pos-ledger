from datetime import datetime, timedelta, timezone

from app import db, queries
from app.ingest import ingest_batch

IST = timezone(timedelta(hours=5, minutes=30))
MON = datetime(2026, 12, 7, 12, 0, tzinfo=IST)   # Monday noon, business date 2026-12-07


def sale(eid, amount, store="S12", at=MON):
    return {"event_id": eid, "type": "sale", "store_id": store, "occurred_at": at, "amount": amount}


def ret(eid, sale_id, amount, store="S12", at=MON):
    return {"event_id": eid, "type": "return", "store_id": store, "sale_id": sale_id,
            "occurred_at": at, "amount": amount}


def void(eid, sale_id, store="S12", at=MON):
    return {"event_id": eid, "type": "void", "store_id": store, "sale_id": sale_id, "occurred_at": at}


def redeem(eid, card, amount, store, at=MON):
    return {"event_id": eid, "type": "giftcard_redeem", "store_id": store, "card_id": card,
            "amount": amount, "occurred_at": at, "mode": "offline"}


def loyalty(eid, account, points, store, burn=False, at=MON):
    return {"event_id": eid, "type": "loyalty_burn" if burn else "loyalty_earn", "store_id": store,
            "account_id": account, "points": points, "occurred_at": at}


_n = 0


def send(*events, batch_id=None):
    global _n
    _n += 1
    return ingest_batch(batch_id or f"b{_n}", list(events))


def set_clock(ts):
    db.run_tx(lambda cur: cur.execute("UPDATE clock_override SET fixed_now = %s WHERE id = 1", (ts,)))


def day(store, d):
    rows = queries.days(store, d)
    return rows[0] if rows else None


def effective_map() -> dict:
    return {(r["store_id"], r["business_date"]): r["effective_total"]
            for r in queries.days() if r["effective_total"] != 0}


def as_reference_events(events):
    out = []
    for e in events:
        e = dict(e)
        e["occurred_at"] = e["occurred_at"].isoformat()
        out.append(e)
    return out
