import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from czquant import Store
from czquant.accounting import replay
from czquant.kalshi import Kalshi
from czquant.kalshi_market import KalshiDepth
from czquant.kalshi_tape import Tape
from runner import run

START = 1704067200.0


def poll(seconds, *, miss=False, final=False, gap=True):
    at = START + seconds
    members = {}
    for t in ("A", "B"):
        ask = "0.70" if (miss and t == "B") or not gap else "0.48"
        m = {"ticker": t, "event_ticker": "E", "status": "active", "strike_type": "less" if t == "A" else "greater",
             "cap_strike": 10, "floor_strike": 10, "expected_expiration_time": "2024-01-31T00:00:00Z",
             "yes_bid_dollars": "0.47", "yes_ask_dollars": ask}
        if final:
            m.update(status="finalized", settlement_value_dollars="1" if t == "A" else "0")
        b = {"yes_dollars": [["0.47", "500"]], "no_dollars": [[str(1 - Decimal(ask)), "500"]]}
        members[t] = {"received": at, "market": m, "book": {"orderbook_fp": b}}
    return {"at": at, "v": 1, "event": {"event_ticker": "E", "series_ticker": "S", "mutually_exclusive": True},
            "series": {"ticker": "S", "fee_multiplier": 1}, "markets": members}


def config(tmp_path, rows, capital=100, mode="paper", *, clock=None, window=None, **settings):
    path = tmp_path / f"{capital}.yaml"
    policy = "websocket" if rows and "stream" in rows[0] else "rest"
    tape = tmp_path / "event.jsonl"
    if rows and not tape.exists():
        with Tape(tape, event="E", environment="production", policy=policy, clock=clock or {}, min_free_bytes=0) as data:
            for row in rows:
                data.write(row)
    path.write_text(json.dumps({"market": {"source": "replay", "dataset": "event.jsonl", **(window or {})},
                               "broker": {"capital": capital, "mode": mode, "latency_ms": 20, "output": str(capital)},
                               "strategy": settings}))
    return path


def events(path):
    ledger = Store(run(path))
    try:
        return ledger.events("trial")
    finally:
        ledger.close()


def test_two_allocations_and_market_time(tmp_path, monkeypatch):
    monkeypatch.setattr(Kalshi, "__init__", lambda *args, **kwargs: pytest.fail("offline trials cannot open clients"))
    rows = [poll(0), poll(1), poll(2, final=True)]
    for capital, size in [(100, 20), (1000, 198)]:
        path = config(tmp_path, rows, capital)
        facts = events(path)
        orders = [e for e in facts if e["type"] == "order" and e["data"]["status"] == "intent"]
        assert len(orders) == 2
        assert int(orders[0]["data"]["order"]["count"]) == size
        assert datetime.fromisoformat(orders[0]["effective_at"]) == datetime(2024, 1, 1, 0, 0, 0, 50000, UTC)
        fills = [e for e in facts if e["type"] == "execution"]
        assert len(fills) == 2
        assert fills[0]["effective_at"] == "2024-01-01T00:00:00.070000+00:00"
        state = replay(facts)
        assert not state.lots and state.reserved == 0 and state.cash > capital
        assert state.cash - capital == Decimal("0.04") * size - state.fees
        assert facts[-1]["data"] == {"kind": "trial_complete", "samples": 3}
        with pytest.raises(FileExistsError):
            run(path)


def test_arrival_after_leg_disappears_unwinds(tmp_path):
    facts = events(config(tmp_path, [poll(0), poll(0.06, miss=True), poll(1, final=True)]))
    state = replay(facts)
    assert not state.lots and state.cash < 100
    assert any(e["data"].get("kind") == "basket_unwind" and e["data"]["complete"] for e in facts)
    assert [e["effective_at"][-12:] for e in facts if e["type"] == "execution"] == ["070000+00:00", "090000+00:00"]


def test_gap_closes_before_timer_or_appears_too_late(tmp_path):
    facts = events(config(tmp_path, [poll(0), poll(0.04, gap=False), poll(1), poll(1.06)]))
    assert not any(e["type"] == "order" for e in facts)
    assert any(e["data"].get("reason") == "outside_capture" for e in facts)


def test_truncated_repair_cannot_complete(tmp_path):
    with pytest.raises(EOFError):
        run(config(tmp_path, [poll(0), poll(0.06, miss=True), poll(0.08, miss=True)]))
    store = Store(tmp_path / "100")
    try:
        assert not any(e["data"].get("kind") == "trial_complete" for e in store.events())
    finally:
        store.close()


