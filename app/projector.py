"""Applies one NEW event to the read models.

Used by both live ingest and rebuild, so the two can never disagree. The caller must
already hold the store's advisory lock and must call this only for events that were
newly inserted into the log (that is what makes effects exactly-once).

Order independence rules
  * sale    -> sales += amount; then resolves any parked void / returns for it
  * void    -> voids += sale.amount on the SALE's day (once per sale); parked if sale unknown
  * return  -> returns += amount on the RETURN's day; parked if sale unknown
Sums commute, so any arrival order gives the same per-day effective totals.

Closed days
  If the day an amount belongs to is closed (<= store.last_closed), the amount is booked
  as an adjustment into the event's booked_date (an open day), linked to the original day.
"""
from datetime import date

from app import config

FIELD_SIGN = {"sale": ("sales", 1), "return": ("returns", -1), "void": ("voids", -1)}


# ------------------------------------------------------------------ stores / days
def last_closed(cur, store_id: str) -> date | None:
    cur.execute("SELECT last_closed FROM stores WHERE store_id = %s", (store_id,))
    row = cur.fetchone()
    if row:
        return row["last_closed"]
    # New store: it inherits the chain-wide close watermark, so it cannot sneak events
    # into a day that the rest of the chain already reported.
    cur.execute("SELECT closed_through FROM close_state WHERE id = 1")
    watermark = cur.fetchone()["closed_through"]
    cur.execute("INSERT INTO stores (store_id, last_closed) VALUES (%s, %s)", (store_id, watermark))
    return watermark


def booked_date_for(last: date | None, today: date) -> date:
    """The open day a late amount is booked into."""
    if last is not None and today <= last:
        return date.fromordinal(last.toordinal() + 1)
    return today


def _contribute(cur, store_id, original_date, kind, amount, source_event_id, booked_date):
    """Add one amount to the right day. Returns its signed effect on net."""
    field, sign = FIELD_SIGN[kind]
    effect = sign * amount
    last = last_closed(cur, store_id)
    if last is not None and original_date <= last:
        assert booked_date > last, "booked_date must be an open day"
        cur.execute(
            """INSERT INTO adjustments (store_id, source_event_id, kind, booked_date, original_date, amount)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (store_id, source_event_id, kind, booked_date, original_date, effect))
        cur.execute(
            """INSERT INTO store_days (store_id, business_date, adj_in) VALUES (%s, %s, %s)
               ON CONFLICT (store_id, business_date)
               DO UPDATE SET adj_in = store_days.adj_in + EXCLUDED.adj_in""",
            (store_id, booked_date, effect))
    else:
        cur.execute(
            f"""INSERT INTO store_days (store_id, business_date, {field}) VALUES (%s, %s, %s)
                ON CONFLICT (store_id, business_date)
                DO UPDATE SET {field} = store_days.{field} + EXCLUDED.{field}""",
            (store_id, original_date, amount))
    return effect


# ------------------------------------------------------------------ event handlers
def _sale(cur, ev):
    store, sale_id, amount = ev["store_id"], ev["event_id"], int(ev["amount"])
    bd, booked = ev["business_date"], ev["booked_date"]
    cur.execute("INSERT INTO sales (store_id, sale_id, business_date, amount) VALUES (%s, %s, %s, %s)",
                (store, sale_id, bd, amount))
    effect = _contribute(cur, store, bd, "sale", amount, sale_id, booked)

    cur.execute("""DELETE FROM parked WHERE store_id = %s AND sale_id = %s
                   RETURNING event_id, kind, business_date, amount""", (store, sale_id))
    waiting = sorted(cur.fetchall(), key=lambda r: r["event_id"])  # deterministic order
    voided = False
    for p in waiting:
        if p["kind"] == "return":
            effect += _contribute(cur, store, p["business_date"], "return", p["amount"], p["event_id"], booked)
        elif not voided:
            voided = True
            cur.execute("UPDATE sales SET voided = true WHERE store_id = %s AND sale_id = %s", (store, sale_id))
            effect += _contribute(cur, store, bd, "void", amount, p["event_id"], booked)
    return effect


def _park(cur, ev, kind, amount):
    cur.execute("""INSERT INTO parked (event_id, kind, store_id, sale_id, business_date, amount)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (ev["event_id"], kind, ev["store_id"], ev["sale_id"], ev["business_date"], amount))
    return 0


def _return(cur, ev):
    cur.execute("SELECT 1 FROM sales WHERE store_id = %s AND sale_id = %s", (ev["store_id"], ev["sale_id"]))
    if cur.fetchone() is None:
        return _park(cur, ev, "return", int(ev["amount"]))
    return _contribute(cur, ev["store_id"], ev["business_date"], "return", int(ev["amount"]),
                       ev["event_id"], ev["booked_date"])


def _void(cur, ev):
    cur.execute("SELECT business_date, amount, voided FROM sales WHERE store_id = %s AND sale_id = %s",
                (ev["store_id"], ev["sale_id"]))
    sale = cur.fetchone()
    if sale is None:
        return _park(cur, ev, "void", 0)
    if sale["voided"]:
        return 0                                    # a second void of the same sale does nothing
    cur.execute("UPDATE sales SET voided = true WHERE store_id = %s AND sale_id = %s",
                (ev["store_id"], ev["sale_id"]))
    return _contribute(cur, ev["store_id"], sale["business_date"], "void", sale["amount"],
                       ev["event_id"], ev["booked_date"])


