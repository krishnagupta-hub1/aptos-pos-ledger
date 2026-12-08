-- Offline-first POS ledger schema. All money is BIGINT minor units.
-- The event log (events + day_close_log) is the source of truth;
-- every other table is a read model that /admin/rebuild can recreate.

CREATE SEQUENCE IF NOT EXISTS log_seq;

-- ---------------------------------------------------------------- log
CREATE TABLE IF NOT EXISTS events (
    event_id      TEXT PRIMARY KEY,
    seq           BIGINT NOT NULL UNIQUE DEFAULT nextval('log_seq'),
    type          TEXT NOT NULL,
    store_id      TEXT,
    terminal_id   TEXT,
    occurred_at   TIMESTAMPTZ NOT NULL,
    business_date DATE,
    booked_date   DATE,          -- open day this event books into if it is late; fixed at ingest
    payload       JSONB NOT NULL,
    batch_id      TEXT NOT NULL,
    received_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Day close actions are part of the log so rebuild replays them in the same position.
-- store_id = '*' means "close every known store through business_date".
CREATE TABLE IF NOT EXISTS day_close_log (
    seq           BIGINT PRIMARY KEY DEFAULT nextval('log_seq'),
    store_id      TEXT NOT NULL,
    business_date DATE NOT NULL,
    closed_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS applied_batches (
    batch_id    TEXT PRIMARY KEY,
    new_events  INT NOT NULL,
    duplicates  INT NOT NULL,
    net_delta   BIGINT NOT NULL,      -- money effect of this batch on store totals
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- -------------------------------------------------- operational state (not rebuilt)
CREATE TABLE IF NOT EXISTS clock_override (
    id         INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    fixed_now  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS giftcard_leases (
    card_id   TEXT NOT NULL,
    store_id  TEXT NOT NULL,
    granted   BIGINT NOT NULL CHECK (granted >= 0),
    used      BIGINT NOT NULL DEFAULT 0,   -- rebuilt from offline redeem events
    PRIMARY KEY (card_id, store_id)
);

-- ------------------------------------------------------------ read models
CREATE TABLE IF NOT EXISTS close_state (
    id             INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    closed_through DATE            -- chain-wide close watermark
);

CREATE TABLE IF NOT EXISTS stores (
    store_id     TEXT PRIMARY KEY,
    last_closed  DATE              -- every business_date <= last_closed is frozen
);

CREATE TABLE IF NOT EXISTS sales (
    store_id      TEXT NOT NULL,
    sale_id       TEXT NOT NULL,
    business_date DATE NOT NULL,
    amount        BIGINT NOT NULL,
    voided        BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (store_id, sale_id)
);

-- Returns and voids that arrived before their sale.
CREATE TABLE IF NOT EXISTS parked (
    event_id      TEXT PRIMARY KEY,
    kind          TEXT NOT NULL CHECK (kind IN ('return', 'void')),
    store_id      TEXT NOT NULL,
    sale_id       TEXT NOT NULL,
    business_date DATE NOT NULL,
    amount        BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS parked_by_sale ON parked (store_id, sale_id);

CREATE TABLE IF NOT EXISTS store_days (
    store_id      TEXT NOT NULL,
    business_date DATE NOT NULL,
    sales         BIGINT NOT NULL DEFAULT 0,
    returns       BIGINT NOT NULL DEFAULT 0,
    voids         BIGINT NOT NULL DEFAULT 0,
    adj_in        BIGINT NOT NULL DEFAULT 0,   -- adjustments booked INTO this day
    closed        BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (store_id, business_date)
);

-- A late event's effect, booked into an open day and linked to the closed original day.
CREATE TABLE IF NOT EXISTS adjustments (
    store_id        TEXT NOT NULL,
    source_event_id TEXT NOT NULL,   -- the sale / return / void that caused it
    kind            TEXT NOT NULL,   -- sale | return | void
    booked_date     DATE NOT NULL,
    original_date   DATE NOT NULL,
    amount          BIGINT NOT NULL,
    PRIMARY KEY (source_event_id, kind)
);

CREATE TABLE IF NOT EXISTS giftcards (
    card_id   TEXT PRIMARY KEY,
    issued    BIGINT NOT NULL DEFAULT 0,
    balance   BIGINT NOT NULL,
    overspend_limit BIGINT NOT NULL,
    flagged   BOOLEAN NOT NULL DEFAULT false,
    overspend BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS giftcard_flags (
    event_id  TEXT PRIMARY KEY,
    card_id   TEXT NOT NULL,
    store_id  TEXT,
    balance_after BIGINT NOT NULL,
    reason    TEXT NOT NULL
);

-- PN-counter: one row per (account, store); balance = sum(earned) - sum(burned).
CREATE TABLE IF NOT EXISTS loyalty_counters (
    account_id TEXT NOT NULL,
    store_id   TEXT NOT NULL,
    earned     BIGINT NOT NULL DEFAULT 0,
    burned     BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, store_id)
);

-- Materialised sum, used as a row lock so concurrent stores see each other's burns.
CREATE TABLE IF NOT EXISTS loyalty_accounts (
    account_id TEXT PRIMARY KEY,
    balance    BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS loyalty_flags (
    event_id      TEXT PRIMARY KEY,
    account_id    TEXT NOT NULL,
    balance_after BIGINT NOT NULL,
    action        TEXT NOT NULL
);

-- Safety net: a closed day can never be modified.
CREATE OR REPLACE FUNCTION forbid_closed_day_update() RETURNS trigger AS $$
BEGIN
    IF OLD.closed THEN
        RAISE EXCEPTION 'store_day %/% is closed and immutable', OLD.store_id, OLD.business_date;
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS store_days_immutable ON store_days;
CREATE TRIGGER store_days_immutable BEFORE UPDATE OR DELETE ON store_days
    FOR EACH ROW EXECUTE FUNCTION forbid_closed_day_update();

INSERT INTO close_state (id, closed_through) VALUES (1, NULL) ON CONFLICT DO NOTHING;
INSERT INTO clock_override (id, fixed_now) VALUES (1, NULL) ON CONFLICT DO NOTHING;
