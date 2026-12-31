import json
import sqlite3
import zlib
from array import array
from contextlib import closing
from decimal import Decimal

import history_engine as he
import pytest
from czquant import Store
from czquant.accounting import replay
from runner import run

START = 1704067200  # 2024-01-01T00:00:00Z
BASE = "https://fixture.invalid/trade-api/v2"  # nothing here answers: a download attempt fails the test


def pack(rows):
    """PR 89's format: end, bid high, bid close, ask low, ask close, volume."""
    return zlib.compress(array("d", [x for row in rows for x in row]).tobytes())


def members(event="E"):
    return [{"ticker": f"{event}-{t}", "event_ticker": event, "open_time": "2023-12-01T00:00:00Z",
             "close_time": "2024-01-01T00:03:00Z", "created_time": "2023-12-01T00:00:00Z",
             "settlement_ts": "2024-01-01T00:04:00Z", "result": "yes" if t == "A" else "no",
             "settlement_value_dollars": "1" if t == "A" else "0", "status": "finalized", "market_type": "binary",
             "notional_value_dollars": "1", "settlement_timer_seconds": 0, "settlement_bounds_type": "default",
             "strike_type": "less" if t == "A" else "greater", "cap_strike": 10, "floor_strike": 10,
             "expected_expiration_time": "2024-01-31T00:00:00Z"} for t in ("A", "B")]


