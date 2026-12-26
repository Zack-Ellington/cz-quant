import json
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from czquant.cli import main
from czquant.kalshi_market import KalshiMarket
from czquant.kalshi_tape import tape_info


class Event:
    base = "https://api.elections.kalshi.com/trade-api/v2"

    def __init__(self, authenticated=False):
        assert not authenticated
        self.http = SimpleNamespace(close=lambda: None)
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

    def connect(url, additional_headers, max_size, max_queue):
        assert url == "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
        assert additional_headers == {"test": "signed"}
        return nullcontext(socket)

    signer = SimpleNamespace(headers=headers, http=SimpleNamespace(close=lambda: None))
    monkeypatch.setattr("czquant.kalshi_recording.Kalshi", lambda authenticated: venue)
    monkeypatch.setattr("czquant.kalshi_stream.Kalshi", lambda authenticated: signer)
    monkeypatch.setattr("czquant.kalshi_stream.connect", connect)
    monkeypatch.setattr("czquant.kalshi_stream.time", SimpleNamespace(time=lambda: 200.0, monotonic=lambda: 1.0))
    monkeypatch.setattr("czquant.cli.Store", lambda *args: pytest.fail("ledger opened"))
    monkeypatch.setattr("czquant.monitor.market_pass", lambda *args: pytest.fail("unexpected ledger pass"))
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
    assert not (tmp_path / "store").exists()
    assert tape_info(path)["environment"] == "production"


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
    assert not (tmp_path / "store").exists()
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


def test_opening_snapshot_bounds_clock_offset(stream):
    _, socket, path = stream
    socket.frames[1]["sending_ts_ms"] = 200040
    main()
    clock = tape_info(path)["clock"]
    assert clock["offset_ms"] == -40 and clock["uncertainty_ms"] == 1
    assert clock["request_ms"] == clock["read_ms"] == 200000


@pytest.mark.parametrize("failure", ["gap", "disconnect"])
def test_reconnect_never_bridges_a_gap(stream, monkeypatch, failure):
    _, socket, path = stream
    if failure == "gap":
        socket.frames[-1]["seq"] = 99
    else:
        socket.disconnect = True
    sockets = iter([socket, Socket()])
    monkeypatch.setattr("czquant.kalshi_stream.connect", lambda *args, **kwargs: nullcontext(next(sockets)))
    delays = []
    monkeypatch.setattr("czquant.kalshi_recording.time.sleep", delays.append)
    folder = path.with_suffix("")
    sys.argv[sys.argv.index(str(path))] = str(folder)
    sys.argv.extend(["--retries", "1", "--clock-offset-ms", "-45", "--clock-uncertainty-ms", "3"])
    main()
    assert delays == [1]
    with pytest.raises(ValueError, match="interrupted"):
        tape_info(folder / "session-0001")
    second = folder / "session-0002"
    assert tape_info(second)["clock"] == {"offset_ms": -45, "uncertainty_ms": 3}
    market = KalshiMarket.replay(second)
    assert market.advance() and market.snapshot(["A"])["A"].yes_bids == [(0.33, 4)]


def test_stop_excludes_frame_and_bounds_socket_wait(stream, monkeypatch):
    _, socket, path = stream
    now = [200.0]
    monkeypatch.setattr("czquant.kalshi_stream.time", SimpleNamespace(time=lambda: now[0], monotonic=lambda: 1))
    monkeypatch.setattr("czquant.kalshi_recording.time", SimpleNamespace(time=lambda: now[0]))
    recv = socket.recv

    def read(timeout):
        assert timeout <= 1
        if len(socket.frames) == 1:
            now[0] = 201
        return recv(timeout)

    monkeypatch.setattr(socket, "recv", read)
    sys.argv.extend(["--stop", "1970-01-01T00:03:21Z"])
    main()
    assert len(path.read_text().splitlines()) == 1
    assert tape_info(path)["complete"]


@pytest.mark.parametrize("extra", [["--clock-offset-ms", "0"], ["--clock-uncertainty-ms", "2"],
                                    ["--start", "2025-01-01"], ["--retries", "1"], ["--chunk-seconds", "3"],
                                    ["--start", "2025-01-01T00:00Z", "--stop", "2025-01-01T00:00Z"]])
def test_invalid_recording_options_fail_before_network(stream, extra):
    venue, _, path = stream
    sys.argv.extend(extra)
    with pytest.raises(SystemExit):
        main()
    assert not path.exists() and venue.polls == 0


@pytest.mark.parametrize("flags", [["account", "--stream"], ["market", "--stream"],
                                   ["market", "--event", "E", "--stream", "--record", "F", "--interval", "nan"]])
def test_stream_flags_require_valid_monitor_recording(tmp_path, monkeypatch, flags):
    monkeypatch.setattr(sys, "argv", ["czquant", "--runs-dir", str(tmp_path), "monitor", *flags])
    with pytest.raises(SystemExit):
        main()
