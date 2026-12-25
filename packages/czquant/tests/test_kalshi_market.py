import json
import sys
from datetime import datetime
from pathlib import Path

import pytest
from czquant.cli import main
from czquant.kalshi_market import KalshiMarket
from czquant.monitor import market_pass
from czquant.store import Store


class Public:
    def __init__(self, *, authenticated=False):
        assert not authenticated
        self.quantity = 0

    def get(self, path, params=None):
        if path == "/events/E":
            assert params == {"with_nested_markets": "true"}
            return {"event": {"event_ticker": "E", "series_ticker": "S", "mutually_exclusive": True,
                              "markets": [{"ticker": t, "event_ticker": "E", "status": "active"} for t in ("A", "B")]}}
        if path == "/series/S":
            return {"series": {"ticker": "S", "fee_type": "quadratic", "fee_multiplier": 1}}
        assert path == "/markets/orderbooks" and params == {"tickers": ["A", "B"]}
        self.quantity += 1
        return {"orderbooks": [{"ticker": t, "orderbook_fp": {"no_dollars": [["0.23", str(self.quantity)]]}}
                               for t in ("B", "A")]}


def collect(tmp_path, monkeypatch, venue=Public):
    path = tmp_path / "polls.jsonl"
    monkeypatch.setattr("czquant.monitor.Kalshi", venue)
    monkeypatch.setattr("czquant.monitor.time.sleep", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["czquant", "--runs-dir", str(tmp_path / "ledger"),
                                     "monitor", "market", "--event", "E", "--record", str(path), "--samples", "2"])
    main()
    return path


def test_monitor_uses_one_batch_for_recording_and_accounting(tmp_path, monkeypatch):
    path = collect(tmp_path, monkeypatch)
    store = Store(tmp_path / "ledger")
    assert len(store.events(kinds=("market",))) == 4
    assert all(row["data"]["status"] == "healthy" for row in store.events(kinds=("health",)))
    tape = KalshiMarket.replay(path)
    for qty in (1, 2):
        assert tape.advance()
        assert tape.tickers == ("A", "B")
        assert tape.event["mutually_exclusive"] and tape.series["fee_multiplier"] == 1
        for ticker, book in tape.snapshot(list(tape.tickers)).items():
            assert book.yes_asks == [(0.77, qty)]
            assert book.received == tape.received(ticker) == tape.now()
        assert tape.market("B")["status"] == "active" and tape.lag() is None
        tape.book("B").clear()
        assert tape.book("B")
    assert not tape.advance()
    original = path.read_bytes()
    with pytest.raises(SystemExit):
        main()
    assert path.read_bytes() == original
    store.close()


def test_deadline_between_receipts_and_offline_marking(tmp_path, monkeypatch):
    path = collect(tmp_path, monkeypatch)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row, at in zip(rows, (100, 101), strict=True):
        row["at"] = at
        for item in row["markets"].values():
            item["received"] = at
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    monkeypatch.setattr("czquant.kalshi_market.Kalshi", lambda **kwargs: pytest.fail("network access"))
    tape = KalshiMarket.replay(path)
    assert tape.advance()
    assert tape.next_at() == 101
    tape.advance_to(100.05)
    assert tape.now() == 100.05 and tape.snapshot(["A"])["A"].yes_asks == [(0.77, 1)]
    store = Store(tmp_path / "offline")
    assert market_pass(store, tape)["status"] == "healthy"
    assert datetime.fromisoformat(store.events(kinds=("market",))[0]["effective_at"]).timestamp() == 100
    store.close()
    tape.advance_to(101)
    assert tape.snapshot(["A"])["A"].yes_asks == [(0.77, 2)]
    with pytest.raises(ValueError, match="backwards"):
        tape.advance_to(99)
    with pytest.raises(EOFError):
        tape.advance_to(102)
    assert tape.now() == 101 and tape.next_at() is None


def test_incomplete_poll_degrades_monitor_and_breaks_playback(tmp_path, monkeypatch):
    class Missing(Public):
        def get(self, path, params=None):
            if path == "/markets":
                return {"markets": []}
            if path == "/markets/orderbooks" and self.quantity:
                return {"orderbooks": []}
            return super().get(path, params)

    path = collect(tmp_path, monkeypatch, Missing)
    store = Store(tmp_path / "ledger")
    assert [e["data"]["status"] for e in store.events(kinds=("health",))] == ["healthy", "degraded"]
    tape = KalshiMarket.replay(path)
    assert tape.advance()
    with pytest.raises(ValueError, match="interrupted"):
        tape.advance()
    store.close()


@pytest.mark.parametrize("args", [["market", "--event", "E"], ["account", "--event", "E", "--record", "F"],
                                  ["market", "--event", "E", "--record", "F", "--samples", "0"]])
def test_invalid_monitor_invocations(tmp_path: Path, monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["czquant", "--runs-dir", str(tmp_path), "monitor", *args])
    with pytest.raises(SystemExit):
        main()