def database(tmp_path, *, quotes=None, extra=()):
    path = tmp_path / "history.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE facts(name TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE events(ticker TEXT PRIMARY KEY, series TEXT, data TEXT);
        CREATE TABLE hours(market TEXT PRIMARY KEY, candles BLOB);
        CREATE TABLE minutes(market TEXT, start INTEGER, stop INTEGER, candles BLOB, PRIMARY KEY(market, start));
    """)
    db.execute("INSERT INTO facts VALUES('series', ?)",
               (json.dumps({"S": {"ticker": "S", "fee_type": "quadratic", "fee_multiplier": 1}}),))
    quotes = quotes or {"E-A": [(0.44, 0.45), (0.44, 0.45)], "E-B": [(0.44, 0.45), (0.44, 0.45)]}
    events = {"E": members("E"), **dict(extra)}
    for name, ms in events.items():
        db.execute("INSERT INTO events VALUES(?,?,?)", (name, "S", json.dumps(
            {"event_ticker": name, "series_ticker": "S", "title": "Range", "category": "Economics",
             "mutually_exclusive": True, "markets": ms})))
    for ticker, rows in quotes.items():
        candles = [(START + 60 * (i + 1), bid, bid, ask, ask, 0.0) for i, (bid, ask) in enumerate(rows)]
        db.execute("INSERT INTO minutes VALUES(?,?,?,?)", (ticker, START, START + 3600, pack(candles)))
    db.commit()
    db.close()
    return path


def trial(tmp_path, capital=1000, latency=20, settings=None):
    config = {"market": {"source": "historical_api", "venue": "kalshi", "start": "2024-01-01T00:00:00Z",
                        "stop": "2024-01-01T00:05:00Z", "assumptions": he.ASSUMPTIONS | {"depth_per_side": 10}},
              "broker": {"mode": "paper", "capital": capital, "latency_ms": latency, "output": "trial"},
              "strategy": settings or {"risk_free": 0, "cooldown": 1, "max_event_frac": 1, "reserve_frac": 0,
                                       "min_gap_age": 0.2, "order_rps": 0}}
    path = tmp_path / "trial.yaml"
    path.write_text(json.dumps(config))
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("KALSHI_API_BASE_URL", BASE)
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path / "runs"))
    return tmp_path


def test_pinned_history_trades_and_settles_like_the_api_download(env):
    """The fixture of PR 90's runner test, from PR 89's database: the same fills, fees and cash."""
    he.pin(database(env), env / "runs", "2024-01-01T00:00:00Z", "2024-01-01T00:05:00Z")
    with closing(Store(run(trial(env)))) as store:
        events = store.events()
    fills = [e for e in events if e["type"] == "execution"]
    assert len(fills) == 4
    assert {e["effective_at"] for e in fills} == {"2024-01-01T00:01:00.220000+00:00",
                                                  "2024-01-01T00:02:00.220000+00:00"}
    state = replay(events)
    assert not state.lots
    assert state.cash == Decimal("1001.28")
    config = next(e["data"]["config"] for e in events if e["type"] == "run")
    assert config["execution"]["execution_model"] == "historical-candles-v1"
    assert config["execution"]["coverage"]["assumed_current_fee_series"] == ["S"]


def test_missing_sides_are_missing_quotes_not_prices(env):
    db = sqlite3.connect(database(env, quotes={"E-A": [(0.0, 0.45)], "E-B": [(0.44, 1.0)]}))
    data = he.build(db, START, START + 300, None)
    assert data["candles"]["E-A"][0]["yes_bid"]["close_dollars"] is None
    assert data["candles"]["E-A"][0]["yes_ask"]["close_dollars"] == "0.4500"
    assert data["candles"]["E-B"][0]["yes_ask"]["close_dollars"] is None


def test_only_events_with_candles_in_the_window_are_kept(env):
    lone = [members("L")[0]]
    quiet = members("Q")
    db = sqlite3.connect(database(env, extra={"L": lone, "Q": quiet}))
    data = he.build(db, START, START + 300, None)
    assert [e["event_ticker"] for e in data["events"]] == ["E"]
    assert data["coverage"]["excluded"] == {"L": "incomplete_membership"}
    assert sorted(data["candles"]) == ["E-A", "E-B"]
    with pytest.raises(ValueError, match="no downloaded event"):
        he.build(db, START, START + 300, ["Q"])


def test_candles_outside_the_window_are_dropped(env):
    db = sqlite3.connect(database(env))
    data = he.build(db, START, START + 90, None)
    assert [c["end_period_ts"] for c in data["candles"]["E-A"]] == [START + 60]


def test_pin_keeps_an_existing_input(env):
    path = database(env)
    first = he.pin(path, env / "runs", "2024-01-01T00:00:00Z", "2024-01-01T00:05:00Z")
    before = first.read_text()
    path.unlink()  # a second pin must not need the database
    assert he.pin(path, env / "runs", "2024-01-01T00:00:00Z", "2024-01-01T00:05:00Z") == first
    assert first.read_text() == before


def test_there_are_570_combinations_and_each_is_a_valid_trial():
    combos = list(he.combinations())
    assert len(combos) == 570
    assert len({he.name(100, c) for c in combos}) == 570
    config = he.config("2024-01-01T00:00:00Z", "2024-01-01T00:05:00Z", 100, combos[0], "out", None)
    assert config["strategy"]["min_gap_age"] == 0.05
    assert "min_apr" not in config["strategy"]  # None means unset
    assert config["broker"]["latency_ms"] == he.LIVE_LATENCY_MS


def test_grid_runs_each_combination_through_the_runner_and_resumes(env):
    he.pin(database(env), env / "runs", "2024-01-01T00:00:00Z", "2024-01-01T00:05:00Z")
    combos = [c for c in he.combinations() if c["reserve_frac"] == 0 and c["min_net"] == 0.05][:2]
    out = env / "grid"
    results = he.grid(env / "runs", out, "2024-01-01T00:00:00Z", "2024-01-01T00:05:00Z", 1000, 1, combos=combos)
    assert sorted(s for _, s in results) == ["done", "done"]
    assert len(list(out.glob("*.done"))) == 2
    again = he.grid(env / "runs", out, "2024-01-01T00:00:00Z", "2024-01-01T00:05:00Z", 1000, 1, combos=combos)
    assert sorted(s for _, s in again) == ["kept", "kept"]