@pytest.mark.parametrize("kwargs", [{"mode": "live"}, {"capital": -100}, {"max_sets": 1.5},
                                    {"max_event_frac": 1.1}, {"unknown": 1}, {"min_net": float("nan")}])
def test_invalid_run_creates_no_pool(tmp_path, kwargs):
    with pytest.raises(ValueError):
        run(config(tmp_path, [], **kwargs))
    assert not list(tmp_path.glob("*/accounting.sqlite3"))


def cancellation(receipt_ms, changed_ms=60):
    initial = poll(0)
    stamp = int(START * 1000)
    initial.update(stream={"sid": 1, "seq": 2, "sent_ms": stamp})
    frame = {"type": "orderbook_delta", "seq": 3, "sid": 1, "sending_ts_ms": stamp + changed_ms + 1,
             "msg": {"market_ticker": "B", "side": "no", "price_dollars": "0.5200", "delta_fp": "-500",
                     "ts_ms": stamp + changed_ms}}
    depth = KalshiDepth.restore(initial)
    depth.apply(frame)
    witness = {"type": "orderbook_delta", "seq": 4, "sid": 1, "sending_ts_ms": stamp + 801,
               "msg": {"market_ticker": "A", "side": "yes", "price_dollars": "0.4700", "delta_fp": "1",
                       "ts_ms": stamp + 800}}
    depth.apply(witness)
    final = poll(1, final=True)
    done = depth.poll({**final["event"], "markets": [x["market"] for x in final["markets"].values()]},
                      final["series"], START + 1)
    return [initial, {"v": 1, "at": START + receipt_ms / 1000, "frame": frame},
            {"v": 1, "at": START + 0.9, "frame": witness}, done]


@pytest.mark.parametrize("receipt", [65, 100])
def test_exchange_cancellation_before_arrival_misses_even_when_receipt_is_late(tmp_path, receipt):
    facts = events(config(tmp_path, cancellation(receipt), clock={"offset_ms": 0, "uncertainty_ms": 1}))
    entries = [e for e in facts if e["type"] == "order" and e["data"]["status"] == "intent"]
    assert [e["data"]["order"]["ticker"] for e in entries] == ["A", "B", "A"]
    assert entries[0]["effective_at"] == "2024-01-01T00:00:00.050000+00:00"
    assert replay(facts).cash == Decimal("99.10")
    assert any(e["data"].get("kind") == "basket_unwind" for e in facts)


def test_future_cancellation_after_arrival_cannot_prevent_the_fill(tmp_path):
    facts = events(config(tmp_path, cancellation(100, 80), clock={"offset_ms": 0, "uncertainty_ms": 1}))
    assert replay(facts).cash == Decimal("100.10")
    assert not any(e["data"].get("kind") == "basket_unwind" for e in facts)


@pytest.mark.parametrize("clock,why", [
    ({}, "measured clock offset"),
    ({"offset_ms": 0, "uncertainty_ms": 10}, "overlaps"),
    ({"offset_ms": 50, "uncertainty_ms": 1}, "after local receipt"),
    ({"offset_ms": 0, "uncertainty_ms": -1}, "negative clock uncertainty"),
])
def test_missing_uncertain_and_future_clock_fail_closed(tmp_path, clock, why):
    with pytest.raises(ValueError, match=why):
        events(config(tmp_path, cancellation(100), clock=clock))


def test_window_uses_prior_observation_and_stops_before_final_payout(tmp_path):
    rows = [poll(0), poll(1), poll(2, final=True)]
    bounds = {"start": "2024-01-01T00:00:00.2Z", "stop": "2024-01-01T00:00:02Z"}
    facts = events(config(tmp_path, rows, window=bounds))
    assert facts[0]["effective_at"] == "2024-01-01T00:00:00.200000+00:00"
    assert facts[-1]["effective_at"] == "2024-01-01T00:00:02.000000+00:00"
    assert replay(facts).lots and not replay(facts).settlements


def test_window_censors_order_arriving_exactly_at_stop(tmp_path):
    rows = [poll(0), poll(0.01), poll(1)]
    facts = events(config(tmp_path, rows, window={"stop": "2024-01-01T00:00:00.07Z"}))
    assert not any(e["type"] == "order" for e in facts)
    assert any(e["data"].get("reason") == "outside_capture" for e in facts)


def test_sealed_capture_required(tmp_path):
    path = config(tmp_path, [])
    (tmp_path / "event.jsonl").write_text("".join(json.dumps(poll(i)) + "\n" for i in range(2)))
    with pytest.raises(ValueError, match="manifest"):
        run(path)


