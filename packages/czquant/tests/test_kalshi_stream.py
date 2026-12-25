import json
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from czquant import Store
from czquant.cli import main
from czquant.kalshi_market import KalshiMarket


class Event:
    base = "https://api.elections.kalshi.com/trade-api/v2"

    def __init__(self, authenticated=False):
        assert not authenticated
        self.changed = False
        self.polls = 0

    def get(self, path, params=None):
        if path == "/series/S":
            return {"series": {"ticker": "S", "fee_type": "quadratic", "fee_multiplier": 1}}
        assert path == "/events/E" and params == {"with_nested_markets": "true"}
        self.polls += 1
        tickers = ("A", "B") if self.polls == 1 or not self.changed else ("A", "C")
        return {"event": {"event_ticker": "E", "series_ticker": "S",
                          "markets": [{"ticker": t, "event_ticker": "E", "status": "active"} for t in tickers]}}


class Socket:
    def __init__(self):
        self.frames = [
            {"id": 1, "type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 2}},
            *[{"sid": 2, "seq": i, "type": "orderbook_snapshot",
               "msg": {"market_ticker": t, "yes_dollars_fp": [["0.33", "4.00"]], "no_dollars_fp": []}}
              for i, t in enumerate(("A", "B"), 1)],
            {"sid": 2, "seq": 3, "type": "orderbook_delta", "private_attribute": "hidden",
             "msg": {"market_ticker": "A", "ts_ms": 12, "price_dollars": "0.33", "side": "yes",
                     "delta_fp": "2.00", "client_order_id": "private", "subaccount": 5}},
        ]
        self.disconnect = False

    def send(self, message):
        assert json.loads(message) == {"id": 1, "cmd": "subscribe",
                                     "params": {"channels": ["orderbook_delta"], "market_tickers": ["A", "B"]}}

    def recv(self, timeout):
        assert timeout > 0
        if self.frames:
            return json.dumps(self.frames.pop(0))
        if self.disconnect:
            raise ConnectionError("disconnected")
        raise TimeoutError


@pytest.fixture
def stream(tmp_path, monkeypatch):
    venue, socket = Event(), Socket()

    def headers(method, path):
        assert (method, path) == ("GET", "/trade-api/ws/v2")
        return {"test": "signed"}

    def connect(url, additional_headers, max_size):
        assert url == "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
        assert additional_headers == {"test": "signed"}
        return nullcontext(socket)

    signer = SimpleNamespace(headers=headers, http=SimpleNamespace(close=lambda: None))
    monkeypatch.setattr("czquant.monitor.Kalshi", lambda authenticated: venue)
    monkeypatch.setattr("czquant.kalshi_stream.Kalshi", lambda authenticated: signer)
    monkeypatch.setattr("czquant.kalshi_stream.connect", connect)
    monkeypatch.setattr("czquant.kalshi_stream.time", SimpleNamespace(time=lambda: 200.0, monotonic=lambda: 1.0))
    output = tmp_path / "event.jsonl"
    monkeypatch.setattr(sys, "argv", ["czquant", "--runs-dir", str(tmp_path / "store"), "monitor", "market",
                                     "--stream", "--record", str(output), "--event", "E", "--samples", "2"])
    return venue, socket, output


def test_stream_monitors_checkpoints_and_replays_intermediate_frames_once(stream, tmp_path):
    venue, _, path = stream
    main()
    assert venue.polls == 2
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 3 and rows[0]["at"] < rows[1]["at"] < rows[2]["at"]
    assert rows[1]["frame"]["msg"]["ts_ms"] == 12
    assert all(k not in path.read_text() for k in ("subaccount", "private", "signed"))
    market = KalshiMarket.replay(path)
    depths = []
    while market.advance():
        depths.append(market.snapshot(["A"])["A"].yes_bids)
    assert depths == [[(0.33, 4)], [(0.33, 6)], [(0.33, 6)]]
    store = Store(tmp_path / "store")
    assert len(store.events(kinds=("market",))) == 4
    assert [e["data"]["status"] for e in store.events(kinds=("health",))] == ["healthy", "healthy"]
    store.close()


@pytest.mark.parametrize("fault", ["gap", "disconnect", "membership", "error"])
def test_stream_invalidates_tape_on_failure(stream, fault, tmp_path):
    venue, socket, path = stream
    if fault == "gap":
        socket.frames[-1]["seq"] = 9
    if fault == "error":
        socket.frames[-1]["type"] = "error"
    socket.disconnect = fault == "disconnect"
    venue.changed = fault == "membership"
    with pytest.raises((ValueError, ConnectionError)):
        main()
    assert "error" in json.loads(path.read_text().splitlines()[-1])
    store = Store(tmp_path / "store")
    assert store.events(kinds=("health",))[-1]["data"]["status"] == "failed"
    store.close()
    market = KalshiMarket.replay(path)
    with pytest.raises(ValueError):
        while market.advance():
            pass


def test_unknown_api_origin_cannot_trigger_signed_request(stream):
    venue, _, _ = stream
    venue.base = "https://invalid.example"
    with pytest.raises(ValueError, match="official"):
        main()
    assert venue.polls == 0


def test_missing_credentials_abort_before_subscribing(stream, monkeypatch):
    _, _, path = stream
    signer = SimpleNamespace(headers=lambda *args: {}, http=SimpleNamespace(close=lambda: None))
    monkeypatch.setattr("czquant.kalshi_stream.Kalshi", lambda authenticated: signer)
    monkeypatch.setattr("czquant.kalshi_stream.connect", lambda *args, **kwargs: pytest.fail("unexpected subscription"))
    with pytest.raises(ValueError, match="requires credentials"):
        main()
    assert json.loads(path.read_text())["error"] == "ValueError"


@pytest.mark.parametrize("flags", [["account", "--stream"], ["market", "--stream"],
                                   ["market", "--event", "E", "--stream", "--record", "F", "--interval", "nan"]])
def test_stream_flags_require_valid_monitor_recording(tmp_path, monkeypatch, flags):
    monkeypatch.setattr(sys, "argv", ["czquant", "--runs-dir", str(tmp_path), "monitor", *flags])
    with pytest.raises(SystemExit):
        main()
