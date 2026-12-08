"""Invariant checker: runs the P2 Definition of Done against a live deployment and prints PASS/FAIL.

    python -m harness.check            # full run: 100k events, 300 stores
    python -m harness.check --quick    # 10k events, 30 stores (about a minute)

LEDGER_URL may list several base URLs (comma separated); requests are spread round-robin.
Every request is retried on connection errors / 5xx, which is safe because every write is
idempotent - this is what lets the run survive a replica being killed (see harness/chaos.sh).
"""
import argparse
import itertools
import os
import random
import statistics
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import httpx

from harness import reference
from harness.generate import START, generate


class Ledger:
    def __init__(self, urls: list[str]):
        self.clients = [httpx.Client(base_url=u, timeout=900) for u in urls]
        self._rr = itertools.cycle(range(len(self.clients)))
        self._lock = threading.Lock()
        self.retries = 0

    def _client(self):
        with self._lock:
            return self.clients[next(self._rr)]

    def call(self, method, path, ok=(200, 201), **kw):
        for attempt in range(60):
            try:
                r = self._client().request(method, path, **kw)
                if r.status_code in ok or r.status_code in (403, 404, 409, 422):
                    return r
            except httpx.HTTPError:
                pass
            with self._lock:
                self.retries += 1
            time.sleep(min(2.0, 0.05 * (attempt + 1)))
        raise RuntimeError(f"{method} {path} kept failing")

    def get(self, path, **kw):
        return self.call("GET", path, **kw).json()

    def post(self, path, json=None, **kw):
        return self.call("POST", path, json=json, **kw)


RESULTS: list[tuple[str, bool, str]] = []


def record(name, ok, detail=""):
    RESULTS.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {detail}", flush=True)


def effective(led) -> dict:
    return {(r["store_id"], r["business_date"]): r["effective_total"]
            for r in led.get("/totals/days") if r["effective_total"] != 0}


def closed_snapshot(led) -> dict:
    return {(r["store_id"], r["business_date"]): r["reported_total"]
            for r in led.get("/totals/days") if r["closed"]}


def next_close(ts: datetime) -> datetime:
    """The first 02:00 local strictly after ts."""
    c = ts.replace(hour=2, minute=0, second=0, microsecond=0)
    return c if c > ts else c + timedelta(days=1)


