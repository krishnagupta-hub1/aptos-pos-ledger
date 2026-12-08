import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DATABASE_URL", "postgresql://postgres@localhost:5432/ledger_test")
os.environ["TEST_MODE"] = "1"
os.environ["CLOSER_ENABLED"] = "0"
os.environ.setdefault("GIFTCARD_MAX_OVERSPEND", "2000")
os.environ.setdefault("GIFTCARD_MAX_LEASE_PER_STORE", "2500")

import psycopg  # noqa: E402
import pytest  # noqa: E402

from app import config, db  # noqa: E402


def _ensure_database():
    url = config.DATABASE_URL
    base, name = url.rsplit("/", 1)
    with psycopg.connect(base + "/postgres", autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            c.execute(f'CREATE DATABASE "{name}"')


_ensure_database()
db.init_schema()


def pytest_sessionfinish(session, exitstatus):
    db.close_pool()


@pytest.fixture(autouse=True)
def clean_db():
    reset()
    yield


def reset():
    from app.rebuild import READ_MODELS, drop_snapshot

    def tx(cur):
        cur.execute("TRUNCATE events, day_close_log, applied_batches, giftcard_leases, " + ", ".join(READ_MODELS))
        cur.execute("UPDATE close_state SET closed_through = NULL")
        cur.execute("UPDATE clock_override SET fixed_now = NULL")
        drop_snapshot(cur)
    db.run_tx(tx)


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from app.main import app
    with TestClient(app) as c:
        yield c
