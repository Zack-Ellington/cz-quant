import asyncio
import gzip
import json
import os
from datetime import datetime, timezone
from typing import Any, cast

import pytest

import tape_format as tf
from record import EXCLUDE_SERIES, EventLister, RecordingFeed, discover
from tape_reader import Replayer, best, records, replay

H = 3_600_000_000
T0 = int(datetime(2026, 12, 21, 14, 0, tzinfo=timezone.utc).timestamp() * 1e6)


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, s):
        self.sent.append(json.loads(s))


def make_feed(writer):
    feed = RecordingFeed(writer, credentials=("key-id", object()))
    feed._ws = FakeWS()
    return feed


def snap(sid, seq, ticker, yes, no, ts=1766325600000):
    return json.dumps({"type": "orderbook_snapshot", "sid": sid, "seq": seq,
                       "msg": {"market_ticker": ticker, "ts_ms": ts,
                               "yes_dollars_fp": [[str(p), str(q)] for p, q in yes],
                               "no_dollars_fp": [[str(p), str(q)] for p, q in no]}})


def delta(sid, seq, ticker, side, price, d, ts=1766325600100):
    return json.dumps({"type": "orderbook_delta", "sid": sid, "seq": seq,
                       "msg": {"market_ticker": ticker, "ts_ms": ts, "side": side,
                               "price_dollars": str(price), "delta_fp": str(d)}})


def subscribed(cid, sid, seq):
    return json.dumps({"type": "subscribed", "id": cid, "sid": sid, "seq": seq, "msg": {"channel": "orderbook_delta", "sid": sid}})


def test_frames_with_newlines_stay_one_line(tmp_path):
    # Kalshi's frames end with a newline (seen on the live socket, 2026-12-21).
    w = tf.TapeWriter(tmp_path)
    feed = make_feed(w)
    feed._cmd_tickers[1] = ["A"]
    run_messages(feed, [subscribed(1, 1, 1) + "\n", snap(1, 2, "A", [(0.4, 1)], [], ts=None) + "\n",
                        json.dumps({"type": "orderbook_delta", "sid": 1, "seq": 3, "msg": {
                            "market_ticker": "A", "side": "yes", "price_dollars": "0.41", "delta_fp": "2"}}, indent=1)])
    w.close()
    recs = all_records(tmp_path)
    assert [r["type"] for r in recs] == ["snapshot", "delta"]
    assert recs[0]["ts_exchange"] is None and recs[1]["payload"]["msg"]["price_dollars"] == "0.41"


def run_messages(feed, msgs):
    async def go():
        for raw in msgs:
            gap = feed.handle(raw)
            if gap is not None:
                await feed._resubscribe(gap)
    asyncio.run(go())


def all_records(root):
    return list(records(root, 0, 4e9))


def test_schema_round_trip(tmp_path):
    w = tf.TapeWriter(tmp_path)
    recs = [tf.record("delta", "A", {"type": "orderbook_delta", "sid": 1, "seq": 7,
                                     "msg": {"side": "yes", "price_dollars": "0.42", "delta_fp": "-3"}},
                      ts_local=T0 + 5, ts_exchange=1766325600123),
            tf.record("gap", "A", {"sid": 1}, ts_local=T0 + 6),
            tf.record("disconnect", None, {}, ts_local=T0 + 7)]
    for r in recs:
        w.write(r)
    w.close()
    assert sorted(p.name for p in (tmp_path / "2026-12-21").iterdir()) == ["14.jsonl.gz"]
    back = all_records(tmp_path)
    assert back == recs
    assert set(back[0]) == {"v", "ts_local", "ts_exchange", "ticker", "type", "payload"}
    # The recorder's fast path writes the same record shape with the frame verbatim.
    frame = json.dumps(recs[0]["payload"])
    w2 = tf.TapeWriter(tmp_path / "raw")
    w2.write_line(T0 + 5, tf.raw_line(T0 + 5, 1766325600123, "A", "delta", frame))
    w2.close()
    assert all_records(tmp_path / "raw") == [recs[0]]
    with pytest.raises(AssertionError):
        tf.record("bogus", None, {})


def test_hour_rotation_writes_checkpoint(tmp_path):
    calls = []
    w = tf.TapeWriter(tmp_path, on_rotate=lambda ts: calls.append(ts) or [tf.record("meta", None, {"hour": ts}, ts_local=ts)])
    w.write(tf.record("gap", "A", {}, ts_local=T0 + 1))
    w.write(tf.record("gap", "A", {}, ts_local=T0 + H + 1))
    w.close()
    assert calls == [T0 + 1, T0 + H + 1]
    assert sorted(p.name for p in (tmp_path / "2026-12-21").iterdir()) == ["14.jsonl.gz", "15.jsonl.gz"]
    assert [r["type"] for r in all_records(tmp_path)] == ["meta", "gap", "meta", "gap"]