# ------------------------------------------------------------------ main ledger run
def run_ledger(led, events, batches, workers):
    print(f"\n== Ingest {sum(len(b['events']) for b in batches)} deliveries in {len(batches)} batches "
          f"({len(events)} unique) while querying /totals at 50 req/s")
    led.post("/admin/clock", {"fixed_now": START.isoformat()})
    stop = threading.Event()
    reads = {"n": 0, "bad": 0, "lat": []}

    def reader():
        while not stop.is_set():
            t0 = time.perf_counter()
            s = led.get("/totals")
            reads["lat"].append(time.perf_counter() - t0)
            reads["n"] += 1
            if not s["consistent"]:
                reads["bad"] += 1
            time.sleep(max(0.0, 0.1 - (time.perf_counter() - t0)))    # 10 req/s per reader

    readers = [threading.Thread(target=reader, daemon=True) for _ in range(5)]   # 5 x 10 = 50 req/s
    for rt in readers:
        rt.start()

    snapshots = {}
    clock = START
    groups = defaultdict(list)
    for b in batches:                       # one group per arrival hour
        groups[datetime.fromisoformat(b["arrive"]).replace(minute=0, second=0)].append(b)
    t0 = time.perf_counter()
    done = 0
    with ThreadPoolExecutor(workers) as pool:
        for hour in sorted(groups):
            while next_close(clock) <= hour:           # crossing 02:00: close the day first
                clock = next_close(clock) + timedelta(minutes=1)
                led.post("/admin/clock", {"fixed_now": clock.isoformat()})
                led.post("/admin/close-day", {})
                for k, v in closed_snapshot(led).items():
                    snapshots.setdefault(k, v)
            clock = max(clock, hour)
            led.post("/admin/clock", {"fixed_now": clock.isoformat()})
            list(pool.map(lambda b: led.post("/events/batch", {"batch_id": b["batch_id"],
                                                               "terminal_id": b["terminal_id"],
                                                               "events": b["events"]}), groups[hour]))
            done += len(groups[hour])
            if done % 500 < len(groups[hour]):
                print(f"   {done}/{len(batches)} batches, {time.perf_counter() - t0:.0f}s", flush=True)
    stop.set()
    for rt in readers:
        rt.join()
    elapsed = time.perf_counter() - t0
    p95 = statistics.quantiles(reads["lat"], n=20)[18] * 1000 if len(reads["lat"]) > 20 else 0
    print(f"   ingest took {elapsed:.0f}s; {reads['n']} reads ({reads['n'] / elapsed:.0f}/s), "
          f"p95 {p95:.0f} ms; client retries {led.retries}")

    exp = reference.store_day_totals(events)
    got = effective(led)
    diff = [k for k in set(exp) | set(got) if exp.get(k) != got.get(k)]
    record("DoD1 every store-day total matches reference checksum", not diff,
           f"{len(exp)} store-days, ref={reference.checksum(exp)[:12]} app={reference.checksum(got)[:12]}"
           + (f", {len(diff)} mismatches e.g. {diff[:3]}" if diff else ""))
    record("DoD2 no query saw a partly applied batch", reads["bad"] == 0 and reads["n"] > 0,
           f"{reads['n']} queries during ingest, {reads['bad']} inconsistent")

    final = closed_snapshot(led)
    changed = [k for k, v in snapshots.items() if final.get(k) != v]
    days = led.get("/totals/days")
    adj = sum(1 for r in days if r["late_adjustments_for_this_day"] != 0)
    record("DoD3 closed days unchanged; late events only as adjustments", not changed and adj > 0,
           f"{len(snapshots)} closed store-days checked, {adj} have linked adjustments"
           + (f", CHANGED: {changed[:3]}" if changed else ""))

    parked = len(led.get("/parked"))
    record("Orphan returns resolved (only never-arriving sales stay parked)",
           parked == reference.orphan_returns(events), f"parked={parked}")

    exp_l = reference.loyalty_balances(events)
    got_l = {r["account_id"]: r for r in led.get("/loyalty")}
    l_ok = all(got_l[a]["balance"] == v for a, v in exp_l.items()) and len(got_l) == len(exp_l)
    neg_ok = all(r["flagged"] for r in got_l.values() if r["balance"] < 0)
    record("L3 loyalty balances converge; every negative balance flagged", l_ok and neg_ok,
           f"{len(exp_l)} accounts, {sum(1 for r in got_l.values() if r['balance'] < 0)} negative")


