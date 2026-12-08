"""The eight worked examples from the P2 problem statement, one test each."""
import threading
from datetime import datetime

from app import dayclose, db, giftcards, queries, rebuild
from tests.helpers import IST, MON, day, loyalty, redeem, sale, send, set_clock, ret, void


def test_duplicate_event_counted_once():
    for _ in range(3):
        send(sale("e-101", 1250))
    assert day("S12", "2026-12-07")["net"] == 1250


def test_void_before_sale_gives_in_order_result():
    send(void("v-7", "s-40"))
    send(sale("s-40", 999))
    d = day("S12", "2026-12-07")
    assert d["net"] == 0 and d["sales"] == 999 and d["voids"] == 999


def test_orphan_return_parked_then_resolved():
    send(sale("s-1", 5000))
    send(ret("r-9", "s-55", 700, at=MON.replace(hour=10)))
    assert len(queries.parked()) == 1
    assert day("S12", "2026-12-07")["net"] == 5000
    send(sale("s-55", 2000, at=MON.replace(hour=11, minute=30)))
    assert queries.parked() == []
    assert day("S12", "2026-12-07")["net"] == 5000 + 2000 - 700


def test_day_close_late_event_becomes_linked_adjustment():
    send(sale("s-a", 10000))                                     # Monday
    set_clock(datetime(2026, 12, 8, 2, 0, tzinfo=IST))           # Tuesday 02:00
    dayclose.close_due()
    monday_before = day("S12", "2026-12-07")
    assert monday_before["closed"] and monday_before["reported_total"] == 10000

    set_clock(datetime(2026, 12, 8, 9, 0, tzinfo=IST))           # Tuesday 09:00
    send(sale("s-late", 450, at=datetime(2026, 12, 7, 21, 0, tzinfo=IST)))

    monday = day("S12", "2026-12-07")
    tuesday = day("S12", "2026-12-08")
    assert monday["reported_total"] == 10000                     # closed day unchanged
    assert monday["net"] == monday_before["net"]
    assert monday["effective_total"] == 10450                    # linked adjustment visible
    assert tuesday["adjustments_booked_here"] == 450
    adj = queries.adjustments_for("S12", "2026-12-08")
    assert adj == [{"source_event_id": "s-late", "kind": "sale", "booked_date": "2026-12-08",
                    "original_date": "2026-12-07", "amount": 450}]


def test_giftcard_offline_overspend_bounded_and_flagged():
    giftcards.issue("G1", 3000, overspend_limit=2000)
    giftcards.grant_lease("G1", "X", 2500, max_per_store=2500)
    giftcards.grant_lease("G1", "Y", 2500, max_per_store=2500)
    send(redeem("gx", "G1", 2500, "X"))
    send(redeem("gy", "G1", 2500, "Y"))
    card = db.run_tx(lambda cur: giftcards.get(cur, "G1"))
    assert card["balance"] == -2000
    assert card["flagged"] and card["overspend"] == 2000
    assert card["overspend"] <= card["overspend_limit"]


def test_giftcard_online_concurrent_redeems_exactly_one_wins():
    giftcards.issue("G2", 3000)
    results = []

    def go(i):
        try:
            results.append(giftcards.redeem_online("G2", 2000, key=f"k{i}"))
        except giftcards.Declined as e:
            results.append(e.reason)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(1 for r in results if isinstance(r, dict)) == 1
    assert "insufficient_balance" in results
    card = db.run_tx(lambda cur: giftcards.get(cur, "G2"))
    assert card["balance"] == 1000 and not card["flagged"]


def _loyalty_merge(order):
    send(loyalty("earn", "L1", 500, "HQ"))
    burns = {"x": loyalty("bx", "L1", 300, "X", burn=True), "y": loyalty("by", "L1", 300, "Y", burn=True)}
    for k in order:
        send(burns[k])
    from app import loyalty as lmod
    return db.run_tx(lambda cur: lmod.get(cur, "L1"))


def test_loyalty_merge_converges_any_order():
    from tests.conftest import reset
    a = _loyalty_merge("xy")
    reset()
    b = _loyalty_merge("yx")
    assert a["balance"] == b["balance"] == -100
    assert a["burns_blocked"] and len(a["flags"]) == 1 and len(b["flags"]) == 1


def test_rebuild_gives_identical_hash():
    send(sale("s1", 100), sale("s2", 200, store="S1"))
    send(ret("r1", "s9", 50))                                   # parked forever
    send(void("v1", "s2", store="S1"))
    set_clock(datetime(2026, 12, 8, 3, 0, tzinfo=IST))
    dayclose.close_due()
    send(sale("s3", 300, at=MON))                               # late -> adjustment
    before = rebuild.current_hash()
    assert rebuild.rebuild()["sha256"] == before
    assert rebuild.rebuild()["sha256"] == before
