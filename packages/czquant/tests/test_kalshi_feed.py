import asyncio
import json
from typing import Any, cast

import pytest
from czquant import kalshi_feed
from czquant.kalshi_feed import KalshiWSFeed, LocalBook, OrderBookStore, delta_change, parse_book, snapshot_levels


class _Socket:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def _feed(wanted):
    feed = KalshiWSFeed(OrderBookStore(), credentials=("id", "key"))
    feed._ws, feed.store.stream_since = cast(Any, _Socket()), 0.0
    feed.set_tickers(wanted)
    return feed


def _book(kind, seq, ticker, sid=1, **msg):
    return json.dumps({"type": kind, "sid": sid, "seq": seq, "msg": {"market_ticker": ticker, **msg}})


def _snap(seq, ticker, sid=1):
    return _book("orderbook_snapshot", seq, ticker, sid, yes_dollars_fp=[["0.4000", "5.00"]], no_dollars_fp=[["0.5000", "5.00"]])


def test_quiet_streamed_books_stay_current_until_the_stream_drops(monkeypatch):
    # Dec 15 websocket smoke run: books_fresh fell from 4,581 to 1,715 within two minutes
    # because quiet markets send no messages, so their legs were refused as stale.
    now = [1000.0]
    monkeypatch.setattr(kalshi_feed.time, "time", lambda: now[0])
    store = OrderBookStore()
    store.stream_since = 990.0
    store.snapshot("A", [(0.40, 5)], [(0.55, 5)])
    now[0] = 1100.0
    store.snapshot("B", [(0.40, 5)], [(0.55, 5)])
    now[0] = 1500.0
    assert store.age("A") == 0 and store.skew(["A", "B"]) == 0
    store.stream_since = None  # disconnected: books age from their last message
    assert store.age("A") == 500 and store.skew(["A", "B"]) == 100
    store.stream_since = 1400.0  # reconnected: only books snapshotted since then are live
    assert store.age("A") == 500
    store.snapshot("A", [(0.40, 5)], [(0.55, 5)])
    assert store.age("A") == 0 and store.age("B") == 400


def test_adding_markets_is_not_a_gap_and_a_real_gap_renews_every_market():
    # Message shapes recorded from Kalshi on Dec 16. Each 10-minute refresh added markets; the
    # numbered `ok` reply was not counted, so the next message looked like a gap. The sid was
    # then cancelled but only its first markets renewed, and the rest kept frozen prices.
    feed = _feed(["A", "B"])
    asyncio.run(feed._subscribe(["A"]))
    assert feed.handle(json.dumps({"type": "subscribed", "id": 1, "msg": {"channel": "orderbook_delta", "sid": 1}})) is None
    assert feed.handle(_snap(1, "A")) is None
    asyncio.run(feed._subscribe(["B"]))
    assert feed.handle(json.dumps({"type": "ok", "id": 2, "sid": 1, "seq": 2, "msg": {"market_tickers": ["A", "B"]}})) is None
    assert feed.handle(_snap(3, "B")) is None and feed.gaps == 0

    assert feed.handle(_book("orderbook_delta", 5, "A", side="yes", price_dollars="0.4000", delta_fp="1.00")) == 1
    asyncio.run(feed._resubscribe(1))
    ws: Any = feed._ws
    assert ws.sent[-2]["params"] == {"sids": [1]}
    assert ws.sent[-1]["params"]["market_tickers"] == ["A", "B"]
    assert feed.store.age("A") == feed.store.age("B") == float("inf")  # not tradable until renewed
    # Late messages from the cancelled sid do not bring back a partial book.
    assert feed.handle(_book("orderbook_delta", 6, "A", side="yes", price_dollars="0.4000", delta_fp="1.00")) is None
    assert feed.handle(json.dumps({"type": "unsubscribed", "id": 3, "sid": 1, "seq": 7})) is None
    assert feed.store.age("A") == float("inf")
    feed.handle(json.dumps({"type": "subscribed", "id": 4, "msg": {"channel": "orderbook_delta", "sid": 2}}))
    feed.handle(_snap(1, "A", 2))
    feed.handle(_snap(2, "B", 2))
    assert feed.store.age("A") == feed.store.age("B") == 0 and feed.gaps == 1


