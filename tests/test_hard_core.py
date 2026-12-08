"""Tests that try to break the design: shuffles, duplicates, closes mid-stream, races, crashes."""
import random
import threading
from datetime import date, datetime, timedelta

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app import dayclose, db, giftcards, ingest, loyalty, projector, queries, rebuild
from harness import reference
from tests.conftest import reset
from tests.helpers import IST, as_reference_events, effective_map, loyalty as loy, redeem, ret, sale, send, \
    set_clock, void

BASE = datetime(2026, 12, 6, 10, 0, tzinfo=IST)


# ------------------------------------------------------------------ event universe
@st.composite
def scenarios(draw):
    """A random little world: sales, returns, voids (some orphaned) across 3 stores and 3 days,
    then a random arrival order with duplicates, random batching and random day closes."""
    n_sales = draw(st.integers(1, 12))
    events = []
    for i in range(n_sales):
        events.append(sale(f"s{i}", draw(st.integers(1, 9999)), store=f"S{draw(st.integers(0, 2))}",
                           at=BASE + timedelta(hours=draw(st.integers(0, 60)))))
    stores_of = {e["event_id"]: e["store_id"] for e in events}
    for j in range(draw(st.integers(0, 8))):
        ref = draw(st.sampled_from(list(stores_of) + ["ghost1", "ghost2"]))   # ghosts never arrive
        store = stores_of.get(ref, "S0")
        at = BASE + timedelta(hours=draw(st.integers(0, 70)))
        if draw(st.booleans()):
            events.append(ret(f"r{j}", ref, draw(st.integers(1, 500)), store=store, at=at))
        else:
            events.append(void(f"v{j}", ref, store=store, at=at))
    arrivals = events + draw(st.lists(st.sampled_from(events), max_size=8))    # duplicates
    arrivals = draw(st.permutations(arrivals))
    cuts = sorted(set(draw(st.lists(st.integers(1, max(1, len(arrivals) - 1)), max_size=5))))
    closes = draw(st.lists(st.integers(0, len(arrivals)), max_size=3))
    return events, arrivals, cuts, sorted(closes)


def _run(arrivals, cuts, closes):
    """Deliver batches; at chosen points advance the clock a day and run a chain close.
    Returns {closed (store, day): reported_total at the moment it closed}."""
    snapshots = {}
    bounds = [0] + cuts + [len(arrivals)]
    close_day = date(2026, 12, 5)
    ci = 0
    for b, (lo, hi) in enumerate(zip(bounds, bounds[1:])):
        while ci < len(closes) and closes[ci] <= lo:
            close_day += timedelta(days=1)
            set_clock(datetime.combine(close_day + timedelta(days=1), datetime.min.time(), IST)
                      + timedelta(hours=3))
            dayclose.close_due()
            for r in queries.days():
                if r["closed"]:
                    snapshots.setdefault((r["store_id"], r["business_date"]), r["reported_total"])
            ci += 1
        if hi > lo:
            send(*arrivals[lo:hi], batch_id=f"hb{b}")
    return snapshots


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(scenarios())
def test_any_order_duplicates_and_closes_give_reference_totals(scn):
    events, arrivals, cuts, closes = scn
    reset()
    snapshots = _run(arrivals, cuts, closes)

    # 1. effective totals match the independent reference exactly
    assert effective_map() == reference.store_day_totals(as_reference_events(events))
    # 2. closed days never changed after they closed
    now = {(r["store_id"], r["business_date"]): r for r in queries.days()}
    for key, total in snapshots.items():
        assert now[key]["reported_total"] == total, f"closed day {key} changed"
    # 3. read side is internally consistent (no partial batch)
    assert queries.summary()["consistent"]
    # 4. orphans still parked = reference orphans
    assert len(queries.parked()) == reference.orphan_returns(as_reference_events(events))
    # 5. rebuild reproduces the live read models byte for byte, from scratch and from a snapshot
    live = rebuild.current_hash()
    assert rebuild.rebuild("full")["sha256"] == live
    assert rebuild.rebuild("snapshot")["sha256"] == live


