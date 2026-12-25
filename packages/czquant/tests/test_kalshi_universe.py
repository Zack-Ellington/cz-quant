import sys
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from czquant import Broker, Store, cli
from czquant.kalshi_universe import KalshiUniverse
from czquant.monitor import record_trial_marks, universe_pass
from czquant.paper import Paper


def universe(start=None, stop=None):
    members = [{"event_ticker": "E", "ticker": t, "status": "active"} for t in "AB"]
    event = {"event_ticker": "E", "series_ticker": "S", "markets": members}
    records = [{"at": 98, "kind": "catalog", "events": [event], "series": {"S": {"ticker": "S"}}}]
    for seq, t in enumerate("AB", 1):
        records.append({"at": 99, "kind": "frame", "frame": {"type": "orderbook_snapshot", "sid": 1, "seq": seq,
                        "msg": {"market_ticker": t, "no_dollars_fp": [["0.60", "2"]]}}})
    records.append({"at": 100, "kind": "ready"})
    records.append({"at": 102, "kind": "frame", "frame": {"type": "orderbook_delta", "sid": 1, "seq": 3,
                    "msg": {"market_ticker": "A", "side": "no", "delta_fp": "-1", "price_dollars": "0.60"}}})
    for t in "AB":
        records.append({"at": 103, "kind": "lifecycle", "msg": {"market_ticker": t, "event_type": "settled",
                        "settlement_value_dollars": "1" if t == "A" else "0"}})
    return KalshiUniverse(iter(records), {"start": 100, "end": 103, "clock": {}}, start=start, stop=stop)


def test_windows_exclude_later_prices_and_outcomes():
    market = universe(datetime.fromtimestamp(101, UTC), datetime.fromtimestamp(103, UTC))
    assert market.advance() and market.discovery and market.refresh is None
    assert market.now() == 101 and market.received("A") == 99
    assert market.snapshot(["A"])["A"].yes_asks == [(0.40, 2)]
    assert market.advance() and not market.discovery and market.changed == {"A"}
    assert market.snapshot(["A"])["A"].yes_asks == [(0.40, 1)]
    assert not market.advance() and market.stopped()
    assert market.market("A")["status"] == "active"
    with pytest.raises(EOFError):
        market.advance_to(104)
    with pytest.raises(ValueError, match="coverage"):
        universe(stop=datetime.fromtimestamp(104, UTC))


def test_observed_payouts_settle_each_held_lot_once_without_copying_depth(tmp_path):
    market = universe()
    assert market.advance()
    with closing(Store(tmp_path, effective_time=market.now)) as store:
        store.create_pool("p", "kalshi", "5")
        broker = Broker(store, "p", Paper(market, latency=0, fee_schedule=lambda _: {}))
        for ticker in "AB":
            assert broker.submit({"ticker": ticker, "count": "1", "side": "bid", "price": "0.40",
                                  "time_in_force": "immediate_or_cancel"})["filled"] == "1"
        assert market.advance() and universe_pass(store, market)["settled"] == 0
        assert market.advance() and market.discovery and market.refresh is not None and market.refresh.keys() == {"E"}
        assert market.book("A") == {}
        assert universe_pass(store, market)["settled"] == 2
        assert universe_pass(store, market)["settled"] == 0
        assert broker.state().cash == Decimal("5.16")
        assert len(store.events(kinds=("market",))) == 2
        assert not store.events(kinds=("snapshot",))


def test_cutoff_references_use_only_held_books_known_at_the_deadline(tmp_path):
    market = universe(stop=datetime.fromtimestamp(103, UTC))
    assert market.advance()
    with closing(Store(tmp_path, effective_time=market.now)) as store:
        store.create_pool("p", "kalshi", "5")
        broker = Broker(store, "p", Paper(market, latency=0, fee_schedule=lambda _: {}))
        broker.submit({"ticker": "A", "count": "1", "side": "bid", "price": "0.40",
                       "time_in_force": "immediate_or_cancel"})
        market.advance_to(103)
        record_trial_marks(broker, market)
        marks = [e for e in store.events(kinds=("market",)) if e["data"].get("source") == "trial_close"]
        assert len(marks) == 1 and marks[0]["effective_at"] == store.timestamp()
        data = marks[0]["data"]
        assert data["ticker"] == "A" and data["received"] == 102 and data["market"]["status"] == "active"
        assert data["book"]["orderbook_fp"]["no_dollars"] == [["0.60", "1"]]


def test_marks_stays_separate_from_public_depth(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("czquant.monitor.run_monitor", lambda *args: calls.append(args))
    monkeypatch.setattr(sys, "argv", ["czquant", "--runs-dir", str(tmp_path), "monitor", "marks", "--once"])
    cli.main()
    assert calls == [(str(tmp_path), "market", 60, True)]
    sys.argv[-2] = "market"
    with pytest.raises(SystemExit):
        cli.main()
    assert len(calls) == 1