def test_markets_added_to_a_cancelled_subscription_or_refused_are_subscribed_again():
    feed = _feed(["A", "B", "C"])
    asyncio.run(feed._subscribe(["A"]))
    feed.handle(json.dumps({"type": "subscribed", "id": 1, "msg": {"channel": "orderbook_delta", "sid": 1}}))
    asyncio.run(feed._subscribe(["B"]))
    asyncio.run(feed._resubscribe(1))  # B's request was still in flight
    feed.handle(json.dumps({"type": "ok", "id": 2, "sid": 1, "seq": 9, "msg": {"market_tickers": ["A", "B"]}}))
    asyncio.run(feed._subscribe(["C"]))
    feed.handle(json.dumps({"type": "error", "id": 5, "msg": {"code": 7, "msg": "Unknown subscription ID"}}))
    assert feed.wanted - feed.subscribed == {"B", "C"}


def test_tops_follow_every_change_and_only_moves_are_flagged():
    b = LocalBook()
    b.snapshot([(0.40, 5), (0.39, 5)], [(0.50, 5)])
    b.moved = False
    b.apply_delta("yes", 0.39, 5)
    b.apply_delta("yes", 0.40, -1)
    b.apply_delta("no", 0.45, 5)
    assert (b.top_yes, b.top_no, b.moved) == (0.40, 0.50, False)
    b.apply_delta("yes", 0.40, -4)
    assert (b.top_yes, b.moved) == (0.39, True)
    b.apply_delta("no", 0.55, 1)
    assert b.top_no == 0.55
    b.apply_delta("yes", 0.39, -10)
    assert b.top_yes == 0.0


def test_the_feed_refuses_to_start_without_a_key():
    with pytest.raises(RuntimeError, match="KALSHI_API_KEY_ID"):
        KalshiWSFeed(OrderBookStore(), (None, None))


def test_dollar_and_legacy_cent_messages_read_the_same():
    assert snapshot_levels({"yes_dollars_fp": [["0.4200", "3.00"]]}, "yes") == snapshot_levels({"yes": [[42, 3]]}, "yes") == [(0.42, 3.0)]
    assert snapshot_levels({}, "no") == []
    assert (delta_change({"side": "no", "price_dollars": "0.4200", "delta_fp": "-3.00"})
            == delta_change({"side": "no", "price": 42, "delta": -3}) == ("no", 0.42, -3.0))


def test_no_bids_become_yes_asks():
    book = parse_book({"yes_dollars": [["0.40", "5"], ["0.41", "2"]], "no_dollars": [["0.55", "7"], ["0.50", "0"]]})
    assert (book.best_bid, book.best_ask, book.yes_asks) == (0.41, 0.45, [(0.45, 7.0)])


def test_paper_fills_are_subtracted_until_the_level_has_been_gone_a_while(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(kalshi_feed.time, "time", lambda: now[0])
    store = OrderBookStore(refill_seconds=300)
    store.snapshot("A", [(0.40, 5)], [(0.55, 5)])
    store.consume("A", "ask", 0.45, 5)
    book = store.book("A")
    assert book is not None and book.yes_asks == [] and book.best_bid == 0.40
    store.delta("A", "no", 0.55, -5)
    now[0] += 300
    store.delta("A", "yes", 0.40, 1)  # absent for refill_seconds: forgotten
    store.delta("A", "no", 0.55, 5)
    book = store.book("A")
    assert book is not None and book.best_ask == 0.45


def test_a_replay_can_supply_the_clock():
    now = [1000.0]
    store = OrderBookStore(refill_seconds=300, now=lambda: now[0])
    store.snapshot("A", [(0.40, 5)], [(0.55, 5)])
    now[0] = 1100.0
    store.snapshot("B", [(0.40, 5)], [(0.55, 5)])
    assert (store.age("A"), store.age("B"), store.skew(["A", "B"])) == (100, 0, 100)
    store.consume("A", "ask", 0.45, 5)
    store.delta("A", "no", 0.55, -5)
    now[0] = 1399.0
    store.delta("A", "yes", 0.40, 1)
    assert store.consumed_qty("A") == 5
    now[0] = 1400.0
    store.delta("A", "yes", 0.40, 1)
    assert store.consumed_qty("A") == 0
