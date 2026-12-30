"""Rolling up/down windows: pairing checks and starting beside earlier, unpaid windows."""
import pytest
from czquant import Store
from rolling import build, settling, window_pair
from trader import Config, Engine

from tests.test_trader import EVENT, FakeKalshi, experiment
from tests.test_trader_us import FakeUSVenue

SPEC = {"kalshi_series": "KXBTC15M", "polymarket_series": "btc-updown-15m", "index": "BRTI", "stop_before_seconds": 120}


def kalshi_market(**kw):
    return {"ticker": "KXBTC15M-26NOV301330-30", "event_ticker": "KXBTC15M-26NOV301330",
            "open_time": "2026-11-30T18:15:00Z", "close_time": "2026-11-30T18:30:00Z",
            "strike_type": "greater_or_equal", "floor_strike": 58508.63,
            "rules_primary": "If the simple average of the sixty seconds of CF Benchmarks' BRTI ... resolves to Yes.", **kw}


def us_market(**terms):
    return {"slug": "cpc-btc-updown-15m-2026-11-30-1815z", "status": "MARKET_STATUS_OPEN",
            "description": "settle to Up if the Bitcoin price ... is greater than or equal to the price at 1:15PM ET",
            "assetPriceTerms": {"marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN", "indexSymbol": "BRTI",
                                "windowStart": "2026-11-30T18:15:00Z", "windowEnd": "2026-11-30T18:30:00Z",
                                "priceToBeat": {"value": "58508.63", "currency": "USD"}, **terms}}


def test_a_window_pairs_up_with_yes_and_down_with_no():
    pair, reason = window_pair(kalshi_market(), us_market(), SPEC)
    assert pair is not None
    assert reason == "ok"
    assert [(o["kalshi_side"], o["polymarket_side"]) for o in pair["outcomes"]] == [("YES", "YES"), ("NO", "NO")]
    assert pair["resolves_at"] == "2026-11-30T18:30:00+00:00"
    assert pair["polymarket_market"] == "cpc-btc-updown-15m-2026-11-30-1815z"


@pytest.mark.parametrize("kalshi, terms, reason", [
    ({"floor_strike": 58500}, {}, "start_price_differs"),
    ({}, {"priceToBeat": None}, "start_price_pending"),
    ({}, {"windowEnd": "2026-11-30T18:45:00Z"}, "window_differs"),
    ({}, {"indexSymbol": "CHAINLINK"}, "polymarket_index_differs"),
    ({"strike_type": "greater"}, {}, "kalshi_not_up_or_equal"),
])
def test_a_window_is_refused_unless_both_venues_ask_the_same_question(kalshi, terms, reason):
    assert window_pair(kalshi_market(**kalshi), us_market(**terms), SPEC) == (None, reason)


def hold(store, pool, market, side):
    store.append("transaction", {"reason": "fill", "cash_delta": "-.5", "fee": "0", "context": {"trade_id": "t0"},
                                 "legs": [{"market": market, "side": side, "quantity_delta": "1", "price": ".5"}]}, pool)


def test_a_new_window_starts_beside_an_earlier_one_awaiting_payout(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path))
    store = Store(tmp_path)
    store.create_pool("pm:kalshi", "kalshi", "10")
    store.create_pool("pm:polymarket_us", "polymarket_us", "10")
    hold(store, "pm:kalshi", "KXBTC15M-26NOV301315-15", "yes")
    hold(store, "pm:polymarket_us", "PMUS:cpc-btc-updown-15m-2026-11-30-1800z", "no")
    pair, _ = window_pair(kalshi_market(), us_market(), SPEC)
    assert pair is not None
    pools = {"kalshi": "pm:kalshi", "polymarket_us": "pm:polymarket_us"}
    prior = settling(store, pools, pair, SPEC)
    assert prior == ("KXBTC15M-26NOV301315-15", "PMUS:cpc-btc-updown-15m-2026-11-30-1800z")
    store.close()
    exp = experiment("polymarket_us", kalshi_pool="pm:kalshi", poly_pool="pm:polymarket_us")
    Engine(Config(experiment=exp, settling_markets=prior), FakeKalshi(), None, "test", us=FakeUSVenue())
    with pytest.raises(ValueError, match="incompatible existing holdings"):
        Engine(Config(experiment=exp), FakeKalshi(), None, "test", us=FakeUSVenue())


