# Offline-first POS ledger with gift-card protection (Aptos P2)

A central ledger for 300 stores / 2,400 terminals that upload buffered events after being offline
for hours. Events can be duplicated, out of order and up to 48 h late, yet every store-day total
stays exact, closed days never change, offline gift-card overspend has a hard limit, loyalty
balances converge, and every read model can be rebuilt to the same SHA-256.

**Stack:** Python 3.12 · FastAPI · PostgreSQL 16 · nginx · Docker Compose · pytest + Hypothesis

Design: [`docs/DESIGN.md`](docs/DESIGN.md) · Plan written before coding: [`PLAN.md`](PLAN.md)

---

## Run it

```bash
docker compose up --build            # postgres + api1 + api2 + nginx on http://localhost:8080
```

- API docs (Swagger): http://localhost:8080/docs
- Health: http://localhost:8080/health · Metrics: http://localhost:8080/metrics
- Responses carry an `X-Replica` header showing which replica answered.

### Run the tests (25 tests, about 30 s)
```bash
docker compose run --rm harness pytest -q
```

### Run the harness (the Definition of Done, PASS/FAIL per item)
```bash
docker compose run --rm harness python -m harness.check --quick   # 10k events, 30 stores, ~1 min
docker compose run --rm harness python -m harness.check           # 100k events, 300 stores, ~6-8 min
```

### Chaos: kill a replica with `kill -9` mid-run
In a second terminal, while the full harness is running:
```bash
./harness/chaos.sh            # SIGKILL api1 after 40 s, restart it 20 s later
```
nginx retries the in-flight POST on the other replica and the harness client retries on errors.
Both are safe because every write is idempotent. The checker must still print `ALL PASS`.
Evidence: [`docs/evidence/full-100k-run-with-kill9.log`](docs/evidence/full-100k-run-with-kill9.log) (full run, replica
killed mid-run) and [`docs/evidence/windows-docker-quick-run.log`](docs/evidence/windows-docker-quick-run.log)
(fresh clone on Windows + Docker Desktop: `docker compose up`, tests, quick harness).

### Without Docker
```bash
pip install -r requirements.txt
export DATABASE_URL=postgresql://postgres@localhost:5432/ledger TEST_MODE=1
uvicorn app.main:app --port 8001 &  REPLICA=r2 uvicorn app.main:app --port 8002 &
LEDGER_URL=http://localhost:8001,http://localhost:8002 python -m harness.check --quick
pytest -q                     # uses database ledger_test (created automatically)
```

---

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/events/batch` | Ingest `{batch_id, terminal_id, events[]}` (sale, return, void, giftcard_redeem, loyalty_earn, loyalty_burn) |
| GET | `/totals` | Chain summary from one snapshot, with a `consistent` self-check |
| GET | `/totals/days?store_id=` | Per store-day: net, reported total, linked adjustments, effective total, closed |
| GET | `/stores/{store}/days/{date}` | One store-day plus its adjustments |
| GET | `/parked` | Returns and voids still waiting for their sale |
| POST | `/giftcards` | Issue a card `{card_id, amount, overspend_limit?}` |
| POST | `/giftcards/{id}/lease` | Grant an offline lease to a store `{store_id, amount}` |
| POST | `/giftcards/{id}/lease/{store}/release` | Return the unused part of a lease |
| POST | `/giftcards/{id}/redeem` | Online redeem (exact). Header `Idempotency-Key` |
| GET | `/giftcards`, `/giftcards/{id}` | Balances, leases, flags, overspend |
| GET | `/loyalty`, `/loyalty/{account}` | Merged balance, per-store counters, flags |
| POST | `/loyalty/{account}/burn` | Online burn (blocked while negative). Header `Idempotency-Key` |
| POST | `/admin/close-day` | Close due days now, or `{through}` / `{store_id, through}` |
| POST | `/admin/rebuild?mode=full\|snapshot` | Drop and rebuild read models from the log |
| POST | `/admin/snapshot` · GET `/admin/hash` | Snapshot read models · SHA-256 of the totals |
| POST | `/admin/clock` · `/admin/reset` | TEST_MODE only: pin the shared clock, wipe data |

Example:
```bash
curl -s localhost:8080/events/batch -H 'content-type: application/json' -d '{
  "batch_id": "T1-0001", "terminal_id": "S12-T1",
  "events": [{"event_id": "e-101", "type": "sale", "store_id": "S12",
              "occurred_at": "2026-12-07T12:00:00+05:30", "amount": 1250}]}'
