"""Seeded data generator that mimics the panel's harness.

Produces unique events plus a delivery plan (batches with an arrival time):
  * ~12% of events re-sent as duplicates in a later batch (terminal retries)
  * ~3% of events are returns that ARRIVE BEFORE their sale (orphans, must be parked)
  * a few returns/voids whose sale never arrives (stay parked)
  * 20 store outages of up to 6 h: events buffered and uploaded when the outage ends
  * ~5% of events delayed up to 48 h (many land after their day closed -> adjustments)
  * loyalty earn/burn across stores (some accounts go negative)
All money is integer minor units. Times are fixed (not wall clock) so runs are reproducible.
"""
import argparse
import json
import random
from collections import defaultdict
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
START = datetime(2026, 12, 1, 6, 0, tzinfo=IST)
DAYS = 3


def generate(seed: int = 42, n_events: int = 100_000, n_stores: int = 300, terminals_per_store: int = 8):
    rng = random.Random(seed)
    stores = [f"S{i:03d}" for i in range(n_stores)]
    n_unique = int(n_events / 1.12)
    span = timedelta(days=DAYS) - timedelta(hours=4)

    events = []           # unique events, each with "_arrive" (datetime) and "_terminal"
    sales = []

    def add(ev, terminal, arrive):
        ev["_terminal"], ev["_arrive"] = terminal, arrive
        events.append(ev)
        return ev

    def when():
        return START + timedelta(seconds=rng.uniform(0, span.total_seconds()))

    def delay(at):
        return at + timedelta(seconds=rng.uniform(5, 300))

    i = 0
    while len(events) < n_unique:
        i += 1
        store = rng.choice(stores)
        term = f"{store}-T{rng.randrange(terminals_per_store)}"
        at = when()
        r = rng.random()
        if r < 0.80 or not sales:
            ev = add({"event_id": f"sale-{i}", "type": "sale", "store_id": store, "terminal_id": term,
                      "occurred_at": at, "amount": rng.randint(100, 50_000)}, term, delay(at))
            sales.append(ev)
        elif r < 0.86:                                   # normal return (sale already happened)
            s = rng.choice(sales)
            rat = s["occurred_at"] + timedelta(minutes=rng.randint(10, 600))
            add({"event_id": f"ret-{i}", "type": "return", "store_id": s["store_id"], "terminal_id": s["_terminal"],
                 "sale_id": s["event_id"], "occurred_at": rat, "amount": rng.randint(1, s["amount"])},
                s["_terminal"], max(delay(rat), s["_arrive"] + timedelta(seconds=1)))
        elif r < 0.89:                                   # ORPHAN: return arrives before its sale
            s = rng.choice(sales)
            rat = s["occurred_at"] + timedelta(minutes=rng.randint(1, 120))
            ret_arrive = delay(rat)
            s["_arrive"] = ret_arrive + timedelta(minutes=rng.randint(30, 300))   # sale's terminal uploads later
            add({"event_id": f"orph-{i}", "type": "return", "store_id": s["store_id"], "terminal_id": f"{s['store_id']}-T9",
                 "sale_id": s["event_id"], "occurred_at": rat, "amount": rng.randint(1, s["amount"])},
                f"{s['store_id']}-T9", ret_arrive)
        elif r < 0.90:                                   # void (sometimes before the sale arrives)
            s = rng.choice(sales)
            vat = s["occurred_at"] + timedelta(seconds=rng.randint(5, 120))
            add({"event_id": f"void-{i}", "type": "void", "store_id": s["store_id"], "terminal_id": s["_terminal"],
                 "sale_id": s["event_id"], "occurred_at": vat}, s["_terminal"], delay(vat))
        elif r < 0.902:                                  # return for a sale that never arrives
            store_ = rng.choice(stores)
            add({"event_id": f"ghostret-{i}", "type": "return", "store_id": store_, "terminal_id": term,
                 "sale_id": f"never-{i}", "occurred_at": at, "amount": rng.randint(1, 5000)}, term, delay(at))
        else:                                            # loyalty
            burn = rng.random() < 0.35
            add({"event_id": f"loy-{i}", "type": "loyalty_burn" if burn else "loyalty_earn", "store_id": store,
                 "terminal_id": term, "account_id": f"A{rng.randrange(400)}", "points": rng.randint(10, 400),
                 "occurred_at": at}, term, delay(at))

    # 20 store outages of up to 6 h: everything inside is uploaded at the end of the outage
    outages = []
    for store in rng.sample(stores, min(20, len(stores))):
        o_start = when()
        o_end = o_start + timedelta(hours=rng.uniform(1, 6))
        outages.append((store, o_start, o_end))
    for ev in events:
        for store, o_start, o_end in outages:
            if ev["store_id"] == store and o_start <= ev["_arrive"] <= o_end:
                ev["_arrive"] = o_end + timedelta(seconds=rng.uniform(0, 60))

    # ~5% shuffled up to 48 h late
    for ev in rng.sample(events, int(0.05 * len(events))):
        ev["_arrive"] = ev["_arrive"] + timedelta(hours=rng.uniform(0, 48))

    # deliveries: (arrival, event). Duplicates are re-sent later by the same terminal.
    deliveries = [(ev["_arrive"], ev) for ev in events]
    for ev in rng.sample(events, n_events - len(events)):
        deliveries.append((ev["_arrive"] + timedelta(seconds=rng.uniform(1, 3600 * 6)), ev))

    # batch per terminal per 5-minute upload slot
    slots = defaultdict(list)
    for arrive, ev in deliveries:
        slot = int((arrive - START).total_seconds() // 300)
        slots[(slot, ev["_terminal"])].append(ev)
    batches = []
    for (slot, term), evs in sorted(slots.items()):
        rng.shuffle(evs)
        for k in range(0, len(evs), 200):
            batches.append({"batch_id": f"b-{slot}-{term}-{k}", "terminal_id": term,
                            "arrive": (START + timedelta(seconds=slot * 300 + 299)).isoformat(),
                            "events": [public(e) for e in evs[k:k + 200]]})
    batches.sort(key=lambda b: (b["arrive"], b["batch_id"]))
    return [public(e) for e in events], batches


def public(ev: dict) -> dict:
    out = {k: v for k, v in ev.items() if not k.startswith("_")}
    out["occurred_at"] = ev["occurred_at"].isoformat()
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--events", type=int, default=100_000)
    ap.add_argument("--stores", type=int, default=300)
    ap.add_argument("--out", default="harness/out/dataset.json")
    a = ap.parse_args()
    uniq, batches = generate(a.seed, a.events, a.stores)
    import os
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    with open(a.out, "w") as f:
        json.dump({"events": uniq, "batches": batches}, f)
    sent = sum(len(b["events"]) for b in batches)
    print(f"{len(uniq)} unique events, {sent} deliveries ({sent - len(uniq)} duplicates), {len(batches)} batches")