def test_holdings_outside_the_series_are_not_treated_as_settling(tmp_path):
    store = Store(tmp_path)
    store.create_pool("k", "kalshi", "10")
    store.create_pool("p", "polymarket_us", "10")
    hold(store, "k", EVENT + "-BOS", "yes")
    pair, _ = window_pair(kalshi_market(), us_market(), SPEC)
    assert pair is not None
    assert settling(store, {"kalshi": "k", "polymarket_us": "p"}, pair, SPEC) == ()
    store.close()


def test_a_window_run_ends_before_the_close(monkeypatch):
    from datetime import datetime

    import rolling
    pair, _ = window_pair(kalshi_market(), us_market(), SPEC)
    assert pair is not None
    closes = datetime.fromisoformat(pair["resolves_at"])
    monkeypatch.setattr(rolling.time, "time", lambda: closes.timestamp() - 600)
    data = {"id": "btc", "portfolio": {"kalshi": "k", "polymarket_us": "p"}, "mode": "paper",
            "rolling": SPEC, "parameters": {"max_total_dollars": 20}}
    cfg = build(data, pair, closes, ())
    assert cfg.duration_minutes == pytest.approx(8)
    assert cfg.max_total_dollars == 20 and cfg.experiment.pair.outcomes[1].kalshi_side == "NO"


def test_the_cutoff_is_measured_from_now_not_from_when_the_run_was_prepared(monkeypatch):
    from datetime import datetime

    import rolling
    closes = datetime.fromisoformat("2026-11-30T18:30:00+00:00")
    monkeypatch.setattr(rolling.time, "time", lambda: closes.timestamp() - 100)
    assert rolling.remaining_minutes(closes, SPEC) < 0  # inside the last two minutes: do not run


def test_a_run_length_ends_the_window_run_on_time_and_starts_no_new_window(tmp_path, monkeypatch):
    import json
    from datetime import datetime

    import rolling
    pair, _ = window_pair(kalshi_market(), us_market(), SPEC)
    assert pair is not None
    closes = datetime.fromisoformat(pair["resolves_at"])
    clock = [closes.timestamp() - 600]  # ten minutes before close, eight before the cutoff
    monkeypatch.setattr(rolling.time, "time", lambda: clock[0])
    monkeypatch.setattr(rolling.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path))
    monkeypatch.setattr(rolling, "current_window", lambda *a: (pair, "ok"))
    monkeypatch.setattr(rolling, "settling", lambda *a: ())
    runs = []

    class FakeEngine:
        def __init__(self, cfg):
            assert cfg.portfolio_id == "btc-group"
            assert cfg.experiment.portfolio == {"kalshi": "k", "polymarket_us": "p"}
            self.cfg, self.store = cfg, Store(tmp_path)

        def run(self):
            runs.append(self.cfg.duration_minutes)
            clock[0] += self.cfg.duration_minutes * 60

    monkeypatch.setattr(rolling, "Engine", FakeEngine)
    store = Store(tmp_path)
    store.create_pool("k", "kalshi", "10")
    store.create_pool("p", "polymarket_us", "10")
    store.create_portfolio("btc-group", ["p", "k"])
    store.close()
    config = tmp_path / "c.json"
    config.write_text(json.dumps({"id": "btc", "portfolio": "btc-group",
                                  "mode": "paper", "rolling": SPEC, "parameters": {}}))
    start = clock[0]
    rolling.main(["--config", str(config), "--minutes", "3"])
    assert runs == [pytest.approx(3)]
    assert clock[0] == pytest.approx(start + 180)  # stops at the limit, not at the window's close
