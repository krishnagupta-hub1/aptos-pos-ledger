"""Reference calculator: the expected answer, computed the simplest possible way.

Shares NO code with app/. It sees the full, de-duplicated event set at once, so arrival
order, duplicates and day closes cannot affect it. The app's effective totals
(own net + late adjustments linked to the day) must equal these exactly.
"""
import hashlib
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Kolkata")


def bdate(occurred_at) -> str:
    if isinstance(occurred_at, str):
        occurred_at = datetime.fromisoformat(occurred_at)
    return (occurred_at.astimezone(TZ) - timedelta(hours=2)).date().isoformat()


def unique(events):
    seen = {}
    for e in events:
        seen.setdefault(e["event_id"], e)
    return list(seen.values())


def store_day_totals(events) -> dict[tuple[str, str], int]:
    """Effective net per (store, business_date). Zero entries are dropped."""
    evs = unique(events)
    sales = {(e["store_id"], e["event_id"]): e for e in evs if e["type"] == "sale"}
    voided = {(e["store_id"], e["sale_id"]) for e in evs if e["type"] == "void"}
    totals = defaultdict(int)
    for key, s in sales.items():
        day = (s["store_id"], bdate(s["occurred_at"]))
        totals[day] += s["amount"]
        if key in voided:
            totals[day] -= s["amount"]
    for e in evs:
        if e["type"] == "return" and (e["store_id"], e["sale_id"]) in sales:
            totals[(e["store_id"], bdate(e["occurred_at"]))] -= e["amount"]
    return {k: v for k, v in totals.items() if v != 0}


def checksum(totals: dict[tuple[str, str], int]) -> str:
    h = hashlib.sha256()
    for (store, day), v in sorted(totals.items()):
        h.update(f"{store}|{day}|{v}\n".encode())
    return h.hexdigest()


def orphan_returns(events) -> int:
    evs = unique(events)
    sales = {(e["store_id"], e["event_id"]) for e in evs if e["type"] == "sale"}
    return sum(1 for e in evs if e["type"] in ("return", "void") and (e["store_id"], e["sale_id"]) not in sales)


def loyalty_balances(events, start: dict[str, int] | None = None) -> dict[str, int]:
    bal = defaultdict(int, start or {})
    for e in unique(events):
        if e["type"] == "loyalty_earn":
            bal[e["account_id"]] += e["points"]
        elif e["type"] == "loyalty_burn":
            bal[e["account_id"]] -= e["points"]
    return dict(bal)


def giftcard_balances(events, issued: dict[str, int]) -> dict[str, int]:
    bal = dict(issued)
    for e in unique(events):
        if e["type"] == "giftcard_redeem":
            bal[e["card_id"]] = bal.get(e["card_id"], 0) - e["amount"]
    return bal
