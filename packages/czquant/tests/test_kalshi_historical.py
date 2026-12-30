import json
from contextlib import closing
from copy import deepcopy

import pytest
from czquant import Broker, Store
from czquant.kalshi_historical import Download, assumptions, digest, replay
from czquant.paper import Paper

START = 1704067200
POLICY = {"depth_per_side": 10, "quote_max_age_seconds": 60, "replenish": "each_candle"}


def data():
    markets = [{"ticker": t, "event_ticker": "E", "open_time": "2023-12-01T00:00:00Z",
                "close_time": "2024-01-01T00:03:00Z", "settlement_ts": "2024-01-01T00:04:00Z",
                "result": "yes" if t == "A" else "no", "settlement_value_dollars": "1" if t == "A" else "0",
                "status": "settled", "updated_time": "2025-01-01T00:00:00Z",
                "yes_ask_dollars": "1", "yes_bid_dollars": "1"} for t in ("A", "B")]
    candles = [{"end_period_ts": START + n, "yes_bid": {"close": "0.40"},
                "yes_ask": {"close": "0.45"}} for n in (60, 120)]
    return {"start": START, "stop": START + 300, "base": "fixture", "coverage": {},
            "events": [{"event_ticker": "E", "series_ticker": "S", "mutually_exclusive": True, "markets": markets}],
            "fees": {"S": {"current": {"fee_type": "quadratic", "fee_multiplier": 1}, "changes": []}},
            "candles": {"A": deepcopy(candles), "B": deepcopy(candles)}}


def source(tmp_path, payload=None, policy=None):
    payload = payload or data()
    path = tmp_path / "input.json"
    path.write_text(json.dumps({"data": payload, "sha256": digest(payload)}))
    return replay(path, policy or POLICY)


def test_closes_expiry_lifecycle_and_no_future_result(tmp_path):
    market = source(tmp_path)
    assert market.advance()
    assert not market.snapshot(["A"])["A"].yes_asks
    assert "result" not in market.market("A")
    assert "settlement_ts" not in market.market("A")
    assert "updated_time" not in market.market("A")
    market.advance_to(START + 59.999)
    assert not market.snapshot(["A"])["A"].yes_asks
    market.advance_to(START + 60)
    assert market.snapshot(["A"])["A"].yes_asks == [(0.45, 10)]
    market.advance_to(START + 179.999)
    assert market.snapshot(["A"])["A"].yes_asks
    market.advance_to(START + 180)
    assert not market.book("A")
    assert market.market("A")["status"] == "inactive"
    market.advance_to(START + 239)
    assert "result" not in market.market("A")
    market.advance_to(START + 240)
    assert market.market("A")["settlement_value_dollars"] == "1"


def test_expiry_between_candles_and_unchanged_price_replenishment(tmp_path):
    market = source(tmp_path, policy={**POLICY, "quote_max_age_seconds": 15})
    market.advance()
    market.advance_to(START + 60)
    with closing(Store(tmp_path / "ledger", effective_time=market.now)) as store:
        store.create_pool("one", "kalshi", "100")
        store.create_pool("two", "kalshi", "100")
        venue = Paper(market, latency=0, fee_schedule=lambda _: market.series["S"])
        broker = Broker(store, "one", venue)
        other = Broker(store, "two", venue)
        order = {"ticker": "A", "side": "bid", "price": "0.45", "count": "7"}
        assert broker.submit(order)["filled"] == "7"
        assert broker.submit(order)["filled"] == "3.0"
        assert other.submit(order)["filled"] == "7"
        market.advance_to(START + 75)
        assert broker.submit(order)["filled"] == "0"
        market.advance_to(START + 120)
        venue.replenish(broker, ["A"])
        assert broker.submit(order)["filled"] == "7"
        assert other.submit(order)["filled"] == "3.0"
        sell = {"ticker": "A", "side": "ask", "price": "0.40", "count": "6", "reduce_only": True}
        assert broker.submit(sell)["filled"] == "6"
        assert broker.submit(sell)["filled"] == "4.0"
        assert broker.state().fees > 0


def test_missing_candle_does_not_refresh_other_leg(tmp_path):
    payload = data()
    payload["candles"]["B"].pop()
    market = source(tmp_path, payload)
    market.advance()
    market.advance_to(START + 120)
    assert market.snapshot(["A"])["A"].yes_asks
    assert not market.snapshot(["B"])["B"].yes_asks


@pytest.mark.parametrize("bad", [{}, {**POLICY, "depth_per_side": 0}, {**POLICY, "depth_per_side": True},
                                {**POLICY, "quote_max_age_seconds": float("inf")},
                                {**POLICY, "replenish": "always"}, {**POLICY, "extra": 1}])
def test_invalid_assumptions(bad):
    with pytest.raises(ValueError):
        assumptions(bad)


def test_corrupt_pin_and_future_fee_schedule(tmp_path):
    payload = data()
    path = tmp_path / "input.json"
    path.write_text(json.dumps({"data": payload, "sha256": "wrong"}))
    with pytest.raises(ValueError, match="checksum"):
        replay(path, POLICY)
    payload["fees"]["S"]["changes"] = [{"scheduled_ts": "2024-01-01T00:02:00Z", "fee_multiplier": 2}]
    with pytest.raises(ValueError, match="fee history"):
        source(tmp_path, payload).advance()


