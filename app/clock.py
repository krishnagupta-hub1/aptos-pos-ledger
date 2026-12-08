"""Shared clock. In TEST_MODE the harness can pin 'now' in the database so both replicas agree."""
from datetime import date, datetime, timedelta, timezone

from app import config


def now(cur) -> datetime:
    cur.execute("SELECT fixed_now FROM clock_override WHERE id = 1")
    row = cur.fetchone()
    if config.TEST_MODE and row and row["fixed_now"] is not None:
        return row["fixed_now"]
    return datetime.now(timezone.utc)


def business_date(ts: datetime) -> date:
    """The business day a moment belongs to: local time minus the close hour (02:00)."""
    local = ts.astimezone(config.STORE_TZ)
    return (local - timedelta(hours=config.DAY_CLOSE_HOUR)).date()
