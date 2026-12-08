"""HTTP layer: validation, idempotent replays over HTTP, decline reasons, ops endpoints."""

SALE = {"event_id": "h-1", "type": "sale", "store_id": "S1", "occurred_at": "2026-12-07T12:00:00+05:30",
        "amount": 1250}


def test_batch_replay_over_http_is_idempotent(client):
    body = {"batch_id": "hb-1", "terminal_id": "S1-T1", "events": [SALE]}
    first = client.post("/events/batch", json=body).json()
    again = client.post("/events/batch", json=body).json()
    assert first == {"batch_id": "hb-1", "accepted": 1, "duplicates": 0}
    assert again["accepted"] == 0 and again["duplicates"] == 1
    day = client.get("/stores/S1/days/2026-12-07").json()
    assert day["net"] == 1250 and day["adjustments"] == []
    assert client.get("/totals").json()["consistent"]


def test_invalid_events_are_rejected_before_touching_the_ledger(client):
    bad = [
        {**SALE, "amount": None},                                  # sale without amount
        {**SALE, "amount": -5},                                    # negative money
        {**SALE, "occurred_at": "2026-12-07T12:00:00"},            # no timezone -> ambiguous business day
        {**SALE, "type": "return"},                                # return without sale_id
        {**SALE, "type": "teleport"},                              # unknown type
        {**SALE, "type": "giftcard_redeem", "card_id": "G", "mode": "online"},  # online must use the API
    ]
    for i, ev in enumerate(bad):
        r = client.post("/events/batch", json={"batch_id": f"bad-{i}", "events": [ev]})
        assert r.status_code == 422, ev
    assert client.get("/totals").json()["events_in_log"] == 0


def test_declines_are_409_with_a_reason(client):
    client.post("/giftcards", json={"card_id": "G9", "amount": 1000, "overspend_limit": 0})
    r = client.post("/giftcards/G9/redeem", json={"amount": 5000}, headers={"Idempotency-Key": "x1"})
    assert r.status_code == 409 and r.json()["reason"] == "insufficient_balance"
    r = client.post("/giftcards/G9/lease", json={"store_id": "S1", "amount": 1500})
    assert r.status_code == 409 and r.json()["reason"] == "lease_exceeds_overspend_bound"
    r = client.post("/giftcards/NOPE/redeem", json={"amount": 1}, headers={"Idempotency-Key": "x2"})
    assert r.status_code == 409 and r.json()["reason"] == "unknown_card"


def test_online_redeem_requires_idempotency_key(client):
    client.post("/giftcards", json={"card_id": "G8", "amount": 1000})
    assert client.post("/giftcards/G8/redeem", json={"amount": 100}).status_code == 422


def test_ops_endpoints(client):
    r = client.get("/health")
    assert r.status_code == 200 and "X-Replica" in r.headers
    client.post("/events/batch", json={"batch_id": "m-1", "events": [SALE]})
    metrics = client.get("/metrics").text
    assert "ledger_events_in_log 1" in metrics and "ledger_parked_events 0" in metrics
    assert client.get("/stores/S1/days/2030-01-01").status_code == 404
