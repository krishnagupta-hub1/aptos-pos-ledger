"""HTTP layer. Kept thin: validation + routing; the logic lives in the modules it calls."""
import logging
import threading
import time
from contextlib import asynccontextmanager
from datetime import date
from typing import Literal

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import AwareDatetime, BaseModel, Field, model_validator

from app import config, dayclose, db, giftcards, ingest, loyalty, queries, rebuild

logging.basicConfig(level=logging.INFO)
METRICS: dict[str, float] = {}
_mlock = threading.Lock()


def inc(name: str, by: float = 1) -> None:
    with _mlock:
        METRICS[name] = METRICS.get(name, 0) + by


@asynccontextmanager
async def lifespan(_app):
    db.init_schema()
    closer = None
    if config.CLOSER_ENABLED:
        closer = dayclose.Closer()
        closer.start()
    yield
    if closer:
        closer.stop.set()
    db.close_pool()


app = FastAPI(title="Offline-first POS ledger", lifespan=lifespan)


@app.middleware("http")
async def count_requests(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    inc(f'http_requests_total{{path="{request.scope.get("route").path if request.scope.get("route") else "other"}",'
        f'status="{response.status_code}"}}')
    inc("http_request_seconds_sum", time.perf_counter() - start)
    response.headers["X-Replica"] = config.REPLICA
    return response


@app.exception_handler(giftcards.Declined)
async def declined(_req, exc: giftcards.Declined):
    return JSONResponse(status_code=409, content={"status": "declined", "reason": exc.reason, **exc.info})


# ------------------------------------------------------------------ models
REQUIRED = {
    "sale": ("store_id", "amount"),
    "return": ("store_id", "sale_id", "amount"),
    "void": ("store_id", "sale_id"),
    "giftcard_redeem": ("store_id", "card_id", "amount"),
    "loyalty_earn": ("store_id", "account_id", "points"),
    "loyalty_burn": ("store_id", "account_id", "points"),
}


class Event(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    type: Literal["sale", "return", "void", "giftcard_redeem", "loyalty_earn", "loyalty_burn"]
    store_id: str | None = None
    terminal_id: str | None = None
    occurred_at: AwareDatetime
    amount: int | None = Field(default=None, ge=0)
    sale_id: str | None = None
    card_id: str | None = None
    account_id: str | None = None
    points: int | None = Field(default=None, ge=0)
    mode: Literal["offline"] = "offline"     # batches come from terminals; online redeems use the API

    @model_validator(mode="after")
    def required_fields(self):
        missing = [f for f in REQUIRED[self.type] if getattr(self, f) is None]
        if missing:
            raise ValueError(f"{self.type} requires {missing}")
        return self


class Batch(BaseModel):
    batch_id: str = Field(min_length=1, max_length=200)
    terminal_id: str | None = None
    events: list[Event] = Field(max_length=5000)


class IssueCard(BaseModel):
    card_id: str
    amount: int = Field(ge=0)
    overspend_limit: int | None = Field(default=None, ge=0)


class LeaseReq(BaseModel):
    store_id: str
    amount: int = Field(gt=0)


class RedeemReq(BaseModel):
    amount: int = Field(gt=0)
    store_id: str | None = None


class BurnReq(BaseModel):
    points: int = Field(gt=0)


class CloseReq(BaseModel):
    store_id: str | None = None
    through: date | None = None


class ClockReq(BaseModel):
    fixed_now: AwareDatetime | None = None


# ------------------------------------------------------------------ ingest
@app.post("/events/batch")
def post_batch(batch: Batch):
    events = [e.model_dump(exclude_none=True) for e in batch.events]
    result = ingest.ingest_batch(batch.batch_id, events)
    inc("events_accepted_total", result["accepted"])
    inc("events_duplicate_total", result["duplicates"])
    inc("batches_total")
    return result


# ------------------------------------------------------------------ reads
@app.get("/totals")
def totals():
    return queries.summary()


@app.get("/totals/days")
def totals_days(store_id: str | None = None):
    return queries.days(store_id)


@app.get("/stores/{store_id}/days/{business_date}")
def store_day(store_id: str, business_date: date):
    rows = queries.days(store_id, business_date.isoformat())
    if not rows:
        raise HTTPException(404, "no such store-day")
    return {**rows[0], "adjustments": queries.adjustments_for(store_id, business_date.isoformat())}


@app.get("/parked")
def parked():
    return queries.parked()


# ------------------------------------------------------------------ gift cards
@app.post("/giftcards", status_code=201)
def issue_card(req: IssueCard):
    return giftcards.issue(req.card_id, req.amount, req.overspend_limit)


@app.post("/giftcards/{card_id}/lease")
def lease(card_id: str, req: LeaseReq):
    return giftcards.grant_lease(card_id, req.store_id, req.amount, config.GIFTCARD_MAX_LEASE_PER_STORE)


@app.post("/giftcards/{card_id}/lease/{store_id}/release")
def release(card_id: str, store_id: str):
    return giftcards.release_lease(card_id, store_id)


@app.post("/giftcards/{card_id}/redeem")
def redeem(card_id: str, req: RedeemReq, idempotency_key: str = Header(alias="Idempotency-Key")):
    return giftcards.redeem_online(card_id, req.amount, idempotency_key, req.store_id)


@app.get("/giftcards")
def giftcard_report():
    return queries.giftcard_report()


@app.get("/giftcards/{card_id}")
def get_card(card_id: str):
    return db.run_tx(lambda cur: giftcards.get(cur, card_id), isolation="REPEATABLE READ", read_only=True)


# ------------------------------------------------------------------ loyalty
@app.get("/loyalty")
def loyalty_report():
    return queries.loyalty_report()


@app.get("/loyalty/{account_id}")
def get_loyalty(account_id: str):
    return db.run_tx(lambda cur: loyalty.get(cur, account_id), isolation="REPEATABLE READ", read_only=True)


@app.post("/loyalty/{account_id}/burn")
def burn(account_id: str, req: BurnReq, idempotency_key: str = Header(alias="Idempotency-Key")):
    return loyalty.burn_online(account_id, req.points, idempotency_key)


# ------------------------------------------------------------------ admin
@app.post("/admin/close-day")
def close_day(req: CloseReq):
    if req.store_id and req.through:
        return {"closed": dayclose.close_store_through(req.store_id, req.through)}
    if req.through:
        return {"stores_closed": dayclose.close_chain_through(req.through)}
    return dayclose.close_due()


@app.post("/admin/rebuild")
def do_rebuild(mode: Literal["snapshot", "full"] = "snapshot"):
    return rebuild.rebuild(mode)


@app.post("/admin/snapshot")
def do_snapshot():
    return rebuild.take_snapshot()


@app.get("/admin/hash")
def get_hash():
    return {"sha256": rebuild.current_hash()}


def _test_only():
    if not config.TEST_MODE:
        raise HTTPException(403, "TEST_MODE is off")


@app.post("/admin/clock")
def set_clock(req: ClockReq):
    _test_only()
    db.run_tx(lambda cur: cur.execute("UPDATE clock_override SET fixed_now = %s WHERE id = 1", (req.fixed_now,)))
    return {"fixed_now": req.fixed_now}


@app.post("/admin/reset")
def reset():
    _test_only()

    def tx(cur):
        db.lock_close_exclusive(cur)
        cur.execute("TRUNCATE events, day_close_log, applied_batches, giftcard_leases, "
                    + ", ".join(rebuild.READ_MODELS))
        cur.execute("UPDATE close_state SET closed_through = NULL")
        cur.execute("UPDATE clock_override SET fixed_now = NULL")
        rebuild.drop_snapshot(cur)
    db.run_tx(tx)
    return {"reset": True}


# ------------------------------------------------------------------ ops
@app.get("/health")
def health():
    db.run_tx(lambda cur: cur.execute("SELECT 1"))
    return {"status": "ok", "replica": config.REPLICA}


@app.get("/metrics", response_class=PlainTextResponse)
def metrics():
    s = queries.summary()
    lines = [f"ledger_{k} {v}" for k, v in sorted(METRICS.items())]
    lines += [f"ledger_events_in_log {s['events_in_log']}", f"ledger_parked_events {s['parked']}",
              f"ledger_batches_applied {s['batches_applied']}"]
    return "\n".join(lines) + "\n"
