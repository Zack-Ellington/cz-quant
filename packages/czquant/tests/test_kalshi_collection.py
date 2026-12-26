"""Exercise the monitor CLI against an offline Kalshi catalog and depth subscription."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest
from czquant import cli, kalshi_catalog, kalshi_collection, kalshi_stream
from czquant.kalshi_archive import _line, archive_info, rows
from czquant.kalshi_universe import KalshiUniverse


def event(name, *, count=2, exclusive=True, status="active"):
    return {"event_ticker": name, "series_ticker": "S", "mutually_exclusive": exclusive,
            "markets": [{"ticker": f"{name}{i}", "event_ticker": name, "status": status} for i in range(count)]}


class Clock:
    now = 100.0

    offset = 0.0

    def time(self):
        return self.now + self.offset

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Venue:
    base = "https://external-api.demo.kalshi.co/trade-api/v2"
    http = SimpleNamespace(close=lambda: None)

    def __init__(self):
        self.events = [event("A"), event("B", count=13), event("single", count=1), event("mixed", exclusive=False)]
        self.requests = []

    def pages(self, path, key, **params):
        if path == "/events":
            assert key == "events" and params["status"] == "open" and params["with_nested_markets"] == "true"
            return iter(self.events)
        assert (path, key) == ("/series", "series")
        return iter([{"ticker": "S", "fee_type": "quadratic", "fee_multiplier": 1}])

    def get(self, path, params=None):
        self.requests.append(path)
        assert path == "/events/A" and params == {"with_nested_markets": "true"}
        return {"event": event("A", status="finalized")}


class Socket:
    def __init__(self, clock):
        self.clock = clock
        self.sent = []
        self.pending = []
        self.seq = 0
        self.fault = {}
        self.updates = []

    def send(self, raw):
        command = json.loads(raw)
        p = command["params"]
        self.sent.append(p)
        if p["channels"] == ["market_lifecycle_v2"]:
            self.pending.append({"id": 1, "type": "subscribed", "msg": {"sid": 5}})
            return
        assert p["channels"] == ["orderbook_delta"]
        self.seq += 1
        self.pending.append({"id": command["id"], "type": "ok", "sid": 7, "seq": self.seq,
                             "sending_ts_ms": int(self.clock.time() * 1000)})
        for ticker in p["market_tickers"]:
            self.seq += 1
            self.pending.append({"type": "orderbook_snapshot", "sid": 7, "seq": self.seq,
                                 "msg": {"market_ticker": ticker, "yes_dollars_fp": [["0.25", "1"]],
                                         "no_dollars_fp": [], "subaccount": 99}, **self.fault})
        self.pending.append({"type": "market_lifecycle_v2", "msg": {
            "market_ticker": p["market_tickers"][0], "event_type": "close_date_updated", "close_ts": 200,
            "private": "ignored"}})
        self.pending.extend(self.updates)

    def recv(self, timeout):
        assert timeout > 0
        if self.pending:
            return json.dumps(self.pending.pop(0))
        self.clock.sleep(timeout)
        raise TimeoutError


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    venue, clock = Venue(), Clock()
    sockets = [Socket(clock)]
    path = tmp_path / "universe"
    state = tmp_path / "ledger"

    def public(authenticated):
        assert not authenticated
        return venue

    def connect(url, additional_headers, max_size, max_queue):
        assert max_queue >= 10_000  # a burst must not stop the socket from reading
        assert "demo" in url and additional_headers == {"test": "signed"}
        return nullcontext(sockets.pop(0))

    signer = SimpleNamespace(headers=lambda *args: {"test": "signed"}, http=venue.http)
    monkeypatch.setattr(kalshi_collection, "Kalshi", public)
    monkeypatch.setattr(kalshi_collection, "_catalog_worker", lambda: ThreadPoolExecutor(1))
    monkeypatch.setattr(kalshi_stream, "Kalshi", lambda authenticated: signer)
    monkeypatch.setattr(kalshi_stream, "connect", connect)
    monkeypatch.setattr(kalshi_collection, "time", clock)
    monkeypatch.setattr(kalshi_catalog, "time", clock)
    monkeypatch.setattr(cli, "Store", lambda *args: pytest.fail("recorder opened a ledger"))

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["czquant", "--runs-dir", str(state), "monitor", "market",
                                         "--record", str(path), "--min-free-bytes", "0", *args])
        cli.main()
        assert not state.exists()

    return run, path, venue, sockets


def test_capture_includes_all_eligible_events_before_strategy_filters(monitor):
    run, path, _, sockets = monitor
    socket = sockets[0]
    run("--once", "--tick-ms", "1000")
    info = archive_info(path)
    assert info["environment"] == "demo" and info["interval_ms"] == 1000
    assert info["clock"]["offset_ms"] == 0
    records = list(rows(path))
    assert [e["event_ticker"] for e in records[0]["events"]] == ["A", "B"]
    assert records[0]["series"]["S"]["fee_multiplier"] == 1
    assert socket.sent[1]["update_interval_ms"] == 1000 and len(socket.sent[1]["market_tickers"]) == 15
    assert [r["frame"]["seq"] for r in records if r["kind"] == "frame"] == list(range(1, 17))
    assert "subaccount" not in json.dumps(records)
    assert records[-1]["kind"] == "ready"


@pytest.mark.parametrize("args, interval", [([], 100), (["--tick-ms", "0"], 0)])
def test_real_time_updates_are_requested_only_when_selected(monitor, args, interval):
    run, path, _, sockets = monitor
    socket = sockets[0]
    run("--once", *args)
    assert socket.sent[1]["update_interval_ms"] == interval
    assert archive_info(path)["interval_ms"] == interval


def test_cli_can_pin_sealed_market_data_during_collection(monitor, tmp_path, monkeypatch, capsys):
    run, path, _, _ = monitor
    run("--once")
    target = tmp_path / "pinned"
    monkeypatch.setattr(sys, "argv", ["czquant", "archive", str(path), "--freeze", str(target)])
    cli.main()
    assert json.loads(capsys.readouterr().out) == archive_info(target)
    with pytest.raises(SystemExit):
        cli.main()


def test_subscriptions_wait_for_requested_snapshots(monitor, monkeypatch):
    run, path, venue, sockets = monitor
    monkeypatch.setattr(kalshi_collection, "_MAX_REQUESTED", 0)
    venue.events = [event("A", count=1200)]
    socket = sockets[0]
    send, late = socket.send, []

    def delayed(raw):
        send(raw)
        if len(socket.sent) == 2:  # hold back the first batch's snapshots for a second
            late.extend(socket.pending)
            socket.pending.clear()

    receive = socket.recv

    def recv(timeout):
        if late and socket.clock.now >= 101:
            assert len(socket.sent) == 2
            socket.pending[:0] = late
            late.clear()
        return receive(timeout)

    monkeypatch.setattr(socket, "send", delayed)
    monkeypatch.setattr(socket, "recv", recv)
    run("--once")
    assert [len(p["market_tickers"]) for p in socket.sent[1:]] == [500, 500, 200]
    assert archive_info(path)["complete"]


def test_catalog_row_encoded_elsewhere_matches_the_archive_format():
    body = {"kind": "catalog", "events": [event("A")], "series": {"S": {}}}
    catalog = kalshi_collection._Catalog(_line(body), ["A"], frozenset())
    assert catalog.record(100.25)[1] == _line({**body, "at": 100.25})


def test_wait_for_all_batches_before_ready(monitor):
    run, path, venue, sockets = monitor
    socket = sockets[0]
    venue.events = [event("A", count=501)]
    run("--once")
    batches = [p["market_tickers"] for p in socket.sent if "market_tickers" in p]
    assert [len(batch) for batch in batches] == [500, 1]
    market = KalshiUniverse.replay(path)
    assert market.advance() and len(market.snapshot(batches[0] + batches[1])) == 501
    assert not market.advance()


def test_replay_discards_closed_books_and_requires_payout_evidence(monitor):
    run, path, venue, sockets = monitor
    venue.events = [event("A")]
    sockets[0].updates = [
        {"type": "orderbook_delta", "sid": 7, "seq": 4, "msg": {
            "market_ticker": "A0", "price_dollars": "0.25", "side": "yes", "delta_fp": "2"}},
        {"type": "market_lifecycle_v2", "msg": {"market_ticker": "A1", "event_type": "settled", "result": "no"}},
        {"type": "market_lifecycle_v2", "msg": {"market_ticker": "outside", "event_type": "deactivated"}},
    ]
    run("--stop", "1970-01-01T00:01:41Z")
    market = KalshiUniverse.replay(path)
    assert market.advance()
    assert market.market("A1")["status"] == "determined"
    assert not market.book("A1")
    assert market.snapshot(["A0"])["A0"].yes_bids == [(0.25, 3)]
    assert all(r.get("msg", {}).get("market_ticker") != "outside" for r in rows(path))


@pytest.mark.parametrize("catalog_delay", [0, 3, 3.01])
def test_catalog_refresh_adds_markets_preserves_settlement_and_records_lifecycle(monitor, monkeypatch, catalog_delay):
    run, path, venue, sockets = monitor
    socket = sockets[0]
    venue.events = [event("A")]

    @contextmanager
    def executor():
        with ThreadPoolExecutor(1) as pool:
            def submit(fn, first, *args):
                if not first:
                    venue.events = [event("C")]
                    result = fn(first, *args)
                    socket.clock.sleep(catalog_delay)
                    return SimpleNamespace(done=lambda: True, result=lambda: result)
                return pool.submit(fn, first, *args)

            yield SimpleNamespace(submit=submit)

    monkeypatch.setattr(kalshi_collection, "_catalog_worker", executor)
    run("--refresh-seconds", "3", "--stop", "1970-01-01T00:01:46+00:00")
    records = list(rows(path))
    if catalog_delay:
        assert sum(r["kind"] == "catalog" for r in records) == 1
        assert records[-1] == {"kind": "heartbeat", "at": 106}
        assert archive_info(path)["complete"]
        return
    assert [r["msg"] for r in records if r["kind"] == "lifecycle"] == [
        {"market_ticker": t, "event_type": "close_date_updated", "close_ts": 200} for t in ("A0", "C0")]
    assert venue.requests == ["/events/A"]
    refreshed = [r for r in records if r["kind"] == "catalog"][1]
    assert {m["ticker"]: m["status"] for e in refreshed["events"] for m in e["markets"]} == {
        "A0": "finalized", "A1": "finalized", "C0": "active", "C1": "active"}
    assert socket.sent[-1]["market_tickers"] == ["C0", "C1"]
    assert sum(r["kind"] == "ready" for r in records) == 1
    assert records[-1] == {"kind": "heartbeat", "at": 106}
    market = KalshiUniverse.replay(path, stop="1970-01-01T00:01:46Z")
    assert market.advance() and market.now() == 100
    assert [e["event_ticker"] for e in market.events] == ["A"]
    assert market.snapshot(["A0"])["A0"].yes_bids == [(0.25, 1)]
    assert not market.snapshot(["C0"])
    market.advance_to(104)
    assert market.market("A0")["status"] == "finalized"
    assert not market.snapshot(["A0"]) and market.snapshot(["C0"])["C0"].yes_bids == [(0.25, 1)]
    market.advance_to(106)
    assert market.stopped() and not market.advance()


@pytest.mark.parametrize("fault", [{"seq": 9}, {"sid": 8}, {"type": "orderbook_delta"},
                                   {"msg": {"market_ticker": "unknown"}}])
def test_invalid_opening_never_publishes_a_complete_archive(monitor, fault):
    run, path, _, sockets = monitor
    sockets[0].fault = fault
    with pytest.raises(SystemExit):
        run("--once")
    assert not (path / "universe.json").exists()


@pytest.mark.parametrize("offset", [-0.001, -1, 1])
def test_clock_corrections_keep_order_or_start_a_new_session(monitor, monkeypatch, offset):
    run, path, _, sockets = monitor
    first = sockets[0]
    receive = first.recv

    def adjust(timeout):
        raw = receive(timeout)
        if json.loads(raw).get("seq") == 3:
            first.clock.sleep(0.0001)
            first.clock.offset = offset
        return raw

    monkeypatch.setattr(first, "recv", adjust)
    sockets.append(Socket(first.clock))
    run("--once", "--retries", "1")
    if abs(offset) < 0.05:
        records = list(rows(path / "session-0001"))
        assert records[-1] == {"kind": "ready", "at": 100.0001}
        assert not (path / "session-0002").exists()
    else:
        assert not (path / "session-0001" / "universe.json").exists()
        assert archive_info(path / "session-0002")["complete"]


def test_gap_retries_in_a_new_session(monitor):
    run, path, _, sockets = monitor
    sockets[0].fault = {"seq": 9}
    sockets.append(Socket(sockets[0].clock))
    run("--once", "--retries", "1")
    assert not (path / "session-0001" / "universe.json").exists()
    assert archive_info(path / "session-0002")["complete"]


@pytest.mark.parametrize("args", [["--tick-ms", "10"], ["--refresh-seconds", "nan"], ["--refresh-seconds", "0"],
                                  ["--interval", "0.2"], ["--samples", "2"], ["--retries", "-1"]])
def test_invalid_universe_options_fail_before_subscription(monitor, args):
    run, path, _, sockets = monitor
    with pytest.raises(SystemExit):
        run(*args)
    assert len(sockets) == 1 and not path.exists()