def test_download_pagination_and_cache(tmp_path):
    class Api:
        calls = 0

        def get(self, path, params=None):
            self.calls += 1
            params = params or {}
            return {"markets": [{"ticker": "B" if "cursor" in params else "A"}],
                    "cursor": "" if "cursor" in params else "next"}

    api = Api()
    download = Download(tmp_path, api)
    assert [r["ticker"] for r in download.pages("/markets", "markets")] == ["A", "B"]
    assert list(download.pages("/markets", "markets"))
    assert api.calls == 2


def test_fetch_routes_both_tiers_and_normalizes_live_prices(tmp_path, monkeypatch):
    from czquant import kalshi_historical

    payload = data()
    calls = []
    event = payload["events"][0]
    event["markets"][1]["settlement_ts"] = "2024-01-02T00:00:00Z"

    class Client:
        base = "https://fixture.invalid"

        def __init__(self, authenticated):
            assert authenticated is False
            self.http = self

        def close(self):
            pass

        def get(self, path, params=None):
            calls.append((path, params))
            if path == "/historical/cutoff":
                return {"market_settled_ts": "2024-01-01T12:00:00Z"}
            if path == "/events":
                return {"events": [event]}
            if path in ("/markets", "/historical/markets"):
                return {"markets": event["markets"][:1] if path.startswith("/historical") else event["markets"][1:]}
            if path == "/series/S":
                return {"series": payload["fees"]["S"]["current"]}
            if path == "/series/fee_changes":
                return {"series_fee_change_arr": []}
            if path.endswith("/candlesticks"):
                ticker = "A" if "/A/" in path else "B"
                rows = deepcopy(payload["candles"][ticker])
                if ticker == "B":
                    for c in rows:
                        for side in ("yes_bid", "yes_ask"):
                            c[side] = {"close_dollars": c[side]["close"]}
                return {"candlesticks": rows}
            pytest.fail(path)

    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path))
    monkeypatch.setattr(kalshi_historical, "Kalshi", Client)
    path, market = kalshi_historical.prepare("2024-01-01T00:00:00Z", "2024-01-01T00:05:00Z", POLICY)
    assert ("/historical/markets/A/candlesticks") in [p for p, _ in calls]
    assert ("/series/S/markets/B/candlesticks") in [p for p, _ in calls]
    market.advance()
    market.advance_to(START + 60)
    assert market.snapshot(["B"])["B"].yes_asks == [(0.45, 10)]
    n = len(calls)
    second, _ = kalshi_historical.prepare("2024-01-01T00:00:00Z", "2024-01-01T00:05:00Z",
                                         {**POLICY, "depth_per_side": 100})
    assert path == second and len(calls) == n


def test_late_listing_and_one_sided_quotes(tmp_path):
    payload = data()
    payload["events"][0]["markets"][1].update(created_time="2024-01-01T00:01:30Z", open_time="2024-01-01T00:01:30Z")
    payload["candles"]["B"] = [payload["candles"]["B"][-1]]
    payload["candles"]["B"][0]["yes_bid"] = {"close": None}
    market = source(tmp_path, payload)
    market.advance()
    assert len(market.events[0]["markets"]) == 1
    market.advance_to(START + 120)
    assert len(market.events[0]["markets"]) == 2
    assert not market.snapshot(["B"])["B"].yes_bids
    assert market.snapshot(["B"])["B"].yes_asks


def test_dated_fees_change_at_effective_time(tmp_path):
    payload = data()
    payload["fees"]["S"]["changes"] = [
        {"scheduled_ts": "2023-12-01T00:00:00Z", "fee_type": "quadratic", "fee_multiplier": 1},
        {"scheduled_ts": "2024-01-01T00:02:00Z", "fee_type": "quadratic", "fee_multiplier": 2},
    ]
    market = source(tmp_path, payload)
    market.advance()
    assert market.series["S"]["fee_multiplier"] == 1
    market.advance_to(START + 120)
    assert market.series["S"]["fee_multiplier"] == 2


def test_quote_expires_exactly_at_exclusive_cutoff(tmp_path):
    payload = data()
    payload["stop"] = START + 180
    market = source(tmp_path, payload)
    market.advance()
    market.advance_to(START + 180)
    assert market.market("A")["status"] == "active"
    assert not market.book("A")


def test_window_before_first_listing_can_start_empty(tmp_path):
    payload = data()
    for m in payload["events"][0]["markets"]:
        m.update(created_time="2024-01-01T00:01:00Z", open_time="2024-01-01T00:01:00Z")
    market = source(tmp_path, payload)
    assert market.advance() and not market.events
    market.advance_to(START + 60)
    assert market.snapshot(["A"])["A"].yes_asks


def test_future_fee_announcement_does_not_change_historical_fee_assumption(tmp_path):
    payload = data()
    payload["fees"]["S"].update(retrieved_at=START + 300, changes=[
        {"scheduled_ts": "2024-02-01T00:00:00Z", "fee_type": "quadratic", "fee_multiplier": 3}])
    market = source(tmp_path, payload)
    market.advance()
    assert market.series["S"]["fee_multiplier"] == 1