@pytest.mark.parametrize("future", [True, False])
def test_frozen_prior_only_survival_gate(tmp_path, future):
    table = {"built_at": START + (1 if future else -1), "min_age": 0.05, "horizon": 0.15,
             "all": {"gaps": 100, "reached": 80, "survived": 1}, "series": {}}
    (tmp_path / "p.json").write_text(json.dumps(table))
    path = config(tmp_path, [poll(0), poll(0.5), poll(1, final=True)], survival_table="p.json", miss_loss_frac=0.024)
    if future:
        with pytest.raises(ValueError, match="predate"):
            run(path)
    else:
        facts = events(path)
        assert not any(e["type"] == "order" for e in facts)
        assert any(e["data"].get("reason") == "negative_after_misses" for e in facts)


def test_current_monitor_to_rotated_capture_and_replay(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from czquant import kalshi_market
    from czquant.kalshi_market import KalshiMarket
    from czquant.monitor import market_pass

    rows = iter([poll(0), poll(1), poll(2, final=True)])
    row: dict = {"at": START}
    api = object.__new__(Kalshi)

    def read(path, params=None):
        if path == "/events/E":
            row.update(next(rows))
            return {"event": {**row["event"], "markets": [m["market"] for m in row["markets"].values()]}}
        if path == "/series/S":
            return {"series": row["series"]}
        assert path == "/markets/orderbooks" and params is not None
        return {"orderbooks": [{"ticker": t, **row["markets"][t]["book"]} for t in params["tickers"]]}

    monkeypatch.setattr(api, "get", read)
    monkeypatch.setattr(kalshi_market, "time", SimpleNamespace(time=lambda: row["at"]))
    current = KalshiMarket.current("E", api=api)
    store = Store(tmp_path / "monitor")
    with Tape(tmp_path / "depth", event="E", environment="production", policy="rest",
              clock={}, chunk_seconds=0.5, min_free_bytes=0) as tape:
        for _ in range(3):
            assert current.advance()
            assert market_pass(store, current)["status"] == "healthy"
            tape.write(current.observation())
    store.close()
    path = config(tmp_path, [])
    document = json.loads(path.read_text())
    document["market"]["dataset"] = "depth"
    path.write_text(json.dumps(document))
    facts = events(path)
    assert replay(facts).cash == Decimal("100.10")
    assert next(e["data"]["config"]["strategy"]["execution_model"] for e in facts if e["type"] == "run") == "sampled-rest-v1"


def test_reconcile_retries_only_after_grace_and_releases_cash(tmp_path):
    miss = poll(0.06, miss=True)
    miss["markets"]["A"]["book"]["orderbook_fp"]["yes_dollars"] = []
    rows = [poll(0), miss, poll(0.5, miss=True), poll(2, final=True)]
    facts = events(config(tmp_path, rows, unwind_attempts=1, reconcile_every=0.25, reconcile_after=0.5))
    reconciled = [e for e in facts if e["data"].get("kind") == "basket_reconcile"]
    assert len(reconciled) == 1 and reconciled[0]["data"]["sold"] == "20"
    assert reconciled[0]["effective_at"] == "2024-01-01T00:00:00.770000+00:00"
    state = replay(facts)
    assert not state.lots and not state.reserved and not state.settlements


def test_venue_time_cannot_influence_the_entry_decision(tmp_path):
    rows = cancellation(100, 30)
    facts = events(config(tmp_path, rows, clock={"offset_ms": 0, "uncertainty_ms": 1}))
    assert sum(e["type"] == "order" and e["data"]["status"] == "intent" for e in facts) == 3
    assert replay(facts).cash == Decimal("99.10")


def test_corrected_exchange_timestamp_changes_arrival_ordering(tmp_path):
    facts = events(config(tmp_path, cancellation(100, 80), clock={"offset_ms": -20, "uncertainty_ms": 1}))
    assert replay(facts).cash == Decimal("99.10")


def test_capture_requires_exchange_coverage_beyond_arrival(tmp_path):
    path = config(tmp_path, cancellation(100)[:2], clock={"offset_ms": 0, "uncertainty_ms": 1})
    with pytest.raises(EOFError, match="does not cover"):
        run(path)
    ledger = Store(tmp_path / "100")
    assert not any(e["data"].get("kind") == "trial_complete" for e in ledger.events())
    ledger.close()


def test_send_inside_clock_error_uses_conservative_lag(tmp_path):
    facts = events(config(tmp_path, cancellation(100), clock={"offset_ms": 2, "uncertainty_ms": 4},
                          max_feed_lag=0.051))
    assert any(e["data"].get("reason") == "stale_prices" for e in facts)
    assert not any(e["type"] == "order" for e in facts)
