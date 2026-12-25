"""Time-window parity for live and historical Kalshi observations."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from czquant import kalshi_market
from czquant.kalshi_market import KalshiMarket, recorded_polls, window
from czquant.kalshi_tape import Tape


def stamp(at):
    return datetime.fromtimestamp(at, UTC).isoformat()


def poll(at, size):
    return {"v": 1, "at": at, "event": {"event_ticker": "E", "series_ticker": "S"},
            "series": {"ticker": "S"}, "markets": {
                "A": {"market": {"event_ticker": "E", "ticker": "A"},
                      "book": {"orderbook_fp": {"yes_dollars": [["0.25", str(size)]]}}, "received": at}}}


def record(path, *rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


@pytest.fixture
def tape(tmp_path):
    return record(tmp_path / "event.jsonl", poll(100, 1), poll(101, 2), poll(102, 3), poll(103, 4))


def test_offset_aware_window_and_exact_boundary(tape):
    market = KalshiMarket.replay(tape, start="1970-01-01T01:01:41+01:00", stop=datetime.fromtimestamp(102, UTC))
    assert (market.start, market.stop) == (101, 102)
    assert market.next_at() == 101
    with pytest.raises(ValueError, match="advance"):
        market.observation()
    assert market.advance() and market.snapshot(["A"])["A"].yes_bids == [(0.25, 2)]
    assert market.next_at() is None and not market.stopped()
    assert not market.advance()
    assert market.now() == 102 and market.stopped()
    assert market.received("A") == 101


def test_carry_in_preserves_age_and_does_not_expose_future_updates(tape):
    market = KalshiMarket.replay(tape, start=stamp(101.2), stop=stamp(101.7))
    assert market.next_at() == 101.2
    assert market.advance() and market.now() == 101.2
    assert market.received("A") == 101
    market.observation()["markets"].clear()
    assert market.observation() == poll(101, 2)
    assert market.next_at() is None
    market.advance_to(101.5)
    assert market.now() == 101.5 and market.snapshot(["A"])["A"].yes_bids == [(0.25, 2)]
    market.advance_to(101.7)
    assert market.stopped() and not market.advance()
    with pytest.raises(EOFError, match="stop"):
        market.advance_to(102)
    assert market.observation() == poll(101, 2)


@pytest.mark.parametrize(("start", "stop"), [
    ("1970-01-01T00:01:40", None), (None, datetime(1970, 1, 1, tzinfo=UTC).replace(tzinfo=None)),
    (stamp(101), stamp(101)), (stamp(103), stamp(101)), (123, None),
])
def test_window_requires_aware_and_ordered_timestamps(start, stop):
    with pytest.raises(ValueError):
        window(start, stop)


@pytest.mark.parametrize(("start", "stop"), [
    (stamp(99), None), (stamp(104), None), (None, stamp(104)), (None, stamp(100)),
])
def test_recording_must_cover_requested_window(tape, start, stop):
    market = KalshiMarket.replay(tape, start=start, stop=stop)
    with pytest.raises(ValueError, match="coverage"):
        while market.advance():
            pass


def test_reject_backwards_receipts_during_warmup(tmp_path):
    path = record(tmp_path / "event.jsonl", poll(101, 1), poll(100, 2), poll(103, 3))
    with pytest.raises(ValueError):
        KalshiMarket.replay(path, start=stamp(102)).advance()


def test_replay_window_across_segments(tmp_path):
    path = tmp_path / "segments"
    with Tape(path, event="E", environment="test", policy="rest", clock={}, chunk_seconds=1, min_free_bytes=0) as tape:
        for size in range(1, 5):
            tape.write(poll(100 + size, size))
    market = KalshiMarket.replay(path, start=stamp(101.7), stop=stamp(103))
    assert market.advance() and market.now() == 101.7 and market.received("A") == 101
    assert market.next_at() == 102
    assert market.advance() and market.now() == 102 and market.received("A") == 102
    assert not market.advance() and market.stopped()


def test_exclusive_stop_still_checks_seal(tmp_path):
    path = tmp_path / "capture.jsonl"
    with Tape(path, event="E", environment="test", policy="rest", clock={}, min_free_bytes=0) as tape:
        tape.write(poll(100, 1))
        tape.write(poll(101, 2))
    path.write_text(path.read_text().replace('"0.25"', '"0.35"'))
    market = KalshiMarket.replay(path, stop=stamp(101))
    with pytest.raises(ValueError, match="checksum"):
        while market.advance():
            pass


def test_current_waits_and_discards_late_replies(monkeypatch):
    now = 99
    calls = []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def fetch(api, ticker):
        calls.append((ticker, now))
        sleep(0.5)
        return poll(now, len(calls))

    monkeypatch.setattr(kalshi_market, "time", SimpleNamespace(time=lambda: now, sleep=sleep))
    monkeypatch.setattr(kalshi_market, "Kalshi", lambda authenticated: object())
    monkeypatch.setattr(kalshi_market, "_poll", fetch)
    market = KalshiMarket.current("E", start=stamp(100), stop=stamp(101))
    assert market.advance() and market.now() == 100.5
    assert not market.advance() and market.stopped() and not market.advance()
    assert calls == [("E", 100), ("E", 100.5)]
    assert market.observation() == poll(100.5, 1)


def test_delta_preserves_both_exchange_times_and_signed_age(tmp_path):
    first = poll(100, 1)
    first["stream"] = {"sid": 1, "seq": 1, "sent_ms": None}
    delta = {"v": 1, "at": 100.1, "frame": {"type": "orderbook_delta", "sid": 1, "seq": 2,
             "sending_ts_ms": 100110, "msg": {"market_ticker": "A", "price_dollars": "0.25",
                                             "side": "yes", "delta_fp": "3", "ts_ms": 100095}}}
    path = record(tmp_path / "event.jsonl", first, delta, {**poll(101, 4), "stream": {
        "sid": 1, "seq": 2, "sent_ms": 100110}})
    _, change, checkpoint = recorded_polls(path)
    assert change["stream"] == {"sid": 1, "seq": 2, "type": "orderbook_delta", "sent_ms": 100110,
                                "ticker": "A", "ts_ms": 100095}
    assert "ticker" not in checkpoint["stream"]
    market = KalshiMarket.replay(path, start=stamp(100.1), stop=stamp(101))
    assert market.advance()
    assert market.lag() == pytest.approx(-0.01)
    assert market.snapshot(["A"])["A"].yes_bids == [(0.25, 4)]
