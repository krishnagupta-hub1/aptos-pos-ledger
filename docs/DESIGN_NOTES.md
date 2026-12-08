# Design notes (draft by Claude, to be rewritten by Krishna as docs/DESIGN.md)

> The brief says the design doc must be **your own reasoning**. Use these notes as raw material:
> rewrite every section in your own words, cut what you can't defend, and keep DESIGN.md to 1–2 pages.
> Then delete this file, or keep it and say it's the AI-assisted draft.

## 1. Problem and the hard core
Terminals upload buffered events after up to 6 h offline: duplicated, shuffled, up to 48 h late.
The hard core, named before coding (see the first commit, PLAN.md):
1. Exactly-once effects on at-least-once delivery, on two replicas.
2. Order independence (void or return before its sale).
3. Closed days immutable; late events become linked adjustments.
4. Offline gift-card overspend with a provable, configurable bound; online exact.
5. Loyalty balances converge; negative-balance policy.
6. Deterministic rebuild (same SHA-256).

## 2. Assumptions
- All stores in one timezone; business day = local time − 2 h; closes at 02:00 for the whole chain at once.
- `event_id` is globally unique and stable across retries (terminals generate UUIDs).
- A return or void references a sale at the same store (sale IDs are namespaced by store).
- Gift-card redemption and loyalty are tenders/points, not revenue: they don't change store totals.
- Money is integer minor units everywhere (BIGINT).

## 3. Components
```
 terminals / harness ──HTTP──> nginx ──> api1 ┐   (stateless FastAPI; each runs a day-close loop,
                                    └──> api2 ┤    only the pg_try_advisory_lock holder works)
                                              └──> PostgreSQL 16
                                                    ├─ log:  events, day_close_log  (source of truth)
                                                    └─ read models: store_days, adjustments, sales,
                                                       parked, giftcards, loyalty_*, snapshots
```
- Replicas share nothing; all coordination is in Postgres (unique keys, row locks, advisory locks).
- nginx retries a failed POST on the other replica. This is safe only because every write is idempotent.

## 4. Data model (key tables)
- `events(event_id PK, seq, type, store_id, occurred_at, business_date, booked_date, payload, batch_id)`: append-only.
- `day_close_log(seq, store_id|'*', business_date)`: closes are log entries too, so replay repeats them.
- `store_days(store_id, business_date, sales, returns, voids, adj_in, closed)`: a trigger forbids UPDATE/DELETE once closed.
- `adjustments(source_event_id, kind, store_id, booked_date, original_date, amount)`.
- `sales`, `parked` (returns/voids waiting for their sale).
- `giftcards(balance, overspend_limit, flagged, overspend)`, `giftcard_leases(card, store, granted, used)`, `giftcard_flags`.
- `loyalty_counters(account, store, earned, burned)`: the PN-counter; `loyalty_flags`.
- `applied_batches(batch_id, new_events, net_delta)`: written in the batch's transaction (used to prove atomicity).

## 5. Consistency model
- **One batch = one Postgres transaction** (READ COMMITTED). Steps: shared close lock → per-store
  advisory locks in sorted order → `INSERT ... ON CONFLICT (event_id) DO NOTHING RETURNING seq` →
  project only the new rows → write `applied_batches` → commit.
- **Why per-store locks, not a global lock:** a store's totals are only touched by that store's
  events, so stores ingest in parallel. Sorted lock order rules out lock cycles. Deadlocks and
  serialization errors retry the whole transaction, which is safe because it's idempotent.
- **Order independence:** totals are sums, and sums commute. A void or return whose sale is missing
  is parked and applied in the transaction where the sale arrives. A void always removes the sale's
  amount on the sale's day; a return always counts on the return's own day. Any order gives the same totals.
- **Day close:** one transaction under the EXCLUSIVE close lock freezes every store through date D.
  Ingest holds that lock SHARED, so each event lands entirely before the close (in the day) or entirely
  after it (adjustment). Never half. A late event records `booked_date` (first open day) at ingest,
  so replay books it to the same day.
- **Readers:** every read is one REPEATABLE READ snapshot. `/totals` returns money in read models AND
  money of applied batches from the same snapshot; they must be equal, so a partial batch would show.
- **Rebuild:** truncate read models, replay `events` ∪ `day_close_log` ordered by `seq`, using stored
  `booked_date`, never the wall clock. Per store, seq order = live apply order (seq is assigned
  while the store lock is held). SHA-256 over the totals rows in a fixed order.
- **Snapshots:** copy read models at seq S under the exclusive close lock (so nothing ≤ S is
  uncommitted); rebuild = load snapshot + replay seq > S. Taken after every day close.

## 6. Gift cards: bounded offline overspend
- Online: `SELECT ... FOR UPDATE` on the card; decline if the balance would go below 0. Exact.
- Offline: a store gets a **lease** while online. A terminal may spend offline only what its lease has left.
- Server invariant, checked under the card lock on every lease grant and online redeem:
  `balance − Σ(granted − used) ≥ −overspend_limit`.
- Proof: offline spend ≤ Σ granted ⇒ final balance ≥ −overspend_limit ⇒ overspend ≤ limit.
- Uploads of offline redeems are always accepted (the goods are gone). If the balance goes negative,
  the card is flagged with the overspend amount.
- Worked example: balance 3000, limit 2000, leases 2500 at X and 2500 at Y (Σ 5000 = 3000 + 2000).
  Both spend 2500 → balance −2000 → flagged, exactly at the bound.
- **Trade-off (customer friction):** a store with no lease declines that card while offline, and
  leased money can't be spent online. Smaller leases mean more declines; a larger limit means more risk.

## 7. Loyalty
- PN-counter: per (account, store) grow-only `earned` and `burned`; balance = Σ earned − Σ burned.
  Commutative + exactly-once ingest ⇒ converges for any upload order.
- Negative policy: accept the offline burn (the reward was given), flag the account, block online
  burns until earns bring it back to ≥ 0. Earns repay the deficit automatically.

## 8. Failure modes
| Failure | What happens |
|---|---|
| Duplicate or retried batch | Unique `event_id` → no effect; response reports duplicates |
| Same batch on both replicas | One inserts, the other sees conflicts; counted once (tested with 8 threads) |
| `kill -9` mid-batch | Transaction never commits; terminal or nginx retries; idempotent (tested; harness run with SIGKILL) |
| Deadlock / serialization | Sorted lock order + whole-transaction retry |
| Late event vs day close race | Shared/exclusive close lock → exactly one outcome (tested 15×) |
| Bug tries to edit a closed day | DB trigger raises; transaction rolls back |
| Closer replica dies | Its session advisory lock drops; the other replica's loop takes over |
| Return/void before sale | Parked → resolved when the sale arrives |
| Sale never arrives | Stays parked, visible at `/parked` |
| Offline overspend | Bounded by leases, flagged |
| Postgres down | API returns 5xx; terminals keep buffering and retry later |

## 9. Deliberately left out
Per-store timezones, cross-store returns, return-amount fraud rules, lease expiry, auth, Postgres HA,
set-based (bulk) ingest. Each is listed in the README with the risk it leaves.

## 10. Evidence
- 20 tests, including a Hypothesis property test: random events + shuffles + duplicates + random
  day closes → effective totals equal an independent reference, closed days unchanged, full and
  snapshot rebuild hash equal to live. The property test found a real bug (store registration
  order differed between live and replay), now fixed.
- The full harness (100k events, 300 stores, 50 req/s readers, one replica SIGKILLed) prints ALL PASS.