def test_replay_rebuilds_live_store(tmp_path):
    w = tf.TapeWriter(tmp_path)
    feed = make_feed(w)
    feed._cmd_tickers[1] = ["A", "B"]
    msgs = [subscribed(1, 1, 1),
            snap(1, 2, "A", [(0.40, 10), (0.38, 5)], [(0.55, 7)]),
            snap(1, 3, "B", [(0.10, 1)], [(0.85, 4), (0.80, 2)]),
            delta(1, 4, "A", "yes", 0.41, 3),
            delta(1, 5, "A", "yes", 0.40, -10),
            delta(1, 6, "B", "no", 0.86, 2),
            delta(1, 7, "B", "no", 0.85, -4)]
    run_messages(feed, msgs)
    w.close()
    rp = Replayer()
    for r in all_records(tmp_path):
        rp.apply(r)
    assert set(rp.books) == set(feed.store.books) == {"A", "B"}
    for t in ("A", "B"):
        assert rp.books[t].yes == feed.store.books[t].yes
        assert rp.books[t].no == feed.store.books[t].no
        assert (rp.books[t].top_yes, rp.books[t].top_no) == (feed.store.books[t].top_yes, feed.store.books[t].top_no)
    assert best(rp.books["A"]) == (0.41, 0.45)
    deltas = [r for r in all_records(tmp_path) if r["type"] == "delta"]
    assert deltas[0]["ts_exchange"] == 1766325600100 and deltas[0]["payload"]["seq"] == 4
    assert deltas[0]["payload"] == json.loads(msgs[3])  # the frame, verbatim


def test_replay_from_mid_range_uses_hour_checkpoint(tmp_path):
    books = {}

    def checkpoint(ts):
        return [tf.record("checkpoint", t, {"yes": sorted(y.items()), "no": sorted(n.items())}, ts_local=ts)
                for t, (y, n) in books.items()]

    w = tf.TapeWriter(tmp_path, on_rotate=checkpoint)
    w.write(tf.record("snapshot", "A", {"msg": {"yes_dollars_fp": [["0.30", "5"]], "no_dollars_fp": []}}, ts_local=T0 + 1))
    books["A"] = ({0.30: 5.0}, {})
    w.write(tf.record("delta", "A", {"msg": {"side": "no", "price_dollars": "0.60", "delta_fp": "2"}}, ts_local=T0 + H + 10))
    w.close()
    out = list(replay(tmp_path, (T0 + H + 5) / 1e6, (T0 + 2 * H) / 1e6, {"A"}))
    assert len(out) == 1  # the checkpoint is applied silently, then the delta is yielded
    ts, ticker, book, _ = out[0]
    assert (ts, ticker, book.yes, book.no) == (T0 + H + 10, "A", {0.30: 5.0}, {0.60: 2.0})


def test_gap_is_recorded_and_book_dropped(tmp_path):
    w = tf.TapeWriter(tmp_path)
    feed = make_feed(w)
    feed.wanted = {"A"}
    feed._cmd_tickers[1] = ["A"]
    run_messages(feed, [subscribed(1, 1, 1),
                        snap(1, 2, "A", [(0.40, 10)], [(0.55, 7)]),
                        delta(1, 4, "A", "yes", 0.41, 3),   # seq 3 lost
                        delta(1, 5, "A", "yes", 0.42, 3)])  # on the cancelled sid: ignored
    w.close()
    types = [(r["type"], r["ticker"]) for r in all_records(tmp_path)]
    assert types == [("snapshot", "A"), ("gap", "A"), ("resubscribe", "A")]
    assert "A" not in feed.store.books
    assert [m["cmd"] for m in feed._ws.sent] == ["unsubscribe", "subscribe"]
    rp = Replayer()
    for r in all_records(tmp_path):
        rp.apply(r)
    assert "A" not in rp.books


def test_disconnect_and_connect_are_recorded(tmp_path):
    w = tf.TapeWriter(tmp_path)
    feed = make_feed(w)
    feed.store.stream_since = 1.0
    feed.store.stream_since = 2.0  # still up: no event
    feed.store.stream_since = None
    w.close()
    assert [r["type"] for r in all_records(tmp_path)] == ["connect", "disconnect"]


