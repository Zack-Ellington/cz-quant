import json

import pytest
from czquant.kalshi_market import KalshiDepth, KalshiMarket

EVENT = {"event_ticker": "E", "series_ticker": "S", "markets": [{"ticker": "A", "event_ticker": "E"}]}
SERIES = {"ticker": "S"}
SNAP = {"type": "orderbook_snapshot", "sid": 1, "seq": 1,
        "msg": {"market_ticker": "A", "yes_dollars_fp": [["0.4000", "10"]], "no_dollars_fp": [["0.5", "5"]]}}
DELTA = {"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": 101990,
         "msg": {"market_ticker": "A", "price_dollars": "0.4", "delta_fp": "3.00", "side": "yes"}}


def test_continuous_and_checkpoint_replay_are_identical(tmp_path):
    depth = KalshiDepth(["A"])
    depth.apply(SNAP)
    first = depth.poll(EVENT, SERIES, 100)
    depth.apply(DELTA)
    second = depth.poll(EVENT, SERIES, 103)
    assert KalshiMarket.from_poll(second).snapshot(["A"])["A"].yes_bids == [(0.4, 13)]
    rows = [first, {"v": 1, "at": 102, "frame": DELTA}, second,
            {"v": 1, "at": 104, "frame": {**SNAP, "seq": 3, "msg": {"market_ticker": "A"}}}]
    for offset in [0, 2]:
        path = tmp_path / "stream.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows[offset:]))
        market = KalshiMarket.replay(path)
        if not offset:
            assert market.advance() and market.next_at() == 102
            market.advance_to(101.99)
            assert market.snapshot(["A"])["A"].yes_bids == [(0.4, 10)]
            market.advance_to(102)
            assert market.lag() == pytest.approx(0.01)
        assert market.advance() and market.now() == 103
        assert market.snapshot(["A"])["A"].yes_bids == [(0.4, 13)]
        assert market.advance() and not market.snapshot(["A"])["A"].yes_bids
        assert not market.advance()


def test_missing_update_at_checkpoint_is_detected(tmp_path):
    depth = KalshiDepth(["A"])
    depth.apply(SNAP)
    path = tmp_path / "broken.jsonl"
    with path.open("w") as f:
        KalshiMarket.from_poll(depth.poll(EVENT, SERIES, 100)).write(f)
        depth.apply(DELTA)
        KalshiMarket.from_poll(depth.poll(EVENT, SERIES, 103)).write(f)
    tape = KalshiMarket.replay(path)
    assert tape.advance()
    with pytest.raises(ValueError, match="checkpoint differs"):
        tape.advance()


@pytest.mark.parametrize("bad", [{"sid": 2}, {"seq": 3}, {"msg": {**DELTA["msg"], "delta_fp": "-10.01"}}])
def test_bad_frames_are_rejected(bad):
    depth = KalshiDepth(["A"])
    with pytest.raises(ValueError, match="without snapshot"):
        depth.apply(DELTA)
    depth = KalshiDepth(["A"])
    depth.apply(SNAP)
    with pytest.raises(ValueError):
        depth.apply({**DELTA, **bad})


def test_control_sequence_and_fractional_cancellation():
    depth = KalshiDepth(["A"])
    depth.apply(SNAP)
    assert not depth.apply({"type": "ok", "sid": 1, "seq": 2, "msg": {}})
    for seq, delta in [(3, "-9.98"), (4, "-0.02")]:
        depth.apply({**DELTA, "seq": seq, "msg": {**DELTA["msg"], "delta_fp": delta}})
    assert not KalshiMarket.from_poll(depth.poll(EVENT, SERIES, 103)).snapshot(["A"])["A"].yes_bids
