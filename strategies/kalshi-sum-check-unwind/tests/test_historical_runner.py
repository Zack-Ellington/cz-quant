import json
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from czquant import Store
from czquant.accounting import replay
from czquant.kalshi_historical import digest
from runner import run

START = 1704067200
POLICY = {"depth_per_side": 10, "quote_max_age_seconds": 60, "replenish": "each_candle"}


def setup(tmp_path, monkeypatch, *, stop=300, age: float = 60, latency=20, missing=False):
    base = "https://fixture.invalid/trade-api/v2"
    monkeypatch.setenv("KALSHI_API_BASE_URL", base)
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path / "cache"))
    members = [{"ticker": t, "event_ticker": "E", "open_time": "2023-12-01T00:00:00Z",
                "close_time": "2024-01-01T00:03:00Z", "settlement_ts": "2024-01-01T00:04:00Z",
                "result": "yes" if t == "A" else "no", "settlement_value_dollars": "1" if t == "A" else "0",
                "status": "settled", "strike_type": "less" if t == "A" else "greater", "cap_strike": 10,
                "floor_strike": 10, "market_type": "binary", "notional_value_dollars": "1",
                "settlement_bounds_type": "default", "settlement_timer_seconds": 0,
                "expected_expiration_time": "2024-01-31T00:00:00Z"} for t in ("A", "B")]
    candles = [{"end_period_ts": START + n, "yes_bid": {"close": "0.44"},
                "yes_ask": {"close": "0.45"}} for n in (60, 120)]
    request = {"version": 1, "base": base, "start": float(START), "stop": float(START + stop), "events": None}
    data = {**request, "coverage": {}, "events": [{"event_ticker": "E", "series_ticker": "S", "title": "Range",
             "mutually_exclusive": True, "markets": members}],
            "fees": {"S": {"current": {"fee_type": "quadratic", "fee_multiplier": 1}, "changes": []}},
            "candles": {"A": candles, "B": candles[:1] if missing else candles}}
    pin = tmp_path / "cache" / "historical-api" / digest(request) / "input.json"
    pin.parent.mkdir(parents=True)
    pin.write_text(json.dumps({"data": data, "sha256": digest(data)}))
    config = {"market": {"source": "historical_api", "venue": "kalshi", "start": "2024-01-01T00:00:00Z",
                        "stop": datetime.fromtimestamp(START + stop, UTC).isoformat(),
                        "assumptions": {**POLICY, "quote_max_age_seconds": age}},
              "broker": {"mode": "paper", "capital": 1000, "latency_ms": latency, "output": "trial"},
              "strategy": {"risk_free": 0, "cooldown": 1, "max_event_frac": 1, "reserve_frac": 0,
                           "min_gap_age": 0.2, "order_rps": 0}}
    path = tmp_path / "trial.yaml"
    path.write_text(json.dumps(config))
    return path


def facts(path):
    with closing(Store(run(path))) as store:
        return store.events()


def test_same_prices_replenish_once_per_candle_and_settle_on_time(tmp_path, monkeypatch):
    events = facts(setup(tmp_path, monkeypatch))
    fills = [e for e in events if e["type"] == "execution"]
    assert len(fills) == 4
    assert {e["effective_at"] for e in fills} == {"2024-01-01T00:01:00.220000+00:00", "2024-01-01T00:02:00.220000+00:00"}
    assert all(float(e["data"]["quantity"]) == 10 for e in fills)
    state = replay(events)
    assert not state.lots
    assert state.cash == Decimal("1001.28")
    config = next(e["data"]["config"] for e in events if e["type"] == "run")
    assert config["execution"]["assumptions"] == POLICY
    assert config["execution"]["execution_model"] == "historical-candles-v1"


def test_expiry_during_latency_prevents_fills(tmp_path, monkeypatch):
    events = facts(setup(tmp_path, monkeypatch, age=0.21, latency=20))
    assert not any(e["type"] == "execution" for e in events)


def test_missing_leg_does_not_replenish(tmp_path, monkeypatch):
    events = facts(setup(tmp_path, monkeypatch, missing=True))
    assert len([e for e in events if e["type"] == "execution"]) == 2


def test_cutoff_retains_positions_and_closing_marks(tmp_path, monkeypatch):
    events = facts(setup(tmp_path, monkeypatch, stop=150))
    assert replay(events).lots
    marks = [e for e in events if e["type"] == "market" and e["data"].get("source") == "trial_close"]
    assert len(marks) == 2
    assert all(e["data"]["received"] == START + 120 for e in marks)


@pytest.mark.parametrize("field,value", [("depth_per_side", -1), ("quote_max_age_seconds", False),
                                        ("replenish", "never")])
def test_invalid_assumptions_create_no_ledger(tmp_path, monkeypatch, field, value):
    path = setup(tmp_path, monkeypatch)
    config = json.loads(path.read_text())
    config["market"]["assumptions"][field] = value
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError):
        run(path)
    assert not (tmp_path / "trial").exists()


def test_one_leg_expires_at_arrival_and_unwinds_against_opposite_side(tmp_path, monkeypatch):
    path = setup(tmp_path, monkeypatch, age=60.21)
    pin = next((tmp_path / "cache").rglob("input.json"))
    saved = json.loads(pin.read_text())
    payload = saved["data"]
    payload["candles"]["B"] = [{**payload["candles"]["B"][0], "end_period_ts": START}]
    pin.write_text(json.dumps({"data": payload, "sha256": digest(payload)}))
    events = facts(path)
    fills = [e for e in events if e["type"] == "execution"]
    assert len(fills) == 2
    assert any(e["data"].get("kind") == "basket_unwind" and e["data"]["complete"] for e in events)
    state = replay(events)
    assert not state.lots and state.cash == Decimal("999.54")


def test_same_observations_match_recorded_replay_economics(tmp_path, monkeypatch):
    from czquant.kalshi_archive import Archive
    from czquant.kalshi_historical import observations

    path = setup(tmp_path, monkeypatch)
    pin = next((tmp_path / "cache").rglob("input.json"))
    saved = json.loads(pin.read_text())
    payload = saved["data"]
    for rows in payload["candles"].values():
        rows.pop()
    pin.write_text(json.dumps({"data": payload, "sha256": digest(payload)}))
    historical = replay(facts(path))
    archive = tmp_path / "recording"
    with Archive(archive, environment="fixture", interval_ms=60000, chunk_seconds=3600,
                 min_free_bytes=0, max_bytes=1000000) as writer:
        for row in observations(payload, POLICY):
            writer.write(row)
    config = json.loads(path.read_text())
    config["market"] = {"source": "replay", "venue": "kalshi", "dataset": "recording",
                        "start": config["market"]["start"], "stop": config["market"]["stop"]}
    config["broker"]["output"] = "recorded"
    path.write_text(json.dumps(config))
    recorded = replay(facts(path))
    assert historical.cash == recorded.cash == Decimal("1000.64")
    assert historical.fees == recorded.fees and historical.fills == recorded.fills
    assert not historical.lots and not recorded.lots