def test_retention_prunes_old_days(tmp_path):
    for d in ("2026-09-01", "2026-09-22", "2026-09-23", "2026-12-21"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "00.jsonl.gz").write_bytes(b"")
    (tmp_path / "notes").mkdir()
    removed = tf.prune(tmp_path, 90, today=datetime(2026, 12, 21, tzinfo=timezone.utc))
    assert [p.name for p in removed] == ["2026-09-01", "2026-09-22"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-09-23", "2026-12-21", "notes"]


def test_atomic_writes_and_crash_recovery(tmp_path):
    w = tf.TapeWriter(tmp_path)
    for i in range(100):
        w.write(tf.record("gap", "A", {"i": i}, ts_local=T0 + i))
    w.flush()
    # Nothing is published while the hour is open, so readers never see half a file.
    assert all_records(tmp_path) == []
    part = tmp_path / "2026-12-21" / "14.jsonl.gz.part"
    assert part.exists()
    # Crash: the process dies mid-write, leaving a truncated gzip stream.
    w._gz.write(b'{"v":1,"ts_local":1,"half a line')
    w._gz.flush()
    w._raw.close()  # the process is gone; its handle with it
    os.truncate(part, part.stat().st_size - 3)
    recovered = tf.recover(tmp_path)
    assert [p.name for p in recovered] == ["14.jsonl.gz"]
    assert not part.exists()
    assert [r["payload"]["i"] for r in all_records(tmp_path)] == list(range(100))
    with gzip.open(recovered[0]) as f:
        f.read()  # a whole, valid gzip file


def test_restart_in_same_hour_adds_sibling(tmp_path):
    for i in range(2):
        w = tf.TapeWriter(tmp_path)
        w.write(tf.record("gap", "A", {"run": i}, ts_local=T0 + i))
        w.close()
    assert sorted(p.name for p in (tmp_path / "2026-12-21").iterdir()) == ["14.1.jsonl.gz", "14.jsonl.gz"]
    assert [r["payload"]["run"] for r in all_records(tmp_path)] == [0, 1]


class FakeClient:
    def iter_open_events(self, series_ticker=None):
        if series_ticker == "KXEXTRA":
            yield {"series_ticker": "KXEXTRA", "markets": [{"ticker": "X1", "status": "active"}]}
            return
        yield {"series_ticker": "KXPRES", "category": "Politics", "mutually_exclusive": True,
               "markets": [{"ticker": "P1", "status": "active"}, {"ticker": "P2", "status": "active"},
                           {"ticker": "P3", "status": "closed"}]}
        yield {"series_ticker": "KXNBAGAME", "category": "Sports", "mutually_exclusive": True,
               "markets": [{"ticker": "G1", "status": "active"}, {"ticker": "G2", "status": "active"}]}
        yield {"series_ticker": "KXRAIN", "category": "Climate", "mutually_exclusive": False,
               "markets": [{"ticker": "R1", "status": "active"}, {"ticker": "R2", "status": "active"}]}


def test_event_lister_follows_every_page_and_paces_itself(monkeypatch):
    calls, naps = [], []

    class Api:
        def get(self, path, params):
            calls.append((path, dict(params)))
            return {"events": [{"n": len(calls)}], "cursor": "next" if len(calls) == 1 else ""}

    monkeypatch.setattr("record.time.sleep", naps.append)
    assert list(EventLister(cast(Any, Api()), 2.0).iter_open_events("KXFED")) == [{"n": 1}, {"n": 2}]
    assert [p.get("cursor") for _, p in calls] == [None, "next"]
    assert all(path == "/events" and p["series_ticker"] == "KXFED" for path, p in calls)
    assert naps == [0.5]


def test_discover_matches_sum_check_universe():
    c = cast(Any, FakeClient())
    assert discover(c, EXCLUDE_SERIES, [], set()) == {"P1", "P2"}
    assert discover(c, EXCLUDE_SERIES, ["KXEXTRA"], set()) == {"P1", "P2", "X1"}
    assert discover(c, EXCLUDE_SERIES, [], {"Sports"}) == set()


def test_free_space_guard_deletes_oldest_then_stops(tmp_path):
    from types import SimpleNamespace

    for d in ("2026-12-19", "2026-12-20", "2026-12-21"):
        (tmp_path / d).mkdir()
    free = {"n": 1}

    def usage(_):  # each deleted day frees one unit
        return SimpleNamespace(free=free["n"] + 3 - len(list(tmp_path.iterdir())))

    removed, ok = tf.free_space_guard(tmp_path, 2, usage=usage)
    assert ([p.name for p in removed], ok) == (["2026-12-19"], True)
    removed, ok = tf.free_space_guard(tmp_path, 10, usage=usage)
    assert ([p.name for p in removed], ok) == (["2026-12-20"], False)
    assert [p.name for p in tmp_path.iterdir()] == ["2026-12-21"]  # today is never deleted
