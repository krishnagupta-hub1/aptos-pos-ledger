"""Read side. Every read runs in one REPEATABLE READ snapshot, so it can never see half a batch."""
from app import db

DAYS_SQL = """
SELECT COALESCE(d.store_id, a.store_id)           AS store_id,
       COALESCE(d.business_date, a.original_date)  AS business_date,
       COALESCE(d.sales, 0) AS sales, COALESCE(d.returns, 0) AS returns, COALESCE(d.voids, 0) AS voids,
       COALESCE(d.adj_in, 0) AS adj_in,
       COALESCE(a.adj_for, 0) AS adj_for,
       COALESCE(d.closed, true) AS closed
FROM store_days d
FULL OUTER JOIN (SELECT store_id, original_date, SUM(amount) AS adj_for
                 FROM adjustments GROUP BY store_id, original_date) a
  ON a.store_id = d.store_id AND a.original_date = d.business_date
{where}
ORDER BY 1, 2
"""


def _shape(r: dict) -> dict:
    own = r["sales"] - r["returns"] - r["voids"]
    return {
        "store_id": r["store_id"], "business_date": r["business_date"].isoformat(),
        "sales": r["sales"], "returns": r["returns"], "voids": r["voids"],
        "net": own,                              # the day's own events (frozen once closed)
        "adjustments_booked_here": r["adj_in"],  # late items from earlier closed days
        "reported_total": own + r["adj_in"],     # what finance saw / sees for this day
        "late_adjustments_for_this_day": r["adj_for"],
        "effective_total": own + r["adj_for"],   # true economic total of this business day
        "closed": r["closed"],
    }


def days(store_id: str | None = None, business_date: str | None = None) -> list[dict]:
    clauses, params = [], []
    if store_id:
        clauses.append("COALESCE(d.store_id, a.store_id) = %s")
        params.append(store_id)
    if business_date:
        clauses.append("COALESCE(d.business_date, a.original_date) = %s")
        params.append(business_date)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    def tx(cur):
        cur.execute(DAYS_SQL.format(where=where), params)
        return [_shape(r) for r in cur.fetchall()]
    return db.run_tx(tx, isolation="REPEATABLE READ", read_only=True)


def adjustments_for(store_id: str, business_date: str) -> list[dict]:
    def tx(cur):
        cur.execute("""SELECT source_event_id, kind, booked_date, original_date, amount FROM adjustments
                       WHERE store_id = %s AND (booked_date = %s OR original_date = %s)
                       ORDER BY source_event_id, kind""", (store_id, business_date, business_date))
        return [{**r, "booked_date": r["booked_date"].isoformat(),
                 "original_date": r["original_date"].isoformat()} for r in cur.fetchall()]
    return db.run_tx(tx, isolation="REPEATABLE READ", read_only=True)


def summary() -> dict:
    """Chain-wide totals plus batch bookkeeping, all from ONE snapshot.

    Invariants a reader can check on every response:
      reported_total == batches_net_delta   (money in read models == money of applied batches)
      events_in_log  == batches_new_events  (events visible == events of applied batches)
    A partly applied batch would break both.
    """
    def tx(cur):
        cur.execute("SELECT COALESCE(SUM(sales - returns - voids + adj_in), 0)::bigint AS t FROM store_days")
        total = cur.fetchone()["t"]
        cur.execute("""SELECT COUNT(*) AS n, COALESCE(SUM(new_events), 0)::bigint AS ev,
                              COALESCE(SUM(net_delta), 0)::bigint AS d FROM applied_batches""")
        b = cur.fetchone()
        cur.execute("SELECT COUNT(*) AS n FROM events")
        ev = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) AS n FROM parked")
        parked = cur.fetchone()["n"]
        return {"reported_total": total, "batches_applied": b["n"], "batches_new_events": b["ev"],
                "batches_net_delta": b["d"], "events_in_log": ev, "parked": parked,
                "consistent": total == b["d"] and ev == b["ev"]}
    return db.run_tx(tx, isolation="REPEATABLE READ", read_only=True)


def parked() -> list[dict]:
    def tx(cur):
        cur.execute("SELECT event_id, kind, store_id, sale_id, business_date, amount FROM parked ORDER BY event_id")
        return [{**r, "business_date": r["business_date"].isoformat()} for r in cur.fetchall()]
    return db.run_tx(tx, isolation="REPEATABLE READ", read_only=True)


def giftcard_report() -> list[dict]:
    def tx(cur):
        cur.execute("""SELECT card_id, issued, balance, overspend_limit, flagged, overspend FROM giftcards
                       ORDER BY card_id""")
        return cur.fetchall()
    return db.run_tx(tx, isolation="REPEATABLE READ", read_only=True)


def loyalty_report() -> list[dict]:
    def tx(cur):
        cur.execute("""SELECT c.account_id, SUM(c.earned - c.burned)::bigint AS balance,
                              EXISTS (SELECT 1 FROM loyalty_flags f WHERE f.account_id = c.account_id) AS flagged
                       FROM loyalty_counters c GROUP BY c.account_id ORDER BY c.account_id""")
        return cur.fetchall()
    return db.run_tx(tx, isolation="REPEATABLE READ", read_only=True)
