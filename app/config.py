import os
from zoneinfo import ZoneInfo

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres@localhost:5432/ledger")
STORE_TZ = ZoneInfo(os.getenv("STORE_TZ", "Asia/Kolkata"))
DAY_CLOSE_HOUR = int(os.getenv("DAY_CLOSE_HOUR", "2"))          # business day ends at 02:00
TEST_MODE = os.getenv("TEST_MODE", "0") == "1"                   # enables /admin/clock and /admin/reset
CLOSER_INTERVAL_S = float(os.getenv("CLOSER_INTERVAL_S", "5"))
CLOSER_ENABLED = os.getenv("CLOSER_ENABLED", "1") == "1"
GIFTCARD_MAX_OVERSPEND = int(os.getenv("GIFTCARD_MAX_OVERSPEND", "2000"))     # per card, minor units
GIFTCARD_MAX_LEASE_PER_STORE = int(os.getenv("GIFTCARD_MAX_LEASE_PER_STORE", "2500"))
POOL_MAX = int(os.getenv("POOL_MAX", "20"))
REPLICA = os.getenv("REPLICA", "local")
SNAPSHOT_ON_CLOSE = os.getenv("SNAPSHOT_ON_CLOSE", "1") == "1"   # snapshot read models after each day close
