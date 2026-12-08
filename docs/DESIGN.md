# Design: Offline-first POS ledger with gift-card protection (P2)

Krishna Gupta · Python 3.12, FastAPI, PostgreSQL 16, nginx, Docker Compose

## 1. The hard core
I wrote these down before coding (first commit, `PLAN.md`):
1. **Exactly-once effects** on at-least-once delivery, across two replicas.
2. **Order independence:** a void or return can arrive before its sale.
3. **Closed days never change:** late events become adjustments linked to the original day.
4. **Bounded offline gift-card overspend,** with exact online redemption.
5. **Converging loyalty balances** and a negative-balance policy.
6. **Deterministic rebuild:** the same log always gives the same SHA-256.

## 2. Assumptions
- One timezone. Business day = local time − 2 h; the whole chain closes at 02:00.
- `event_id` is globally unique and reused on retry.
- A return or void refers to a sale at the same store (sale IDs are scoped per store).
- Gift-card and loyalty events are tenders/points, not revenue, so they don't change store totals.
- All money is integer minor units (`BIGINT`).

## 3. Components
```
terminals / harness → nginx → api1 ┐  stateless FastAPI; each runs a day-close loop,
                           → api2 ┤  but only the holder of a Postgres advisory lock acts
                                  └→ PostgreSQL 16
                                      log (source of truth): events, day_close_log
                                      read models: store_days, adjustments, sales, parked,
                                                   giftcards, leases, loyalty, snapshots
```
The replicas share nothing; all coordination happens in Postgres. nginx may retry a failed POST on the
other replica. That's only safe because every write is idempotent.

## 4. Data model
| Table | Purpose |
|---|---|
| `events` | Append-only log: `event_id` PK, `seq`, type, store, `occurred_at`, `business_date`, `booked_date`, payload |
| `day_close_log` | Closes are log entries too, so replay repeats them in the same position |
| `store_days` | Per store-day: sales, returns, voids, `adj_in`, `closed`. A trigger blocks UPDATE/DELETE once closed |
| `adjustments` | Late amount: `booked_date` (open day) linked to `original_date` (closed day) |
| `sales`, `parked` | Known sales; returns/voids waiting for their sale |
| `giftcards`, `giftcard_leases`, `giftcard_flags` | Balance, overspend limit, per-store leases, overspend flags |
| `loyalty_counters`, `loyalty_flags` | PN-counter per (account, store); negative-balance log |
| `applied_batches` | Written in the batch's own transaction; lets a reader prove it never saw half a batch |

## 5. Consistency model
- **One batch = one transaction:** shared close lock → per-store advisory locks in sorted order →
  `INSERT … ON CONFLICT (event_id) DO NOTHING RETURNING seq` → apply only the new rows → record the batch → commit.
- **Per-store locks, not a global lock:** a store's totals change only through its own events, so stores can
  ingest in parallel. Sorted lock order prevents lock cycles. Any deadlock or serialization error retries the
  whole transaction, which is safe because it's idempotent.
- **Order independence:** totals are sums, and sums don't care about order. A void or return without its sale
  is parked, then applied in the transaction where the sale arrives. A void cancels the sale on the sale's day;
  a return counts on the return's own day.
- **Day close:** one transaction under an *exclusive* lock freezes every store through date D. Ingest holds the
  same lock *shared*, so an event lands either fully before the close (inside the day) or fully after it
  (an adjustment). Never half. The open day a late event books into is saved as `booked_date` at ingest.
- **Reads:** each read is one REPEATABLE READ snapshot. `/totals` returns the money in the read models and the
  money recorded for applied batches from the same snapshot. They must be equal, so a partial batch would show.
- **Rebuild:** truncate the read models and replay `events` + `day_close_log` in `seq` order, using the stored
  `booked_date` and never the clock. Within a store, `seq` is assigned while the store lock is held, so seq order
  equals the live order. The SHA-256 is taken over the totals rows in a fixed order.
- **Snapshots:** copy the read models at position S under the exclusive lock, so nothing ≤ S is still
  uncommitted. A rebuild then loads the snapshot and replays only rows after S. One is taken after every day close.

## 6. Gift cards
- **Online:** lock the card row (`SELECT … FOR UPDATE`) and decline if the balance would go below 0. Exact.
- **Offline:** while online, a store gets a **lease** for a card. Offline, a terminal may spend only what's left
  of its lease.
- **Invariant,** checked under the card lock on every lease grant and online redeem:
  `balance − Σ(granted − used) ≥ −overspend_limit`.
  Offline spend ≤ Σ granted, so the final balance ≥ −limit, so **overspend ≤ limit**.
- Offline redeems are always accepted on upload (the goods are gone). A negative balance flags the card with the
  overspend amount.
- **Trade-off:** a store without a lease declines that card while offline, and leased money can't be spent online.
  Smaller leases mean more declines; a bigger limit means more risk.

## 7. Loyalty
A PN-counter: each store keeps grow-only `earned` and `burned` per account; balance = Σ earned − Σ burned.
Addition commutes and ingest is exactly-once, so every upload order converges.
**Negative policy:** accept the offline burn (the reward was already given), flag the account, block online burns
until earns bring it back to ≥ 0.

## 8. Failure modes
| Failure | Handling |
|---|---|
| Duplicate or retried batch | Unique `event_id` → no effect |
| Same batch on both replicas | Store lock + unique key → counted once (tested with 8 threads) |
| Replica `kill -9` mid-batch | Transaction never commits; retried elsewhere (tested; harness run with SIGKILL) |
| Deadlock / serialization error | Sorted lock order + whole-transaction retry |
| Late event racing the day close | Shared/exclusive lock → exactly one outcome (race tested 15×) |
| Code tries to edit a closed day | Database trigger rejects it |
| Day-closer replica dies | Its advisory lock is released; the other replica takes over |
| Sale never arrives | Return stays parked, visible at `/parked` |
| Postgres down | API returns 5xx; terminals keep buffering and retry |

## 9. Deliberately left out
Per-store timezones, cross-store returns, fraud rules for returns (capping at the sale amount, returns of voided
sales), lease expiry, authentication, Postgres HA, and bulk set-based ingest (currently about 300 events/s).
I spent the time on the hard core and the tests instead. Each gap and the risk it leaves is listed in the README.

## 10. How it's verified
25 tests, including a Hypothesis property test: random events, shuffles, duplicates and day closes must give the
same totals as an independent reference, leave closed days unchanged, and rebuild to the live hash. It found one
real bug: a new store was registered at a different point live vs. on replay, which I fixed. The harness
(100k events, 300 stores, 50 req/s readers, one replica killed mid-run) prints **ALL PASS**.
