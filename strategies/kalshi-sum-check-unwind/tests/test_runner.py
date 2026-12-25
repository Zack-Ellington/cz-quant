import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from czquant import Store
from czquant.accounting import replay
from czquant.kalshi import Kalshi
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


def config(tmp_path, rows, capital=100, mode="paper", **settings):
    path = tmp_path / f"{capital}.yaml"
    (tmp_path / "event.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    path.write_text(json.dumps({"market": {"source": "replay", "dataset": "event.jsonl"},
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
