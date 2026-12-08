# Aptos P2 — Offline-first POS Ledger: Implementation Plan

Candidate: Krishna Gupta · Stack: Python 3.12 + FastAPI + PostgreSQL 16 · Deadline: 9 Dec 2026, 12:00 IST (target: submit by 11:00)

This plan was written **before any code**, so the hard core is named up front (rubric: Architecture & design).

---

## 1. Grading summary (from the Aptos PDFs)

| Dimension | Weight | What "Strong (4)" means |
|---|---|---|
| Architecture & design | 25 | Hard core named before coding; consistency model chosen on purpose; failure modes stated; diagram matches the build |
| Correctness of the hard core | 30 | Harness invariants pass under concurrency and chaos; tests that try to break the design |
| Code quality & tests | 15 | Clear module boundaries, small surface, risk-focused tests, no dead abstractions |
| Trade-offs & scoping | 15 | Deliberate cuts, remaining risk explained, choices defended |

- Score = Σ(rating ÷ 4 × weight). Pass = 60+ **and** every Level 1 item met.
- Bonus: Level 2 up to +5, any working Level 3 item up to +5 (cap 100).
- **Automatic fail:** an invariant broken in the live harness run (money that doesn't add up), unless we find and explain it first.
- Deliverables: design doc (1–2 pages), code + tests for the hard core, `docker compose up`, README (run, known limits, next week), `harness/` folder separate from app code, GitHub commits at least every 2 hours.

### P2 levels
- **L1 (pass bar):** idempotent ingest on two replicas · correct net daily totals per store · orphan returns parked and resolved.
- **L2:** day close with adjustment entries · gift-card scheme with a provable overspend limit · read-model rebuild gives an identical hash.
- **L3:** convergent loyalty balances with a negative-balance policy · snapshots make a rebuild fast at 10M events.

### P2 Definition of Done (what the harness checks)
1. 100,000 events (12% duplicates, shuffled within 48 h, 3% orphan returns, 20 store outages) → every store-day total matches the harness checksum exactly.
2. Ingest runs while totals are queried at 50 req/s → no query sees a partly applied batch.
3. Late events after day close appear only as adjustments; a closed day's stored total never changes.
4. 40 gift cards redeemed at once at 2–5 offline stores → overspend per card ≤ configured limit, every overspend flagged.
5. Drop and rebuild read models → same SHA-256 over the totals table.

---

## 2. The hard core (named up front)

1. **Exactly-once effects on top of at-least-once delivery**, for every event type, across two replicas.
2. **Order independence:** voids before sales, returns before sales, shuffles of up to 48 h must all give the same final state.
3. **Closed days are immutable:** late events become linked adjustments in the next open day.
4. **Bounded offline gift-card overspend** with a provable, configurable hard limit; exact online redemption.
5. **Convergent loyalty balances** (CRDT) plus a defined negative-balance policy.
6. **Deterministic rebuild:** same log in → byte-identical totals out (same SHA-256).

---

## 3. Architecture

```
            harness (generator, load, checker, chaos)
                         │ HTTP
                    ┌────▼────┐
                    │  nginx  │  round-robin
                    └──┬───┬──┘
              ┌────────┘   └────────┐
         ┌────▼────┐           ┌────▼────┐
         │  api1   │           │  api2   │  FastAPI, stateless
         │ +closer │           │ +closer │  closer = background day-close loop
         └────┬────┘           └────┬────┘  (only the advisory-lock holder works)
              └─────────┬───────────┘
                   ┌────▼─────┐
                   │ Postgres │  event log (source of truth) + read models
                   └──────────┘
```

- **Stateless replicas:** all coordination happens in Postgres (unique keys, row locks, advisory locks). Either replica can die at any moment.
- **Day-close loop** runs in every replica and takes `pg_try_advisory_lock(CLOSER)`, so only one replica closes days at a time. If it dies, the lock is released and the other takes over.
- **Injectable clock:** `GET/POST /admin/clock` (enabled only in test mode) lets the harness jump to 02:00 without waiting.
- **Business date** = date of (local occurred_at − 2 h). A store's day D closes at D+1 02:00.

---

## 4. Data model (Postgres; all money is BIGINT minor units)

| Table | Purpose / key columns |
|---|---|
| `events` | Append-only log, source of truth. `event_id` PK, `seq` BIGSERIAL (ingest order), `type`, `store_id`, `terminal_id`, `occurred_at`, `business_date`, `booked_date` (the day it was booked into, fixed at ingest), `payload` JSONB, `batch_id`, `received_at` |
| `day_close_log` | Log of close actions (`store_id`, `business_date`, `seq`). Part of the log so rebuilds replay closes in the same position |
| `sales` | `sale_id` PK, `store_id`, `business_date`, `amount`, `voided`, `returned_amount` |
| `parked_returns` | Returns whose sale hasn't arrived yet |
| `parked_voids` | Voids whose sale hasn't arrived yet |
| `store_days` | `(store_id, business_date)` PK: `sales`, `returns`, `voids`, `adjustments`, `net`, `closed`, `closed_at` |
| `adjustments` | `event_id`, `store_id`, `booked_date` (open day), `original_date` (closed day), `amount` |
| `giftcards` | `card_id`, `balance`, `overspend_limit`, `flagged`, `overspend` |
| `giftcard_leases` | `(card_id, store_id)`: `granted`, `used` |
| `giftcard_redemptions` | One row per redeem event (online/offline, amount) |
| `loyalty_counters` | `(account_id, store_id)`: `earned`, `burned` (PN-counter) |
| `loyalty_flags` | Negative-balance policy log |
| `applied_batches` | `batch_id`, written in the same transaction as the batch |

A trigger forbids updating a `store_days` row once `closed = true`, as a safety net.

---

## 5. Consistency model & how each hard-core item is solved

**Ingest transaction (one per batch, any replica):**
1. Sort events by `(store_id, event_id)`; take `pg_advisory_xact_lock(store_id)` for each distinct store in sorted order. Stores are serialized individually (no global lock), and the sorted order prevents deadlocks.
2. `INSERT INTO events … ON CONFLICT (event_id) DO NOTHING RETURNING event_id` → only new events go to the projector.
3. The projector updates read models for the new events.
4. Insert `applied_batches(batch_id)`; commit.
5. Deadlock or serialization failure → retry the whole transaction (up to 5×). Safe because steps 1–4 are idempotent.

**Order independence:**
- Void before sale → parked in `parked_voids`; the sale arrives already voided (contributes 0).
- Return before sale → parked in `parked_returns`; applied in the same transaction the sale arrives in.
- Property test (Hypothesis): any shuffle plus any duplication of an event stream → identical totals hash.

**Day close:**
- Under the store lock: mark `store_days.closed = true`, write `day_close_log`.
- A later event whose business_date is closed → `booked_date` = the store's earliest open day ≥ today; an `adjustments` row links to the original date. The closed row is never touched.

**Gift cards (escrow leases):**
- Online `POST /giftcards/{id}/redeem`: `SELECT … FOR UPDATE`; decline if balance < amount. Exact, no overspend.
- While online, a store calls `POST /giftcards/{id}/lease {store_id, amount}`. Server rule: **Σ outstanding leases ≤ balance + overspend_limit** (`overspend_limit` configurable per card, default from env `GIFTCARD_MAX_OVERSPEND`).
- Offline, a terminal may redeem only up to `lease.granted − lease.used`; with no lease it declines.
- On upload, offline redeems are always recorded (the goods already left the store). The balance may go negative; if negative, the card is flagged with the overspend amount.
- **Proof:** total offline spend ≤ Σ leases ≤ balance + limit ⇒ overspend ≤ limit.
- Trade-off: a customer at a store with no lease is declined while offline (accepted friction for a hard bound).

**Loyalty (PN-counter CRDT):**
- balance = Σ earned − Σ burned over all stores. Addition is commutative and ingest is idempotent ⇒ converges for any arrival order.
- Negative policy: allow it, log a flag, block online burns while negative, and future earns repay the deficit first (automatic, since it's a sum).

**Queries never see a partial batch:**
- `GET /totals` runs in one REPEATABLE READ transaction and returns totals plus the list of applied batch IDs from the same snapshot. The checker recomputes expected totals from exactly those batches.

**Deterministic rebuild:**
- `POST /admin/rebuild`: in one transaction, truncate the read models and replay `events` plus `day_close_log` merged by `seq`, using the stored `booked_date`. No wall-clock reads during replay.
- `GET /admin/hash`: SHA-256 over `store_days` and `adjustments` rows in a fixed `ORDER BY`, with a canonical text format.

---

## 6. Failure modes

| Failure | Handling |
|---|---|
| Duplicate / retried batch | `ON CONFLICT DO NOTHING`; no read-model change |
| Same batch on both replicas at once | Store advisory locks plus the unique key; one wins, the other sees no new rows |
| Replica killed mid-batch (`kill -9`) | Transaction never commits; the terminal retries; idempotent |
| Deadlock / serialization error | Sorted lock order plus automatic retry |
| Late event for a closed day | Adjustment in the next open day; trigger blocks edits to closed rows |
| Return or void before its sale | Parked, resolved on sale arrival |
| Return for a sale that never arrives | Stays parked; reported by `GET /admin/parked` (known limit) |
| Closer replica dies | Advisory lock released; the other replica's loop takes over |
| Gift card overspent offline | Bounded by leases; flagged with amount |
| Loyalty goes negative | Flag logged; burns blocked until positive |
| Postgres down | API returns 503; terminals keep buffering (at-least-once) |

---

## 7. Deliberately left out (with remaining risk)

- **Real multi-timezone stores:** one configured timezone (Asia/Kolkata). Risk: chains spanning timezones need a per-store tz column.
- **Auth / terminal identity:** none. Risk: a forged batch could be ingested.
- **Postgres HA:** a single instance. Risk: a single point of failure, but no data is lost if it restarts (durable WAL).
- **Lease expiry / renewal:** leases are manually granted in the harness. Risk: unused leases lock spendable balance until released.
- **Snapshots at 10M events (L3):** stretch goal only; the rebuild is a full replay.

---

## 8. API

| Method | Path | Purpose |
|---|---|---|
| POST | `/events/batch` | Ingest `{batch_id, terminal_id, events[]}` |
| GET | `/stores/{store}/days/{date}` | One store-day plus its adjustments |
| GET | `/totals` | All store-days plus applied batch IDs (single snapshot) |
| POST | `/giftcards` | Create a card |
| POST | `/giftcards/{id}/lease` | Grant a lease to a store |
| POST | `/giftcards/{id}/redeem` | Online redeem (exact) |
| GET | `/giftcards/{id}` | Balance, leases, flag, overspend |
| GET | `/loyalty/{account}` | Merged balance plus flags |
| POST | `/admin/close-day` | Close a store-day now (test and ops) |
| POST | `/admin/rebuild` | Rebuild read models from the log |
| GET | `/admin/hash` | SHA-256 of the totals |
| GET/POST | `/admin/clock` | Test clock (TEST_MODE only) |
| GET | `/health`, `/metrics` | Liveness, Prometheus counters |

---

## 9. Repository layout

```
aptos-pos-ledger/
├── app/            # application code only
│   ├── main.py         # FastAPI routes (thin)
│   ├── ingest.py       # batch transaction, locks, retry
│   ├── projector.py    # applies one event to read models
│   ├── dayclose.py     # close loop + adjustments
│   ├── giftcards.py    # leases, online redeem, flags
│   ├── loyalty.py      # PN-counter + policy
│   ├── rebuild.py      # replay + hash
│   ├── clock.py, db.py, models.py
│   └── schema.sql
├── tests/          # pytest + Hypothesis
├── harness/        # generator, reference calculator, load, checker, chaos
├── docs/DESIGN.md  # 1–2 page design doc (Krishna's own words)
├── docker-compose.yml, Dockerfile, nginx.conf
└── README.md
```

---

## 10. Tests aimed at risk

- All 8 worked examples from the PDF, as tests.
- Hypothesis: random shuffle plus duplication of an event stream → same hash.
- Two threads ingest the same batch at the same moment → counted once.
- Late event racing with day close → either before the close (in the day) or after it (adjustment), never both.
- 20 concurrent online redeems on one card → never overspent.
- Offline leases across 2–5 stores → overspend ≤ limit and flagged.
- Rebuild ×3 → identical hash every time.

## 11. Harness

- `generate.py --seed N --events 100000`: the panel's mix, plus expected checksums from `reference.py` (a simple calculator sharing no code with `app/`).
- `load.py`: uploads batches round-robin through nginx while querying `/totals` at 50 req/s.
- `check.py`: runs every DoD item and prints PASS/FAIL. `--chaos` kills one replica mid-run.

---

## 12. Build schedule (IST)

| Time | Milestone | Commit |
|---|---|---|
| 18:45–19:00 | Plan files, repo setup | #1 plan |
| 19:00–21:00 | Scaffold, compose, schema, idempotent ingest, totals | #2 |
| 21:00–23:00 | Voids, orphan returns, concurrency tests → **Level 1 done** | #3 |
| 23:00–01:00 | Day close, adjustments, rebuild + hash | #4 |
| 01:00–03:00 | Gift-card leases + online redeem, loyalty → **Level 2 + L3 item done** | #5 |
| 03:00–05:00 | Harness at 100k, fixes | #6 |
| 05:00–07:00 | README, design-doc draft, polish | #7 |
| 07:00–11:00 | Krishna: verify, rewrite doc, learn code, package, submit | #8+ |