curl -s localhost:8080/stores/S12/days/2026-12-07
```

### Totals vocabulary
- **net**: the day's own sales − returns − voids. Frozen once the day closes.
- **reported_total**: net + adjustments booked into this day (what finance saw for that day).
- **effective_total**: net + late adjustments that belong to this day (the true economic total).
  The harness checks this against its reference.

---

## Levels delivered

| Level | Item | Where |
|---|---|---|
| L1 | Idempotent ingest on two replicas | `app/ingest.py`, `test_same_batch_from_many_replicas_at_once_counts_once` |
| L1 | Correct net daily totals per store | `app/projector.py`, Hypothesis property test, harness DoD1 |
| L1 | Orphan returns parked and resolved | `parked` table, `test_orphan_return_parked_then_resolved` |
| L2 | Day close with adjustment entries | `app/dayclose.py`, DB trigger, harness DoD3 |
| L2 | Gift-card scheme with a provable overspend limit | `app/giftcards.py` (escrow leases), harness DoD4 |
| L2 | Read-model rebuild gives an identical hash | `app/rebuild.py`, harness DoD5 |
| L3 | Convergent loyalty with a negative-balance policy | `app/loyalty.py` (PN-counter) |
| L3 | Snapshots make rebuild fast | `rebuild(mode="snapshot")`, snapshot after each day close |

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `GIFTCARD_MAX_OVERSPEND` | 2000 | Hard cap on offline overspend per card (minor units) |
| `GIFTCARD_MAX_LEASE_PER_STORE` | 2500 | Largest offline lease one store may hold for one card |
| `DAY_CLOSE_HOUR` / `STORE_TZ` | 2 / Asia/Kolkata | Business day ends 02:00 local |
| `CLOSER_INTERVAL_S` | 5 | How often replicas check whether a day is due to close |
| `SNAPSHOT_ON_CLOSE` | 1 | Snapshot read models after each chain close |
| `TEST_MODE` | 1 in compose | Enables `/admin/clock` and `/admin/reset` (turn off in production) |

## Repository layout
```
app/        application (routes in main.py; logic in ingest, projector, dayclose, giftcards, loyalty, rebuild)
tests/      pytest + Hypothesis: worked examples and tests that try to break the design
harness/    data generator, independent reference calculator, invariant checker, chaos script
docs/       design doc, evidence logs
```

## Known limits
- **One timezone** for all stores (`STORE_TZ`). A multi-timezone chain needs a per-store tz column.
- **Cross-store returns** are out of scope: a return or void refers to a sale at the same store
  (sale IDs are namespaced by store).
- **Returns are not capped** at the sale amount, and a return of a voided sale is still booked.
  Both are fraud rules we would add, flagged rather than rejected (the money has already moved).
- **Returns whose sale never arrives stay parked** forever. They are visible at `/parked` but have no auto-expiry.
- **Leases do not expire.** An unused lease keeps that amount reserved until it is released.
  A store that releases a lease *before* uploading its offline redeems gets those redeems flagged
  `offline_redeem_beyond_lease`, which breaks the bound for that card.
- **No authentication** on terminals or admin endpoints. `TEST_MODE` must be off in production.
- **Single Postgres instance** (no HA). Data is durable across restarts, but it is a single point of failure.
- **Ingest throughput** is about 300 events/s on a laptop (per-event SQL in Python). Fine for the brief,
  not for a real chain at peak.
- **Rebuild holds a write lock** on the log while it runs. Ingest waits (terminals keep buffering).

## What I would do next with another week
1. Lease expiry plus automatic renewal when a store reconnects, and per-card offline floor limits for stores with no lease.
2. Per-store timezones and DST-safe business days.
3. Set-based ingest (`INSERT ... SELECT FROM unnest(...)` and grouped projector updates) for roughly 10x throughput.
4. Fraud rules: cap returns at the sale amount, catch returns on voided sales, give parked returns a TTL and a review queue.
5. Auth: mTLS or signed batches per terminal; admin endpoints behind a separate role.
6. Postgres replica + PgBouncer; read endpoints served from the replica with a lag watermark.
7. A real 10M-event benchmark of snapshot vs full rebuild, plus incremental snapshots.