def _giftcard_issue(cur, ev):
    limit = int(ev.get("overspend_limit", config.GIFTCARD_MAX_OVERSPEND))
    cur.execute("""INSERT INTO giftcards (card_id, issued, balance, overspend_limit) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (card_id) DO UPDATE SET issued = giftcards.issued + EXCLUDED.issued,
                                                       balance = giftcards.balance + EXCLUDED.balance""",
                (ev["card_id"], int(ev["amount"]), int(ev["amount"]), limit))
    return 0


def _giftcard_redeem(cur, ev):
    card, amount, store = ev["card_id"], int(ev["amount"]), ev.get("store_id")
    offline = ev.get("mode", "offline") == "offline"
    cur.execute("UPDATE giftcards SET balance = balance - %s WHERE card_id = %s RETURNING balance",
                (amount, card))
    row = cur.fetchone()
    if row is None:                                   # redeemed offline before we heard of the card
        cur.execute("""INSERT INTO giftcards (card_id, balance, overspend_limit) VALUES (%s, %s, %s)
                       RETURNING balance""", (card, -amount, config.GIFTCARD_MAX_OVERSPEND))
        row = cur.fetchone()
    if offline and store:
        cur.execute("""UPDATE giftcard_leases SET used = used + %s WHERE card_id = %s AND store_id = %s
                       RETURNING granted, used""", (amount, card, store))
        lease = cur.fetchone()
        if lease is None:
            _flag_card(cur, ev, row["balance"], "offline_redeem_without_lease")
        elif lease["used"] > lease["granted"]:
            _flag_card(cur, ev, row["balance"], "offline_redeem_beyond_lease")
    if row["balance"] < 0:
        cur.execute("UPDATE giftcards SET flagged = true, overspend = -balance WHERE card_id = %s", (card,))
        _flag_card(cur, ev, row["balance"], "overspend")
    return 0


def _flag_card(cur, ev, balance, reason):
    cur.execute("""INSERT INTO giftcard_flags (event_id, card_id, store_id, balance_after, reason)
                   VALUES (%s, %s, %s, %s, %s) ON CONFLICT (event_id) DO UPDATE SET reason =
                   giftcard_flags.reason || ',' || EXCLUDED.reason, balance_after = EXCLUDED.balance_after""",
                (ev["event_id"], ev["card_id"], ev.get("store_id"), balance, reason))


def _loyalty(cur, ev):
    points = int(ev["points"])
    burn = ev["type"] == "loyalty_burn"
    col = "burned" if burn else "earned"
    cur.execute(f"""INSERT INTO loyalty_counters (account_id, store_id, {col}) VALUES (%s, %s, %s)
                    ON CONFLICT (account_id, store_id)
                    DO UPDATE SET {col} = loyalty_counters.{col} + EXCLUDED.{col}""",
                (ev["account_id"], ev.get("store_id") or "online", points))
    delta = -points if burn else points
    cur.execute("""INSERT INTO loyalty_accounts (account_id, balance) VALUES (%s, %s)
                   ON CONFLICT (account_id) DO UPDATE SET balance = loyalty_accounts.balance + EXCLUDED.balance
                   RETURNING balance""", (ev["account_id"], delta))
    balance = cur.fetchone()["balance"]
    if burn and balance < 0:
        # Policy: accept the offline burn (points were already given), flag the account,
        # block online burns until earns bring it back to >= 0.
        cur.execute("""INSERT INTO loyalty_flags (event_id, account_id, balance_after, action)
                       VALUES (%s, %s, %s, 'negative_balance:burns_blocked_until_repaid')""",
                    (ev["event_id"], ev["account_id"], balance))
    return 0


HANDLERS = {
    "sale": _sale,
    "return": _return,
    "void": _void,
    "giftcard_issue": _giftcard_issue,
    "giftcard_redeem": _giftcard_redeem,
    "loyalty_earn": _loyalty,
    "loyalty_burn": _loyalty,
}
STORE_EVENTS = {"sale", "return", "void"}


def apply(cur, ev: dict) -> int:
    """Apply one new event. Returns its effect on store net totals (minor units)."""
    if ev["type"] in STORE_EVENTS:
        # Register the store at its first event, on BOTH the live and the replay path, so a
        # new store inherits the same close watermark in both (found by the property test).
        last_closed(cur, ev["store_id"])
    return HANDLERS[ev["type"]](cur, ev)


def close_store_through(cur, store_id: str, through: date) -> bool:
    """Freeze every day <= through for one store. Caller holds the close lock."""
    last = last_closed(cur, store_id)
    if last is not None and last >= through:
        return False
    cur.execute("""INSERT INTO store_days (store_id, business_date) VALUES (%s, %s)
                   ON CONFLICT DO NOTHING""", (store_id, through))
    cur.execute("""UPDATE store_days SET closed = true
                   WHERE store_id = %s AND business_date <= %s AND NOT closed""", (store_id, through))
    cur.execute("UPDATE stores SET last_closed = %s WHERE store_id = %s", (through, store_id))
    return True


def close_chain_through(cur, through: date) -> int:
    """Close every known store through `through` and advance the chain watermark."""
    cur.execute("SELECT store_id FROM stores WHERE last_closed IS NULL OR last_closed < %s ORDER BY store_id",
                (through,))
    stores = [r["store_id"] for r in cur.fetchall()]
    for s in stores:
        close_store_through(cur, s, through)
    cur.execute("""UPDATE close_state SET closed_through = %s
                   WHERE id = 1 AND (closed_through IS NULL OR closed_through < %s)""", (through, through))
    return len(stores)