# ------------------------------------------------------------------ concurrency
def _threads(fn, n):
    errors = []

    def wrap(i):
        try:
            fn(i)
        except Exception as e:  # surface failures from worker threads
            errors.append(e)
    ts = [threading.Thread(target=wrap, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors, errors


def test_same_batch_from_many_replicas_at_once_counts_once():
    batch = [sale(f"c{i}", 100 + i, store=f"S{i % 4}") for i in range(40)]
    results = []
    _threads(lambda i: results.append(ingest.ingest_batch("same", batch)), 8)
    assert sum(r["accepted"] for r in results) == 40
    assert queries.summary()["reported_total"] == sum(100 + i for i in range(40))
    assert queries.summary()["consistent"]


def test_concurrent_ingest_and_closes_with_live_reader():
    rng = random.Random(7)
    events = []
    for i in range(400):
        events.append(sale(f"x{i}", rng.randint(1, 5000), store=f"S{rng.randint(0, 9)}",
                           at=BASE + timedelta(hours=rng.randint(0, 72))))
    for j in range(80):
        s = rng.choice(events[:400])
        events.append(ret(f"xr{j}", s["event_id"], 1, store=s["store_id"],
                          at=s["occurred_at"] + timedelta(hours=1)))
    arrivals = events + rng.sample(events, 60)
    rng.shuffle(arrivals)
    chunks = [arrivals[i:i + 20] for i in range(0, len(arrivals), 20)]
    stop = threading.Event()
    bad = []

    def reader():
        while not stop.is_set():
            s = queries.summary()
            if not s["consistent"]:
                bad.append(s)

    def closer():
        for k in range(3):
            d = date(2026, 12, 6) + timedelta(days=k)
            set_clock(datetime.combine(d + timedelta(days=1), datetime.min.time(), IST) + timedelta(hours=3))
            dayclose.close_due()

    r = threading.Thread(target=reader)
    r.start()
    c = threading.Thread(target=closer)
    c.start()
    _threads(lambda i: [send(*chunk, batch_id=f"cc{i}-{k}") for k, chunk in enumerate(chunks[i::6])], 6)
    c.join()
    stop.set()
    r.join()
    assert not bad, bad[:3]
    assert effective_map() == reference.store_day_totals(as_reference_events(events))
    assert rebuild.rebuild()["sha256"] == rebuild.current_hash()


def test_crash_mid_batch_leaves_nothing_and_retry_succeeds(monkeypatch):
    real = projector.apply
    calls = {"n": 0}

    def boom(cur, ev):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("process killed")       # stands in for kill -9 mid-transaction
        return real(cur, ev)

    batch = [sale(f"k{i}", 100) for i in range(5)]
    monkeypatch.setattr(projector, "apply", boom)
    with pytest.raises(RuntimeError):
        ingest.ingest_batch("crash", batch)
    s = queries.summary()
    assert s["events_in_log"] == 0 and s["reported_total"] == 0
    monkeypatch.setattr(projector, "apply", real)
    assert ingest.ingest_batch("crash", batch)["accepted"] == 5
    assert queries.summary()["reported_total"] == 500


def test_closed_day_row_is_immutable_in_the_database():
    send(sale("z1", 100, at=BASE))
    dayclose.close_chain_through(date(2026, 12, 6))
    with pytest.raises(psycopg.errors.RaiseException):
        db.run_tx(lambda cur: cur.execute("UPDATE store_days SET sales = 0 WHERE store_id = 'S12'"))


def test_late_event_racing_with_close_lands_in_exactly_one_place():
    for trial in range(15):
        reset()
        send(sale(f"base{trial}", 1000, at=BASE))
        set_clock(datetime(2026, 12, 7, 3, 0, tzinfo=IST))
        t1 = threading.Thread(target=dayclose.close_due)
        t2 = threading.Thread(target=lambda: send(sale(f"race{trial}", 77, at=BASE)))
        t1.start(); t2.start(); t1.join(); t2.join()
        d = queries.days("S12", "2026-12-06")[0]
        assert d["effective_total"] == 1077
        assert d["reported_total"] in (1000, 1077)            # either before close, or adjustment
        assert (d["reported_total"] == 1077) == (d["late_adjustments_for_this_day"] == 0)


# ------------------------------------------------------------------ gift cards
@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.integers(0, 10000), st.integers(0, 3000), st.lists(st.integers(1, 3000), min_size=2, max_size=5),
       st.lists(st.integers(1, 4000), max_size=4))
def test_offline_overspend_never_exceeds_limit(balance, limit, lease_asks, online_asks):
    reset()
    giftcards.issue("GP", balance, overspend_limit=limit)
    stores = [f"T{i}" for i in range(len(lease_asks))]
    granted = {}
    for s, amt in zip(stores, lease_asks):
        try:
            granted[s] = giftcards.grant_lease("GP", s, amt, max_per_store=2500)["available_offline"]
        except giftcards.Declined:
            pass
    for k, amt in enumerate(online_asks):                    # online use while stores are offline
        try:
            giftcards.redeem_online("GP", amt, key=f"o{k}")
        except giftcards.Declined:
            pass
    for s, amt in granted.items():                           # every offline store spends its full lease
        send(redeem(f"gp-{s}", "GP", amt, s))
    card = db.run_tx(lambda cur: giftcards.get(cur, "GP"))
    assert card["balance"] >= -limit
    assert card["flagged"] == (card["balance"] < 0)
    assert card["overspend"] == max(0, -card["balance"])


def test_forty_cards_at_two_to_five_offline_stores():
    rng = random.Random(40)
    events = []
    for c in range(40):
        card = f"C{c}"
        giftcards.issue(card, rng.randint(1000, 6000), overspend_limit=1500)
        for s in rng.sample(range(10), rng.randint(2, 5)):
            try:
                lease = giftcards.grant_lease(card, f"O{s}", 2500, max_per_store=2500)
            except giftcards.Declined:
                continue
            events.append(redeem(f"{card}-O{s}", card, lease["available_offline"], f"O{s}"))
    rng.shuffle(events)
    _threads(lambda i: send(*events[i::4], batch_id=f"gc{i}"), 4)
    for card in queries.giftcard_report():
        assert card["balance"] >= -card["overspend_limit"]
        assert card["flagged"] == (card["balance"] < 0)


def test_online_redeem_is_idempotent():
    giftcards.issue("GI", 5000)
    a = giftcards.redeem_online("GI", 1000, key="same")
    b = giftcards.redeem_online("GI", 1000, key="same")
    assert a["balance"] == b["balance"] == 4000 and b["replay"]


# ------------------------------------------------------------------ loyalty
def test_loyalty_online_burn_blocked_while_negative_and_earns_repay():
    send(loy("e1", "A", 500, "HQ"))
    send(loy("b1", "A", 300, "X", burn=True), loy("b2", "A", 300, "Y", burn=True))
    with pytest.raises(giftcards.Declined) as e:
        loyalty.burn_online("A", 1, key="k1")
    assert e.value.reason == "burns_blocked_negative_balance"
    send(loy("e2", "A", 150, "HQ"))
    assert loyalty.burn_online("A", 50, key="k2")["balance"] == 0


def test_loyalty_converges_under_random_orders():
    rng = random.Random(3)
    evs = [loy(f"l{i}", f"A{i % 5}", rng.randint(1, 300), f"S{i % 7}", burn=rng.random() < 0.4)
           for i in range(200)]
    expected = reference.loyalty_balances(evs)
    for trial in range(3):
        reset()
        arr = evs + rng.sample(evs, 30)
        rng.shuffle(arr)
        _threads(lambda i: send(*arr[i::5], batch_id=f"ly{trial}-{i}"), 5)
        got = {r["account_id"]: r["balance"] for r in queries.loyalty_report()}
        assert got == expected


# ------------------------------------------------------------------ snapshots (Level 3)
def test_snapshot_rebuild_replays_only_the_tail_and_matches_full_rebuild():
    rng = random.Random(11)
    first = [sale(f"p{i}", rng.randint(1, 900), store=f"S{i % 5}", at=BASE) for i in range(200)]
    send(*first)
    snap = rebuild.take_snapshot()
    set_clock(datetime(2026, 12, 7, 3, 0, tzinfo=IST))
    dayclose.close_due()                                         # closes and re-snapshots
    tail = [sale(f"q{i}", 10, store="S1", at=BASE) for i in range(30)]          # late -> adjustments
    tail += [ret(f"qr{i}", f"p{i}", 1, store=f"S{i % 5}", at=BASE + timedelta(days=1)) for i in range(10)]
    send(*tail)
    live = rebuild.current_hash()
    fast = rebuild.rebuild("snapshot")
    assert fast["mode"] == "snapshot" and fast["snapshot_seq"] > snap["snapshot_seq"]
    assert fast["replayed"] == len(tail)                         # only events after the snapshot
    assert fast["sha256"] == live == rebuild.rebuild("full")["sha256"]