# ------------------------------------------------------------------ gift cards
def run_giftcards(led, seed):
    print("\n== Gift cards: 40 cards redeemed at once at 2-5 offline stores")
    rng = random.Random(seed)
    batches, issued = [], {}
    for c in range(40):
        card = f"GC{c:02d}"
        issued[card] = rng.randint(500, 6000)
        led.post("/giftcards", {"card_id": card, "amount": issued[card]})
        for s in rng.sample(range(300), rng.randint(2, 5)):
            store = f"S{s:03d}"
            r = led.post(f"/giftcards/{card}/lease", {"store_id": store, "amount": 2500})
            if r.status_code != 200:
                continue                                   # lease refused: that store declines offline
            avail = r.json()["available_offline"]
            spend = avail if rng.random() < 0.7 else rng.randint(1, avail)   # terminals obey the lease
            batches.append({"batch_id": f"gc-{card}-{store}", "terminal_id": f"{store}-T0", "events": [
                {"event_id": f"gc-{card}-{store}", "type": "giftcard_redeem", "store_id": store,
                 "card_id": card, "amount": spend, "occurred_at": (START + timedelta(hours=30)).isoformat()}]})
    rng.shuffle(batches)
    with ThreadPoolExecutor(16) as pool:                  # all stores reconnect at once
        list(pool.map(lambda b: led.post("/events/batch", b), batches))
    cards = {c["card_id"]: c for c in led.get("/giftcards") if c["card_id"].startswith("GC")}
    over = [c for c in cards.values() if c["overspend"] > c["overspend_limit"]]
    unflagged = [c for c in cards.values() if c["balance"] < 0 and not c["flagged"]]
    worst = max(c["overspend"] for c in cards.values())
    record("DoD4 offline overspend per card <= limit, every overspend flagged", not over and not unflagged,
           f"{sum(1 for c in cards.values() if c['flagged'])} cards overspent, worst {worst} "
           f"(limit {next(iter(cards.values()))['overspend_limit']})")

    led.post("/giftcards", {"card_id": "ONLINE-1", "amount": 3000})
    with ThreadPoolExecutor(2) as pool:
        codes = list(pool.map(lambda i: led.post("/giftcards/ONLINE-1/redeem", {"amount": 2000},
                                                 headers={"Idempotency-Key": f"race-{i}"}).status_code, range(2)))
    bal = led.get("/giftcards/ONLINE-1")["balance"]
    record("Online redemption exact (2 x 2000 on 3000)", sorted(codes) == [200, 409] and bal == 1000,
           f"codes={codes} balance={bal}")


# ------------------------------------------------------------------ rebuild
def run_rebuild(led):
    print("\n== Drop and rebuild read models from the log")
    before = led.get("/admin/hash")["sha256"]
    t0 = time.perf_counter()
    full = led.post("/admin/rebuild?mode=full").json()
    t_full = time.perf_counter() - t0
    full2 = led.post("/admin/rebuild?mode=full").json()
    record("DoD5 drop + full rebuild gives identical SHA-256 (twice)",
           before == full["sha256"] == full2["sha256"],
           f"{before[:16]}... replayed {full['replayed']} log rows in {t_full:.1f}s")
    led.post("/admin/snapshot")
    tail = [{"event_id": f"tail-{i}", "type": "sale", "store_id": f"S{i % 30:03d}", "amount": 100 + i,
             "occurred_at": (START + timedelta(hours=20)).isoformat()} for i in range(1000)]
    for k in range(0, len(tail), 100):                   # new events after the snapshot
        led.post("/events/batch", {"batch_id": f"tail-{k}", "events": tail[k:k + 100]})
    live = led.get("/admin/hash")["sha256"]
    t0 = time.perf_counter()
    fast = led.post("/admin/rebuild?mode=snapshot").json()
    t_snap = time.perf_counter() - t0
    record("L3 snapshot rebuild = live SHA-256, replaying only events after the snapshot",
           fast["sha256"] == live and fast["mode"] == "snapshot" and fast["replayed"] == len(tail),
           f"replayed {fast['replayed']} rows in {t_snap:.2f}s vs full {t_full:.1f}s for {full['replayed']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--events", type=int)
    ap.add_argument("--stores", type=int)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--skip-rebuild", action="store_true")
    a = ap.parse_args()
    n_events = a.events or (10_000 if a.quick else 100_000)
    n_stores = a.stores or (30 if a.quick else 300)
    urls = os.getenv("LEDGER_URL", "http://localhost:8080").split(",")
    led = Ledger(urls)

    print(f"Generating {n_events} events for {n_stores} stores (seed {a.seed})...")
    events, batches = generate(a.seed, n_events, n_stores)
    led.post("/admin/reset")
    run_ledger(led, events, batches, a.workers)
    run_giftcards(led, a.seed)
    if not a.skip_rebuild:
        run_rebuild(led)

    print("\n== Summary")
    for name, ok, _ in RESULTS:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    failed = [r for r in RESULTS if not r[1]]
    print("\nALL PASS" if not failed else f"\n{len(failed)} FAILED")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
