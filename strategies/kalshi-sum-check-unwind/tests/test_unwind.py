import asyncio
import json
import threading
from decimal import Decimal
from typing import Any

import httpx
import paper_ws
import pytest
import unwind
from czquant import Broker, Store
from czquant.basket import leg_cost, trade_pnls, unwind_orders
from paper_ws import Quote
from pricing import Book
from unwind import UnwindConfig, UnwindEngine


@pytest.fixture(autouse=True)
def prevent_real_http(monkeypatch):
    def unexpected_request(self, request):
        pytest.fail(f"Unexpected HTTP request to {request.url.host}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", unexpected_request)


def order(ticker, side, price):
    return {"ticker": ticker, "side": side, "count": "106", "price": price,
            "time_in_force": "immediate_or_cancel", "self_trade_prevention_type": "taker_at_cross"}


def result(filled, levels=(), fee="0"):
    return {"status": "filled" if filled else "canceled", "filled": str(filled), "fee": fee,
            "evidence": {"levels": [[str(p), str(q)] for p, q in levels]}}


def test_brewers_rays_sells_the_lone_rays_leg():
    # 2026-10-28: Milwaukee at 0.85 missed, Tampa Bay filled 106 at 0.14 plus a $0.45 fee.
    orders = [order("MIL", "bid", "0.85"), order("TB", "bid", "0.14")]
    out = unwind_orders(orders, [result(0), result(106, [(0.14, 106)], "0.45")], slippage=0.10)
    assert len(out) == 1
    o = out[0]
    # Break-even is 15.29 / 106 = 0.1442; the floor is 0.10 below that.
    assert (o["ticker"], o["side"], o["count"], o["price"], o["reduce_only"]) == ("TB", "ask", "106", "0.04", True)


def test_complete_sets_are_kept_and_no_legs_are_bought_back_higher():
    orders = [order("A", "ask", "0.30"), order("B", "ask", "0.70"), order("C", "ask", "0.10")]
    results = [result(106, [(0.30, 106)]), result(40, [(0.70, 40)]), result(106, [(0.10, 106)])]
    out = {o["ticker"]: o for o in unwind_orders(orders, results, slippage=0.05)}
    assert set(out) == {"A", "C"} and out["A"]["count"] == out["C"]["count"] == "66"
    # NO on A cost 0.70; it is closed by buying YES back at no more than 0.30 + 0.05.
    assert (out["A"]["side"], out["A"]["price"]) == ("bid", "0.35")


def test_repair_retries_the_unsold_remainder_and_records_it(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path))
    store = Store(tmp_path)
    store.create_pool("unwind", "kalshi")
    store.create_portfolio("basket", ["unwind"])
    engine = UnwindEngine(UnwindConfig(unwind_delay=0), portfolio="basket")
    engine.universe = {"E": {"eligible": False, "tickers": ["MIL", "TB"]}}
    sent = []

    async def submit(pending, context):
        sent.append([(o["ticker"], o["count"]) for o in pending])
        return [result(60 if len(sent) == 1 else o["count"]) for o in pending]

    monkeypatch.setattr(engine, "submit_legs", submit)
    monkeypatch.setattr(engine, "_held", lambda o: 10**6)
    q = Quote("E", "long", 106, 0, 0, 0, 106, 0, 0, 1, 0, 0, 0, [])
    orders = [order("MIL", "bid", "0.85"), order("TB", "bid", "0.14")]
    asyncio.run(engine.repair(q, {"trade_id": "t"}, orders, [result(0), result(106, [(0.14, 106)], "0.45")]))
    assert sent == [[("TB", "106")], [("TB", "46")]]
    record = [e["data"] for e in store.events() if e["data"].get("kind") == "basket_unwind"][-1]
    assert record["complete"] and record["legs"] == [{"ticker": "TB", "excess": 106, "sold": 106}]
    assert engine.broker.state() and unwind.UnwindEngine.strategy == "kalshi_sum_check_unwind"


def _engine(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path))
    store = Store(tmp_path)
    store.create_pool("unwind", "kalshi")
    store.create_portfolio("basket", ["unwind"])
    return store, UnwindEngine(UnwindConfig(unwind_delay=0), portfolio="basket")


def test_pricing_nets_the_depth_the_paper_venue_already_gave_us(tmp_path, monkeypatch):
    # Oct-Nov runs: every leg the venue refused still showed its price in the book. The
    # venue had netted our earlier fills from that level; the engine had not, so it sized
    # baskets on depth the venue would refuse.
    store, engine = _engine(tmp_path, monkeypatch)
    engine.store.snapshot("T", yes=[(0.40, 50)], no=[(0.55, 100)])  # YES ask 0.45 x 100
    book = engine.store.book("T")
    assert book is not None and book.yes_asks == [(0.45, 100)]
    store.db.execute("""CREATE TABLE consumed (portfolio TEXT, market TEXT, side TEXT, price TEXT,
                        quantity TEXT, absent_since REAL, PRIMARY KEY(portfolio,market,side,price))""")
    store.db.execute("INSERT INTO consumed VALUES ('unwind','T','no','0.55','70',NULL)")
    store.db.execute("INSERT INTO consumed VALUES ('other','T','no','0.55','30',NULL)")
    engine._resume()
    book = engine.store.book("T")
    assert book is not None and book.yes_asks == [(0.45, 30)]


def test_each_gap_records_how_long_it_lasted(tmp_path, monkeypatch):
    store, engine = _engine(tmp_path, monkeypatch)
    q = Quote("E", "long", 10, 9, 0, 9, 10, 1, 1, 1, 0, 1, 5.0, [])
    engine._opp_seen(q)
    engine._opp_seen(Quote("E", "long", 12, 10, 0, 10, 12, 2, 2, 1, 0, 2, 6.0, []))
    engine.episodes["E"]["start"] -= 1.5
    engine._opp_gone("E", "no_edge")
    engine._opp_gone("E", "no_edge")  # already closed: nothing more is written
    rows = [e["data"] for e in store.events() if e["data"].get("kind") == "opportunity_closed"]
    assert len(rows) == 1
    r = rows[0]
    assert r["event"] == "E" and r["evals"] == 2 and r["best_net"] == 2 and r["sets"] == 12
    assert 1.5 <= r["seconds"] < 3 and r["ended_by"] == "no_edge" and r["traded"] is False


def test_quiet_streamed_books_stay_current_until_the_stream_drops(monkeypatch):
    # Dec 15 websocket smoke run: books_fresh fell from 4,581 to 1,715 within two minutes
    # because quiet markets send no messages, so their legs were refused as stale.
    import feeds
    from feeds import OrderBookStore
    now = [1000.0]
    monkeypatch.setattr(feeds.time, "time", lambda: now[0])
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


def _repair(engine, monkeypatch, held, fill, results, prices):
    """Run repair() against a venue that fills `fill(ticker, nth_try, count)`; returns the orders sent."""
    sent = []

    async def submit(pending, context):
        out = []
        for o in pending:
            sent.append((o["ticker"], o["count"], o["price"]))
            got = fill(o["ticker"], context["attempt"], Decimal(o["count"]))
            held[o["ticker"]] -= got
            out.append(result(got))
        return out

    monkeypatch.setattr(engine, "submit_legs", submit)
    monkeypatch.setattr(engine, "_held", lambda o: held[o["ticker"]])
    q = Quote("E", "long", 106, 0, 0, 0, 106, 0, 0, 1, 0, 0, 0, [])
    orders = [order(t, "bid", p) for t, p in prices.items()]
    asyncio.run(engine.repair(q, {"trade_id": "t"}, orders, results))
    return sent


def test_a_refused_leg_neither_stops_the_trader_nor_hides_the_other_sales(tmp_path, monkeypatch):
    # Dec 15 01:43 on the VM: the broker raised on one sell-back and the whole process stopped.
    # The other legs' sales must still count, or the next try sells into complete sets.
    store, engine = _engine(tmp_path, monkeypatch)
    held = {"B": Decimal(155), "C": Decimal(70)}  # B: 49 in complete sets plus this basket's 106

    def fill(ticker, attempt, count):
        if ticker == "C" and attempt == 1:
            raise ValueError("reduce-only quantity exceeds unreserved holdings in this cash pool")
        return count

    sent = _repair(engine, monkeypatch, held, fill,
                   [result(0), result(106, [(0.14, 106)]), result(106, [(0.20, 106)])],
                   {"A": "0.60", "B": "0.14", "C": "0.20"})
    assert [(t, n) for t, n, _ in sent] == [("B", "106"), ("C", "70"), ("C", "70")]
    assert held == {"B": 49, "C": 0}
    record = [e["data"] for e in store.events() if e["data"].get("kind") == "basket_unwind"][-1]
    assert record["legs"] == [{"ticker": "B", "excess": 106, "sold": 106}, {"ticker": "C", "excess": 106, "sold": 70}]
    assert not record["complete"]


def test_fractional_fills_are_sold_back_exactly(tmp_path, monkeypatch):
    # Dec 15: 0.91 of 31 sold was counted as 0, so the next try asked for 31 with 30.09 held.
    # A 0.77 fill was later rounded up to 1 and took 0.23 from a complete set.
    _store, engine = _engine(tmp_path, monkeypatch)
    held = {"B": Decimal(31), "C": Decimal("49.77")}
    sent = _repair(engine, monkeypatch, held,
                   lambda t, attempt, n: Decimal("0.91") if (t, attempt) == ("B", 1) else n,
                   [result(0), result(31, [(0.012, 31)]), result("0.77", [(0.022, 0.77)])],
                   {"A": "0.30", "B": "0.012", "C": "0.022"})
    assert [(t, n) for t, n, _ in sent] == [("B", "31"), ("C", "0.77"), ("B", "30.09")]
    assert held == {"B": 0, "C": 49}


def test_legs_worth_less_than_a_cent_can_be_sold_back():
    # Dec 15-16: the floor was 1 cent, so hundreds of 0.2-0.8 cent legs with bids stayed open.
    out = unwind_orders([order("A", "bid", "0.30"), order("B", "bid", "0.004"), order("C", "ask", "0.996")],
                        [result(0), result(87, [(0.004, 87)]), result(87, [(0.996, 87)])], slippage=0.10)
    assert [(o["ticker"], o["side"], o["price"]) for o in out] == [("B", "ask", "0.001"), ("C", "bid", "0.999")]


class _Socket:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def _feed(wanted):
    from feeds import KalshiWSFeed, OrderBookStore
    feed = KalshiWSFeed(OrderBookStore(), credentials=("id", "key"))
    feed._ws, feed.store.stream_since = _Socket(), 0.0  # pyright: ignore[reportAttributeAccessIssue]
    feed.set_tickers(wanted)
    return feed


def _book(kind, seq, ticker, sid=1, **msg):
    return json.dumps({"type": kind, "sid": sid, "seq": seq, "msg": {"market_ticker": ticker, **msg}})


def _snap(seq, ticker, sid=1):
    return _book("orderbook_snapshot", seq, ticker, sid, yes_dollars_fp=[["0.4000", "5.00"]], no_dollars_fp=[["0.5000", "5.00"]])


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


# -- price change to order ---------------------------------------------------

def _two_legs(tmp_path, monkeypatch, **cfg):
    """An engine on a fake stream watching one two-outcome event, with no gap: asks sum to 1.02."""
    import time
    store, engine = _engine(tmp_path, monkeypatch)
    engine.venue.rest = _Rest()
    for k, v in {"latency": 0.0, "min_net": 0.1, "max_apr": None, "min_gap_age": 0.0, "max_feed_lag": 1e12, **cfg}.items():
        setattr(engine.cfg, k, v)
    engine.universe = {"E": {"title": "t", "category": "c", "class": "EXHAUSTIVE", "numeric": True, "eligible": True, "tickers": ["A", "B"],
                             "settle_ts": time.time() + 86400, "fee_type": "quadratic", "fee_mult": 1.0}}
    engine.ticker_event = {"A": "E", "B": "E"}
    feed = _feed(["A", "B"])
    feed.store = engine.store
    engine.feed, engine.store.stream_since = feed, 0.0
    sent = []

    def send(order, legs_at, recorded=None, context=None, place=None):
        sent.append(order)
        return result(order["count"], [(order["price"], order["count"])])

    monkeypatch.setattr(engine, "_send_leg", send)
    engine.store.snapshot("A", [(0.39, 100)], [(0.59, 100)])  # ask 0.41
    engine.store.snapshot("B", [(0.59, 100)], [(0.39, 100)])  # ask 0.61
    return store, engine, sent


def _delta(feed, ticker, side, price, delta, at, seq):
    feed._seq[1] = seq - 1
    feed.handle(_book("orderbook_delta", seq, ticker, side=side, price_dollars=str(price), delta_fp=str(delta), ts_ms=at * 1000))


def test_tops_follow_every_change_and_only_moves_are_flagged():
    from feeds import LocalBook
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


def test_the_first_check_never_hides_a_basket_the_full_evaluation_would_take(tmp_path, monkeypatch):
    import random
    _, engine, _ = _two_legs(tmp_path, monkeypatch)
    rng, found = random.Random(7), 0
    for _ in range(3000):
        for t in "AB":
            mid = rng.randint(30, 70)
            engine.store.snapshot(t, [((mid - rng.randint(0, 3)) / 100, rng.randint(1, 300))] if rng.random() > .05 else [],
                                  [((100 - mid - rng.randint(0, 3)) / 100, rng.randint(1, 300))] if rng.random() > .05 else [])
        q, _why = engine.evaluate("E", max_capital=200)
        found += q is not None
        assert q is None or "E" in engine.near
        assert ("E" in engine.near) == engine._possible("E")
    assert found > 100


def test_only_a_possible_gap_wakes_the_evaluator(tmp_path, monkeypatch):
    _, engine, _ = _two_legs(tmp_path, monkeypatch)
    engine.wake.clear()
    engine.store.delta("A", "yes", 0.38, 50)
    assert not engine.wake.is_set() and not engine.dirty
    engine.store.delta("A", "no", 0.65, 100)  # A's ask drops to 0.35: 0.35 + 0.61 < 1
    assert engine.wake.is_set() and engine.dirty == {"E"} and "E" in engine.woke


def test_a_gap_left_by_a_half_received_sweep_is_not_traded(tmp_path, monkeypatch):
    # Dec 16 20:43: a sweep took both players' quotes 4 ms apart; the trader saw the first leg
    # move, re-checked on the same books and sent orders for a quote that was already gone.
    import time
    _store, engine, sent = _two_legs(tmp_path, monkeypatch)

    async def go():
        now = time.time()
        _delta(engine.feed, "A", "no", 0.65, 100, now, 1)
        pending = asyncio.create_task(engine._allocate())
        await asyncio.sleep(0.01)
        _delta(engine.feed, "B", "no", 0.39, -100, now + 0.004, 2)  # the second leg's quote was taken
        _delta(engine.feed, "B", "no", 0.34, 100, now + 1, 3)
        await pending
    asyncio.run(go())
    assert sent == [] and engine.counters["recheck_failed"] == 1 and "E" not in engine.opps
    assert engine.cooldown_until.get("E") is None  # a real gap right after it can still trade


def test_a_gap_that_survives_the_recheck_trades_and_records_its_timing(tmp_path, monkeypatch):
    import time
    store, engine, sent = _two_legs(tmp_path, monkeypatch)

    async def go():
        now = time.time()
        _delta(engine.feed, "A", "no", 0.65, 100, now - 0.005, 1)
        pending = asyncio.create_task(engine._allocate())
        await asyncio.sleep(0.01)
        _delta(engine.feed, "C", "no", 0.10, 1, now + 1, 2)  # another market shows the feed is current
        await pending
    asyncio.run(go())
    assert sorted(o["ticker"] for o in sent) == ["A", "B"]
    kinds = [e["data"]["kind"] for e in store.events() if e["type"] == "observation"]
    assert kinds.index("basket_execution") < kinds.index("opportunity")  # diagnostics wait for the order
    t = [e["data"] for e in store.events() if e["data"].get("kind") == "basket_execution"][-1]["timing_ms"]
    assert t["exchange"] < t["received"] <= 0 < t["confirmed"] <= t["send"] <= t["recorded"]
    assert {o["status"] for o in engine.broker.orders()} == {"pending"}  # recorded before they were sent


def test_no_order_while_the_feed_is_behind(tmp_path, monkeypatch):
    import time
    _, engine, sent = _two_legs(tmp_path, monkeypatch, confirm_timeout=0.02)
    _delta(engine.feed, "A", "no", 0.65, 100, time.time() - 3, 1)
    asyncio.run(engine._allocate())
    assert sent == [] and engine.counters["feed_behind"] == 1 and "E" in engine.opps  # kept for another try


def test_a_gap_is_timed_to_the_price_that_closed_it_not_to_the_next_evaluation(tmp_path, monkeypatch):
    import time
    store, engine, _ = _two_legs(tmp_path, monkeypatch)
    engine._opp_seen(Quote("E", "long", 10, 9, 0, 9, 10, 1, 1, 1, 0, 1, 5.0, []))
    engine.store.delta("A", "yes", 0.39, 1)
    engine._check("E")  # prices no longer beat $1
    time.sleep(0.1)  # the evaluator was busy placing an order
    engine._opp_gone("E", "no_edge")
    assert [e["data"] for e in store.events() if e["data"].get("kind") == "opportunity_closed"][-1]["seconds"] < 0.05


def test_leg_threads_are_ready_before_the_first_basket(tmp_path, monkeypatch):
    _, engine = _engine(tmp_path, monkeypatch)
    opened = []
    real = paper_ws.Broker
    monkeypatch.setattr(paper_ws, "Broker", lambda *a, **k: opened.append(1) or real(*a, **k))
    engine._warm_legs()
    assert len(opened) == paper_ws.LEG_WORKERS + 1  # and the basket recorder
    engine._leg_pool.submit(engine._leg_broker).result()
    engine._recorder.submit(engine._leg_broker).result()
    assert len(opened) == paper_ws.LEG_WORKERS + 1


# -- paper fills from the stream ---------------------------------------------

class _Rest:
    def __init__(self, status="active"):
        self.calls, self.status = [], status

    def book(self, ticker):
        self.calls.append(("book", ticker))
        return {"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}

    def market(self, ticker):
        self.calls.append(("market", ticker))
        return {"ticker": ticker, "status": self.status, "series_ticker": "S"}

    def get(self, path, params=None):
        assert params is not None
        self.calls.append((path, params["tickers"]))
        return {"markets": [{"ticker": t, "status": self.status, "series_ticker": "S"} for t in params["tickers"].split(",")]}


def _stream_engine(tmp_path, monkeypatch, latency=0.1, status="active"):
    store, engine, _ = _two_legs(tmp_path, monkeypatch)
    monkeypatch.setattr(engine, "_send_leg", type(engine)._send_leg.__get__(engine))  # the real one
    engine.venue.rest = _Rest(status)
    engine.venue.series = {"S": {"fee_type": "quadratic", "fee_multiplier": 1}}
    engine.broker.adapter.latency = latency
    engine.store.exchange_ts = 1e12  # the stream is current
    return store, engine


def _trade(engine, during=None):
    async def go():
        engine.store.delta("A", "no", 0.65, 100)  # 0.35 + 0.61 < 1
        pending = asyncio.create_task(engine._allocate())
        if during:
            await asyncio.sleep(0.1)
            during()
        await pending
    asyncio.run(go())


def test_a_basket_fills_on_streamed_books_with_one_status_request(tmp_path, monkeypatch):
    store, engine = _stream_engine(tmp_path, monkeypatch)
    _trade(engine)
    assert engine.venue.rest.calls == [("/markets", "B,A")]  # in sending order
    assert engine.venue.reads == {"stream": 2, "rest": 0}
    done = [e["data"] for e in store.events() if e["data"].get("kind") == "basket_execution"][-1]
    assert [o["status"] for o in done["outcomes"]] == ["filled", "filled"]
    books = [e["data"]["book"] for e in store.events() if e["type"] == "market"]
    assert {b["source"] for b in books} == {"stream"} and ["0.6500", "100.00"] in books[0]["orderbook_fp"]["no_dollars"] + books[1]["orderbook_fp"]["no_dollars"]


def test_a_quote_that_goes_while_the_order_is_in_flight_is_missed(tmp_path, monkeypatch):
    store, engine = _stream_engine(tmp_path, monkeypatch, latency=0.3)
    _trade(engine, during=lambda: engine.store.delta("B", "no", 0.39, -100))
    done = [e["data"] for e in store.events() if e["data"].get("kind") == "basket_execution"][-1]
    assert {o["ticker"]: o["status"] for o in done["outcomes"]} == {"A": "filled", "B": "canceled"}


def test_a_closed_market_never_fills(tmp_path, monkeypatch):
    store, engine = _stream_engine(tmp_path, monkeypatch, status="closed")
    _trade(engine)
    done = [e["data"] for e in store.events() if e["data"].get("kind") == "basket_execution"][-1]
    assert {o["filled"] for o in done["outcomes"]} == {"0"}


def test_fills_use_rest_whenever_the_stream_cannot_be_trusted(monkeypatch):
    import time

    import stream_venue
    from feeds import OrderBookStore
    monkeypatch.setattr(stream_venue, "CATCH_UP_SECONDS", 0.01)
    venue = stream_venue.StreamVenue(_Rest())
    assert venue.book("A")["source"] == "rest"  # no stream yet
    venue.store = store = OrderBookStore()
    store.snapshot("A", [(0.40, 5)], [(0.55, 5)])
    assert venue.book("A")["source"] == "rest"  # disconnected
    store.stream_since, store.exchange_ts = 0.0, time.time() - 5
    assert venue.book("A")["source"] == "rest"  # behind the order's arrival
    store.exchange_ts = time.time() + 5
    assert venue.book("A")["source"] == "stream"
    assert venue.book("B")["source"] == "rest"  # not held
    assert "B" not in store.books


def test_a_failed_status_request_leaves_each_leg_to_ask_for_itself(monkeypatch):
    from stream_venue import StreamVenue
    rest = _Rest()
    venue = StreamVenue(rest)
    monkeypatch.setattr(rest, "get", lambda *a, **k: 1 / 0)
    venue.prefetch(["A"])
    assert venue.market("A")["status"] == "active" and rest.calls == [("market", "A")]


def _tx(tid, reason, cash, market, side, delta, price):
    return {"type": "transaction", "record_id": f"{tid}{reason}{market}{delta}", "data": {
        "reason": reason, "cash_delta": cash, "context": {"trade_id": tid},
        "legs": [{"market": market, "side": side, "quantity_delta": delta, "price": price}]}}


def test_overlapping_baskets_keep_their_own_results():
    # Matsuoka vs Mukund, 2026-12-17: basket b sold 4 back out of basket a's older lot.
    events = [_tx("a", "fill", "-7.11", "MAT", "yes", "14", "0.49"), _tx("a", "fill", "-6.55", "MUK", "yes", "14", "0.45"),
              _tx("b", "fill", "-8.63", "MAT", "yes", "17", "0.49"), _tx("b", "fill", "-6.21", "MUK", "yes", "13", "0.46"),
              _tx("b", "fill", "1.65", "MAT", "yes", "-4", "0.43"),
              _tx("a", "settlement", "10", "MAT", "yes", "-10", "1"), _tx("b", "settlement", "17", "MAT", "yes", "-17", "1")]
    assert trade_pnls(events) == {}  # the losing market is not settled yet
    events += [_tx("a", "settlement", "0", "MUK", "yes", "-14", "0"), _tx("b", "settlement", "0", "MUK", "yes", "-13", "0")]
    assert trade_pnls(events) == {"a": Decimal("0.34"), "b": Decimal("-0.19")}


def test_results_for_no_contracts_and_full_sell_backs():
    events = [_tx("n", "fill", "-17.12", "P", "no", "201", "0.08"), _tx("n", "fill", "13.15", "P", "no", "-201", "0.07"),
              _tx("h", "fill", "-6", "Q", "no", "10", "0.6"), _tx("h", "settlement", "10", "Q", "no", "-10", "1")]
    assert trade_pnls(events) == {"n": Decimal("-3.97"), "h": Decimal("4")}


def test_a_complete_basket_that_really_loses_still_halts(tmp_path, monkeypatch):
    _store, engine = _engine(tmp_path, monkeypatch)
    context = {"trade_id": "x", "intended_legs": [{"ticker": "A", "contract": "YES", "qty": 5}]}
    rows = [_tx("x", "fill", "-3", "A", "yes", "5", "0.6"), _tx("x", "settlement", "0", "A", "yes", "-5", "0")]
    for row in rows:
        row["data"]["context"] = context
    monkeypatch.setattr(paper_ws, "active_events", lambda events: rows)
    engine._resume()
    assert engine.halted == "settled trade x lost $3.00"


def _trade_once(engine, fill_b):
    import time

    def send(order, legs_at, recorded=None, context=None, place=None):
        n = order["count"] if order["ticker"] == "A" or fill_b else 0
        return result(n, [(order["price"], n)] if n else [])

    engine._send_leg = send
    engine.repair = lambda *a: asyncio.sleep(0)

    async def go():
        now = time.time()
        _delta(engine.feed, "A", "no", 0.65, 100, now - 0.005, 1)
        pending = asyncio.create_task(engine._allocate())
        await asyncio.sleep(0.01)
        _delta(engine.feed, "C", "no", 0.10, 1, now + 1, 2)
        await pending
    asyncio.run(go())
    return engine.cooldown_until["E"] - time.time()


def test_a_missed_leg_keeps_the_event_off_limits_far_longer(tmp_path, monkeypatch):
    _, engine, _ = _two_legs(tmp_path / "miss", monkeypatch)
    assert 1700 < _trade_once(engine, fill_b=False) <= 1800
    _, engine, _ = _two_legs(tmp_path / "full", monkeypatch)
    assert 0 < _trade_once(engine, fill_b=True) <= 30


@pytest.mark.parametrize(("write_seconds", "remaining"), [(0.125, 0.125), (0.375, 0.0)])
def test_legs_overlap_recording_and_wait_only_for_remaining_latency(tmp_path, monkeypatch, write_seconds, remaining):
    import time
    from concurrent.futures import Future
    from types import SimpleNamespace

    from czquant import paper

    store, engine = _stream_engine(tmp_path, monkeypatch, latency=0.25)
    now = time.time()
    waits = []
    clock = SimpleNamespace(time=lambda: now, monotonic=time.monotonic, sleep=waits.append)
    monkeypatch.setattr(paper_ws, "time", clock)
    monkeypatch.setattr(paper, "time", clock)
    started = threading.Barrier(3, timeout=5)
    record_legs, send_leg = engine._record_legs, engine._send_leg

    def record(orders, context):
        nonlocal now
        started.wait()
        now += write_seconds
        return record_legs(orders, context)

    def send(order, legs_at, recorded, context, place):
        class Recording(Future):
            def result(self, timeout=None):
                started.wait()
                return recorded.result(timeout)

        return send_leg(order, legs_at, Recording(), context, place)

    monkeypatch.setattr(engine, "_record_legs", record)
    monkeypatch.setattr(engine, "_send_leg", send)
    _trade(engine)
    done = next(e["data"] for e in store.events() if e["data"].get("kind") == "basket_execution")
    queued = 1 / engine.cfg.order_rps  # the second leg leaves one slot after the first
    assert sorted(waits) == pytest.approx([remaining, max(0.0, 0.25 + queued - write_seconds)])
    assert [o["status"] for o in done["outcomes"]] == ["filled", "filled"]
    assert engine.broker.adapter.latency == 0.25


def test_a_refused_basket_sends_nothing(tmp_path, monkeypatch):
    store, engine = _stream_engine(tmp_path, monkeypatch)
    engine._record_legs = lambda orders, context: ([], {"reason": "insufficient cash"})
    _trade(engine)
    assert engine.venue.reads == {"stream": 0, "rest": 0}
    assert not any(e["data"].get("kind") == "basket_execution" for e in store.events())
    assert [e["data"]["reason"] for e in store.events() if e["data"].get("kind") == "reject"] == ["leg_refused"]


def test_default_exclusion_skips_live_game_series_only():
    import re

    from paper_ws import EXCLUDE_SERIES
    for s in ("KXATPMATCH", "KXWTAMATCH", "KXCS2MAP", "KXDOTA2GAME", "KXEPLGAME", "KXNBAGAME", "KXNFLGAME", "KXMLBGAME"):
        assert re.search(EXCLUDE_SERIES, s), s
    for s in ("KXNBA", "KXNFLMVP", "KXT20MATCH", "KXTESTMATCH", "KXHIGHLAX", "KXBTCMAXMON", "KXCBDSWEDEN", "KXOSCARPIC"):
        assert not re.search(EXCLUDE_SERIES, s), s


def test_a_new_gap_waits_until_it_is_old_enough_then_trades(tmp_path, monkeypatch):
    import time
    store, engine, sent = _two_legs(tmp_path, monkeypatch, min_gap_age=0.05, confirm_seconds=0)

    async def go():
        engine.store.delta("A", "no", 0.65, 100)
        engine.dirty.add("E")
        await engine._allocate()
        assert sent == []  # 0 ms old: waits, without a reject
        engine.wake.clear()  # set by the price change itself
        # Woken when the gap is 50 ms old. asyncio may fire a timer up to one clock tick early
        # (~16 ms on Windows); the gate then just schedules another wake, so loop until sent.
        tick = time.get_clock_info("monotonic").resolution
        for _ in range(5):
            await asyncio.wait_for(engine.wake.wait(), 1)
            assert time.monotonic() - engine.episodes["E"]["start"] >= 0.05 - tick - 0.001
            engine.wake.clear()
            await engine._allocate()
            if sent:
                break
    asyncio.run(go())
    assert sorted(o["ticker"] for o in sent) == ["A", "B"]
    assert not [e for e in store.events() if e["data"].get("kind") == "reject"]
    ctx = [e["data"] for e in store.events() if e["data"].get("kind") == "basket_execution"][-1]["context"]
    assert ctx["gate"]["age_ms"] >= 50


def test_a_gap_that_dies_young_is_never_ordered(tmp_path, monkeypatch):
    _, engine, sent = _two_legs(tmp_path, monkeypatch, min_gap_age=0.05, confirm_seconds=0)

    async def go():
        engine.store.delta("A", "no", 0.65, 100)
        engine.dirty.add("E")
        await engine._allocate()
        engine.store.delta("A", "no", 0.65, -100)  # gone 10 ms later
        engine.dirty.add("E")
        await asyncio.sleep(0.01)
        await engine._allocate()
        await asyncio.sleep(0.06)
        await engine._allocate()
    asyncio.run(go())
    assert sent == []


@pytest.mark.parametrize(("side", "contract"), [("long", "YES"), ("short", "NO")])
def test_rounded_fees_can_make_a_smaller_basket_clear_the_hurdle(side, contract):
    books = [Book([], [(price, 28)]) if side == "long" else Book([(1 - price, 28)], [])
             for price in (0.12, 0.86)]
    selected, _ = paper_ws.best_quote("E", ["A", "B"], books, 1, 30, 0.05, 500, 200, 0.10)
    assert selected is not None and selected.sets == 27 and selected.net == 0.11
    assert selected.side == side and selected.gross == 0.54
    assert [leg["contract"] for leg in selected.legs] == [contract, contract]
    assert all(leg["qty"] == 27 and "side" not in leg for leg in selected.legs)


def test_repriced_basket_must_still_cover_expected_miss_losses(tmp_path, monkeypatch):
    store, engine, sent = _two_legs(tmp_path, monkeypatch, confirm_seconds=0.01, miss_loss_frac=0.024)
    engine.survival = paper_ws.gapgate.SurvivalTable({"all": {"reached": 100, "survived": 83}, "series": {}})
    engine.store.snapshot("A", [(0.30, 100)], [(0.69, 100)])
    engine.dirty.add("E")

    async def reprice(since):
        engine.store.snapshot("A", [(0.30, 100)], [(0.645, 100)])
        return True

    monkeypatch.setattr(engine, "_caught_up", reprice)
    asyncio.run(engine._allocate())
    assert not sent and not engine.broker.orders()
    reject = next(e["data"] for e in store.events() if e["data"].get("kind") == "reject")
    assert reject["reason"] == "negative_after_misses"
    assert (reject["sets"], reject["net"], reject["capital"]) == (99, 0.225, 98.775)


@pytest.mark.parametrize(("cash", "expected_orders"), [(100, 2), (20, 0)])
def test_expected_miss_losses_use_executable_size_without_confirmation(tmp_path, monkeypatch, cash, expected_orders):
    store, engine, sent = _two_legs(tmp_path, monkeypatch, confirm_seconds=0, miss_loss_frac=0.024)
    engine.survival = paper_ws.gapgate.SurvivalTable({"all": {"reached": 100, "survived": 82}, "series": {}})
    engine.cash = cash
    engine.store.snapshot("A", [(0.42, 100)], [(0.57, 100)])
    engine.store.snapshot("B", [(0.52, 100)], [(0.47, 100)])
    engine.dirty.add("E")
    asyncio.run(engine._allocate())
    assert len(sent) == expected_orders
    if not expected_orders:
        assert not engine.broker.orders()
        reject = next(e["data"] for e in store.events() if e["data"].get("kind") == "reject")
        assert (reject["reason"], reject["sets"]) == ("negative_after_misses", 20)


def test_series_with_poor_survival_are_refused(tmp_path, monkeypatch):
    import json
    path = tmp_path / "surv.json"
    path.write_text(json.dumps({"all": {"gaps": 50, "reached": 50, "survived": 2}, "series": {}}))
    _, engine, sent = _two_legs(tmp_path, monkeypatch, confirm_seconds=0, miss_loss_frac=0.5)
    engine.survival = paper_ws.gapgate.SurvivalTable.load(str(path))
    engine.store.delta("A", "no", 0.65, 100)
    engine.dirty.add("E")
    asyncio.run(engine._allocate())
    assert sent == [] and engine.counters["rejects"] == 1


def test_a_gap_refused_when_new_trades_once_it_has_lasted(tmp_path, monkeypatch):
    _, engine, sent = _two_legs(tmp_path, monkeypatch, confirm_seconds=0, miss_loss_frac=0.5)
    engine.survival = paper_ws.gapgate.SurvivalTable(
        {"all": {"reached": 100, "survived": 50}, "series": {},
         "ages": [{"age": 10.0, "all": {"reached": 1000, "survived": 1000}, "series": {}}]})
    engine.store.delta("A", "no", 0.65, 100)
    engine.dirty.add("E")
    asyncio.run(engine._allocate())
    assert sent == [] and engine.counters["rejects"] == 1
    engine.episodes["E"]["start"] -= 11  # the same gap, still open, with no new book message
    asyncio.run(engine._allocate())
    assert len(sent) == 2


def test_stale_stream_blocks_orders(tmp_path, monkeypatch):
    _, engine, sent = _two_legs(tmp_path, monkeypatch, confirm_seconds=0, max_feed_lag=0.5)
    engine.store.exchange_ts = 0.0  # newest message from long ago
    engine.store.delta("A", "no", 0.65, 100)
    engine.dirty.add("E")
    asyncio.run(engine._allocate())
    assert sent == []


# -- live mode ---------------------------------------------------------------

class _LiveApi:
    """Kalshi create_order replies: every IOC fills completely at its limit."""
    key_id = "fixture"
    def __init__(self, fill=True):
        self.sent, self.fill = [], fill

    def create_order(self, order):
        self.sent.append(order)
        n = order["count"] if self.fill else "0"
        return {"order": {"order_id": "v" + order["client_order_id"][:6], "fill_count_fp": n, "remaining_count": "0",
                          "average_fill_price": order["price"], "average_fee_paid": "0.01"}}


def _live_engine(tmp_path, monkeypatch, api, dry_run=False):
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path))
    real = paper_ws.Kalshi
    monkeypatch.setattr(paper_ws, "Kalshi", lambda authenticated=False, **k: api if authenticated else real(authenticated=False))
    store = Store(tmp_path)
    store.create_pool("live", "kalshi", mode="live", subaccount=3)
    store.append("transaction", {"reason": "funding", "cash_delta": "100", "external_delta": "100", "legs": []}, "live")
    store.create_portfolio("basket", ["live"])
    engine = UnwindEngine(UnwindConfig(unwind_delay=0, live=True, dry_run=dry_run), portfolio="basket")
    return store, engine


def test_live_mode_needs_a_live_pool_and_paper_a_paper_pool(tmp_path, monkeypatch):
    _store, _ = _engine(tmp_path / "p", monkeypatch)
    with pytest.raises(ValueError, match="live pool"):
        UnwindEngine(UnwindConfig(live=True), portfolio="basket")
    with pytest.raises(ValueError, match="requires live"):
        UnwindEngine(UnwindConfig(dry_run=True), portfolio="basket")


def test_live_orders_go_to_kalshi_and_record_exact_costs(tmp_path, monkeypatch):
    api = _LiveApi()
    _, engine = _live_engine(tmp_path, monkeypatch, api)
    order = {"client_order_id": "c1", "ticker": "A", "side": "bid", "count": "10", "price": "0.40",
             "time_in_force": "immediate_or_cancel", "self_trade_prevention_type": "taker_at_cross"}
    result = engine._leg_broker().submit(order, {"trade_id": "t"})
    assert api.sent and result["status"] == "filled" and result["filled"] == "10"
    assert leg_cost(order, result) == (10.0, 4.0 + 0.1)
    no_leg = {**order, "client_order_id": "c2", "side": "ask", "price": "0.70"}
    assert leg_cost(no_leg, {"execution": {"quantity": "10", "yes_notional": "7", "fee": "0.1"}}) == (10.0, 3.1)


def test_dry_run_records_orders_and_sends_nothing(tmp_path, monkeypatch):
    api = _LiveApi()
    store, engine = _live_engine(tmp_path, monkeypatch, api, dry_run=True)
    order = {"client_order_id": "c1", "ticker": "A", "side": "bid", "count": "10", "price": "0.40",
             "time_in_force": "immediate_or_cancel", "self_trade_prevention_type": "taker_at_cross"}
    result = engine._leg_broker().submit(order, {"trade_id": "t"})
    assert api.sent == [] and result["status"] == "dry_run"
    assert any(e["data"].get("kind") == "dry_run_order" for e in store.events("live"))


def test_a_live_basket_sends_every_leg_to_kalshi(tmp_path, monkeypatch):
    """Live pools can't record a basket at once (paper only): each leg goes through submit."""
    import time
    api = _LiveApi()
    store, engine = _live_engine(tmp_path, monkeypatch, api)
    for k, v in {"latency": 0.0, "min_net": 0.1, "max_apr": None, "min_gap_age": 0.0, "max_feed_lag": 1e12,
                 "confirm_seconds": 0, "bankroll": 100.0}.items():
        setattr(engine.cfg, k, v)
    engine.universe = {"E": {"title": "t", "category": "c", "class": "EXHAUSTIVE", "numeric": True, "eligible": True, "tickers": ["A", "B"],
                             "settle_ts": time.time() + 86400, "fee_type": "quadratic", "fee_mult": 1.0}}
    engine.ticker_event = {"A": "E", "B": "E"}
    feed = _feed(["A", "B"])
    feed.store = engine.store
    engine.feed, engine.store.stream_since = feed, 0.0
    engine.store.snapshot("A", [(0.39, 100)], [(0.59, 100)])
    engine.store.snapshot("B", [(0.59, 100)], [(0.39, 100)])
    engine.store.delta("A", "no", 0.65, 100)  # asks 0.35 + 0.61 < 1
    engine.dirty.add("E")
    asyncio.run(engine._allocate())
    assert sorted(o["ticker"] for o in api.sent) == ["A", "B"]
    assert all(o["subaccount"] == 3 and o["time_in_force"] == "immediate_or_cancel" for o in api.sent)
    done = [e["data"] for e in store.events("live") if e["data"].get("kind") == "basket_execution"][-1]
    assert [o["status"] for o in done["outcomes"]] == ["filled", "filled"]
    assert sum(float(o["price"]) * int(o["count"]) for o in api.sent) <= 20  # the $20 per-event cap


def test_the_price_nearest_fifty_cents_is_sent_first():
    def tickers(*prices):
        return [o["price"] for o in paper_ws.riskiest_first([{"price": p} for p in prices])]
    # KXBTCY-27JAN0100 on 2026-12-29: the 56 cent leg went out 27th of 28, 1.9 s after the first.
    assert tickers("0.001", "0.066", "0.564", "0.003", "0.291") == ["0.564", "0.291", "0.066", "0.003", "0.001"]
    # NO on every leg sells YES: 0.97 is a NO at 3 cents and moves as little as a YES at 3 cents.
    assert tickers("0.01", "0.97", "0.55") == ["0.55", "0.97", "0.01"]
    assert tickers("0.02", "0.02") == ["0.02", "0.02"]


def test_live_legs_reach_kalshi_riskiest_first_at_the_shared_pace(tmp_path, monkeypatch):
    """Threads used to race for the request budget, so a 56 cent leg could leave behind 26 one-cent legs."""
    import time
    from types import SimpleNamespace

    from czquant import ratelimit

    class Api(_LiveApi):
        def create_order(self, order):
            ratelimit.acquire()  # what czquant.kalshi does before each request
            with lock:
                arrived.append((order["ticker"], time.time()))
            time.sleep(0.3)  # the answer takes far longer than a slot
            return super().create_order(order)

    lock, arrived, api = threading.Lock(), [], Api()
    monkeypatch.setenv("KALSHI_SHARED_RPS", "40")
    store, engine = _live_engine(tmp_path, monkeypatch, api)
    submit = Broker.submit

    def slow_start(self, order, context=None):
        if order["ticker"] == "L0":
            time.sleep(0.05)  # the first in line is the slowest to get ready
        return submit(self, order, context)
    monkeypatch.setattr(Broker, "submit", slow_start)
    legs = [{"client_order_id": f"c{i}", "ticker": f"L{i}", "side": "bid", "count": "1", "price": "0.05",
             "time_in_force": "immediate_or_cancel", "self_trade_prevention_type": "taker_at_cross"} for i in range(12)]
    context = {"trade_id": "t", "event": "E", "intended_legs": [{"ticker": o["ticker"]} for o in legs], "side": "long", "sets": 1}
    quote = SimpleNamespace(event="E", side="long", sets=1, apr=1.0)
    asyncio.run(engine._dispatch(quote, {}, time.time(), "t", context, legs))
    assert [t for t, _ in arrived] == [f"L{i}" for i in range(12)]
    assert arrived[-1][1] - arrived[0][1] < 1.5  # overlapping: one at a time would take 3.6 s
    done = next(e["data"] for e in store.events("live") if e["data"].get("kind") == "basket_execution")
    assert {o["status"] for o in done["outcomes"]} == {"filled"}


def test_order_prices_use_kalshi_dollar_precision():
    """Kalshi rejected "0.2" (precision -1) on the first live basket, stranding the other leg."""
    from czquant.basket import price_str
    assert [price_str(x) for x in (0.2, 0.77, 0.5, 0.0123, 0.99999, 1 - 0.8)] == ["0.20", "0.77", "0.50", "0.0123", "1.00", "0.20"]


def test_a_refused_live_leg_sells_back_the_filled_one(tmp_path, monkeypatch):
    """2026-12-21 04:18: Kalshi refused one leg (400) after the other filled; the trader
    crashed holding the filled leg. A definite refusal now counts as zero filled and unwinds."""
    import time

    class Refuses(_LiveApi):
        def create_order(self, order):
            if order["ticker"] == "B" and not order.get("reduce_only"):
                self.sent.append(order)
                req = httpx.Request("POST", "https://x/portfolio/events/orders")
                raise httpx.HTTPStatusError("400", request=req, response=httpx.Response(400, request=req))
            return super().create_order(order)

    api = Refuses()
    _store, engine = _live_engine(tmp_path, monkeypatch, api)
    for k, v in {"latency": 0.0, "min_net": 0.1, "max_apr": None, "min_gap_age": 0.0, "max_feed_lag": 1e12,
                 "confirm_seconds": 0, "bankroll": 100.0}.items():
        setattr(engine.cfg, k, v)
    engine.universe = {"E": {"title": "t", "category": "c", "class": "EXHAUSTIVE", "numeric": True, "eligible": True, "tickers": ["A", "B"],
                             "settle_ts": time.time() + 86400, "fee_type": "quadratic", "fee_mult": 1.0}}
    engine.ticker_event = {"A": "E", "B": "E"}
    feed = _feed(["A", "B"])
    feed.store = engine.store
    engine.feed, engine.store.stream_since = feed, 0.0
    engine.store.snapshot("A", [(0.39, 100)], [(0.59, 100)])
    engine.store.snapshot("B", [(0.59, 100)], [(0.39, 100)])
    engine.store.delta("A", "no", 0.65, 100)
    engine.dirty.add("E")
    asyncio.run(engine._allocate())  # must not raise
    back = [o for o in api.sent if o.get("reduce_only")]
    assert len(back) == 1 and back[0]["ticker"] == "A" and back[0]["side"] == "ask"
    assert len(back[0]["price"].split(".")[1]) >= 2



def test_a_live_basket_the_pool_cannot_cover_sends_no_leg(tmp_path, monkeypatch):
    """2026-12-29 02:12: a 28-leg basket fit the pool by the strategy's exact fees, but each
    leg reserved the pool's flat fee allowance as it was submitted, so the largest leg was
    refused after the other 27 filled, leaving a one-sided basket to sell back. The whole
    basket is now checked against the pool's cash before any leg is sent."""
    import time
    api = _LiveApi()
    store, engine = _live_engine(tmp_path, monkeypatch, api)
    for k, v in {"latency": 0.0, "min_net": 0.1, "max_apr": None, "min_gap_age": 0.0, "max_feed_lag": 1e12,
                 "confirm_seconds": 0, "bankroll": 100.0}.items():
        setattr(engine.cfg, k, v)
    engine.universe = {"E": {"title": "t", "category": "c", "class": "EXHAUSTIVE", "numeric": True, "eligible": True, "tickers": ["A", "B"],
                             "settle_ts": time.time() + 86400, "fee_type": "quadratic", "fee_mult": 1.0}}
    engine.ticker_event = {"A": "E", "B": "E"}
    feed = _feed(["A", "B"])
    feed.store = engine.store
    engine.feed, engine.store.stream_since = feed, 0.0
    engine.store.snapshot("A", [(0.39, 100)], [(0.59, 100)])
    engine.store.snapshot("B", [(0.59, 100)], [(0.39, 100)])
    engine.store.delta("A", "no", 0.65, 100)
    engine.dirty.add("E")
    checked = []

    def refuse_second(orders, context):
        checked.append([o["ticker"] for o in orders])
        return orders, {"status": "rejected", "reason": "insufficient_cash", "reserved": "9", "order": orders[-1]}

    monkeypatch.setattr(engine, "_check_legs", refuse_second)
    asyncio.run(engine._allocate())
    assert sorted(checked[0]) == ["A", "B"] and api.sent == []
    rejects = [e["data"] for e in store.events("live") if e["data"].get("kind") == "reject"]
    assert rejects[-1]["reason"] == "leg_refused" and rejects[-1]["why"] == "insufficient_cash"
    assert not [e for e in store.events("live") if e["data"].get("kind") == "basket_execution"]


def test_the_live_basket_check_uses_the_pool_budget(tmp_path, monkeypatch):
    _, engine = _live_engine(tmp_path, monkeypatch, _LiveApi())
    legs = [{"client_order_id": f"c{i}", "ticker": t, "side": "bid", "count": "100", "price": "0.60",
             "time_in_force": "immediate_or_cancel"} for i, t in enumerate(["A", "B"])]  # $120 against $100
    orders, refused = engine._check_legs(legs, {})
    assert refused is not None
    assert orders == legs and refused["reason"] == "insufficient_cash" and refused["order"]["ticker"] == "B"
    assert engine._check_legs(legs[:1], {})[1] is None

def _lot(market, qty, cost, trade="T1", side="yes", trade_side="long", legs=("A", "B")):
    from decimal import Decimal
    return {"market": market, "side": side, "quantity": Decimal(str(qty)), "cost": Decimal(str(cost)),
            "context": {"trade_id": trade, "event": "E", "side": trade_side,
                        "intended_legs": [{"ticker": t} for t in legs]}}


def _book_fills(store, *lots):
    """Write the buys that opened these lots to the live pool."""
    for lot in lots:
        store.append("transaction", {"reason": "fill", "cash_delta": str(-lot["cost"]), "fee": "0", "context": lot["context"],
                                     "legs": [{"market": lot["market"], "side": lot["side"], "price": "0.5",
                                               "quantity_delta": str(lot["quantity"])}]}, "live")


def test_stranded_finds_one_sided_legs_per_trade():
    from decimal import Decimal

    from czquant.basket import stranded, stranded_orders
    # Tonight's case: leg A filled 20 at 0.77 (+fee), leg B never filled.
    lots = {"1": _lot("A", 20, 15.648)}
    [it] = stranded(lots)
    assert it["ticker"] == "A" and it["excess"] == Decimal(20) and abs(it["entry"] - 0.7824) < 1e-9
    [o] = stranded_orders([it], 0.10)
    assert o["side"] == "ask" and o["reduce_only"] and o["count"] == "20" and o["price"].startswith("0.68")
    assert stranded(lots, hold={"T1"}) == []  # held trades are left alone
    # Complete baskets hold nothing extra; uneven ones only the excess.
    assert stranded({"1": _lot("A", 5, 2), "2": _lot("B", 5, 2.8)}) == []
    [it] = stranded({"1": _lot("A", 8, 3.2), "2": _lot("B", 5, 2.8)})
    assert (it["ticker"], it["excess"]) == ("A", Decimal(3))
    # A settled leg has paid: it is not missing, and the open legs are compared without it.
    abc = ("A", "B", "C")
    lots = {"1": _lot("A", 5, 2, legs=abc), "2": _lot("B", 5, 2, legs=abc)}
    assert len(stranded(lots)) == 2 and stranded(lots, settled={"C"}) == []
    [it] = stranded({**lots, "3": _lot("A", 2, 1, legs=abc)}, settled={"C"})
    assert (it["ticker"], it["excess"]) == ("A", Decimal(2))
    # Short baskets hold NO; selling NO back is a YES bid at 1 - (entry - slippage).
    [it] = stranded({"1": _lot("A", 4, 2.4, side="no", trade_side="short")})
    [o] = stranded_orders([it], 0.10)
    assert it["side"] == "no" and o["side"] == "bid" and o["price"] == "0.50"


def test_reconcile_sells_back_stranded_legs_but_not_held_or_recent_trades(tmp_path, monkeypatch):
    import time
    api = _LiveApi()
    store, engine = _live_engine(tmp_path, monkeypatch, api)
    engine.universe = {"E": {"eligible": False, "tickers": ["A", "B"]}}
    _book_fills(store, _lot("A", 20, 15.648, trade="old"), _lot("C", 5, 3, trade="held", legs=("C", "D")),
                _lot("E1", 2, 1, trade="new", legs=("E1", "E2")))
    engine.cfg.hold_trades = ["held"]
    engine._sent_trades["new"] = time.time()
    monkeypatch.setattr(engine, "_held", lambda order: 1000)
    sent = []

    async def submit_legs(orders, context):  # the ledger itself refuses closes with no real lot
        sent.extend(orders)
        return [{"filled": o["count"], "status": "filled"} for o in orders]
    monkeypatch.setattr(engine, "submit_legs", submit_legs)
    asyncio.run(engine.reconcile())
    assert [(o["ticker"], o["side"], o["count"], o["reduce_only"]) for o in sent] == [("A", "ask", "20", True)]
    done = [e["data"] for e in store.events("live") if e["data"].get("kind") == "basket_reconcile"]
    assert done and done[-1]["ticker"] == "A" and done[-1]["sold"] == "20"


def test_a_leg_without_a_buyer_is_offered_once_when_its_book_is_unknown_and_never_when_it_is_empty(tmp_path, monkeypatch):
    """2026-12-28 to 30: 15 worthless legs were offered every minute, 15,897 orders in all."""
    api = _LiveApi(fill=False)
    store, engine = _live_engine(tmp_path, monkeypatch, api)
    now = [1000.0]
    monkeypatch.setattr(engine, "_now", lambda: now[0])
    engine.store.now = lambda: now[0]
    _book_fills(store, _lot("A", 10, 0.01))
    for minute in range(60):  # no book for A: a try tells
        now[0] = 1000.0 + 60 * minute
        asyncio.run(engine.reconcile())
    assert len(api.sent) == 5  # after 0, 2, 6, 14 and 30 minutes
    waits = [e["data"]["retry_after"] for e in store.events("live") if e["data"].get("kind") == "basket_reconcile"]
    assert waits == [120, 240, 480, 960, 1920]
    now[0] += 3600
    engine.store.snapshot("A", [], [(0.99, 100)])  # nobody bids
    asyncio.run(engine.reconcile())
    assert len(api.sent) == 5
    engine.store.snapshot("A", [(0.001, 100)], [(0.99, 100)])
    api.fill = True
    asyncio.run(engine.reconcile())
    assert [(o["ticker"], o["price"], o["count"]) for o in api.sent[5:]] == [("A", "0.001", "10")]


def test_reconcile_never_sells_more_than_the_pool_holds(tmp_path, monkeypatch):
    api = _LiveApi()
    store, engine = _live_engine(tmp_path, monkeypatch, api)
    _book_fills(store, _lot("A", 20, 15.648))
    monkeypatch.setattr(engine, "_held", lambda order: 0)  # e.g. a sell is already pending
    asyncio.run(engine.reconcile())
    assert api.sent == []


def test_a_one_sided_basket_sold_back_by_hand_does_not_halt(tmp_path, monkeypatch):
    """2026-12-21: one leg of two filled, the user sold it on Kalshi. The sale's context has
    only the trade ID; it must not hide the basket's legs and make it look complete/unknown."""
    _store, engine = _engine(tmp_path, monkeypatch)
    basket = {"trade_id": "y", "side": "long", "intended_legs": [{"ticker": "A", "contract": "YES", "qty": 20},
                                                                  {"ticker": "B", "contract": "YES", "qty": 20}]}
    rows = [_tx("y", "fill", "-15.648", "A", "yes", "20", "0.77"), _tx("y", "fill", "13.6033", "A", "yes", "-20", "0.69")]
    rows[0]["data"]["context"] = basket
    rows[1]["data"]["context"] = {"trade_id": "y", "repair": "manual"}
    monkeypatch.setattr(paper_ws, "active_events", lambda events: rows)
    engine._resume()
    assert engine.halted is None


def test_a_reported_loss_does_not_halt_again_after_its_halt_is_cleared(tmp_path, monkeypatch):
    _store, engine = _engine(tmp_path, monkeypatch)
    context = {"trade_id": "x", "intended_legs": [{"ticker": "A", "contract": "YES", "qty": 5}]}
    rows = [_tx("x", "fill", "-3", "A", "yes", "5", "0.6"), _tx("x", "settlement", "0", "A", "yes", "-5", "0")]
    for row in rows:
        row["data"]["context"] = context
    rows.append({"type": "observation", "record_id": "r", "data": {"kind": "basket_settled", "trade_id": "x"}})
    monkeypatch.setattr(paper_ws, "active_events", lambda events: rows)
    engine._resume()
    assert engine.halted is None


def test_service_rejects_basket_if_stop_passes_during_final_check(tmp_path, monkeypatch):
    store, engine, sent = _two_legs(tmp_path, monkeypatch)
    engine.store.delta("A", "no", 0.65, 100)
    q, _ = engine.evaluate("E")
    assert q
    engine.cfg.stop = engine._now()
    outcome = asyncio.run(engine.send_basket(q, {}, engine._now()))
    assert outcome["refused"]["reason"] == "outside_window"
    assert not sent and not store.events(kinds=("order",))


def test_service_refuses_previously_quoted_legs_after_membership_change(tmp_path, monkeypatch):
    store, engine, sent = _two_legs(tmp_path, monkeypatch)
    engine.store.delta("A", "no", 0.65, 100)
    q, _ = engine.evaluate("E")
    assert q
    engine.universe["E"]["tickers"].append("C")
    result = asyncio.run(engine.send_basket(q, {}, engine._now()))
    assert result["refused"]["reason"] == "membership_changed"
    assert not sent and not store.events(kinds=("order",))


@pytest.mark.parametrize("change", ["approval", "excluded", "class", "missing_expiry", "too_late", "removed",
                                    "suspended", "determined", "nonzero", "winner", "missing_value"])
def test_live_held_event_loses_eligibility_during_confirmation(tmp_path, monkeypatch, change):
    api = _LiveApi()
    store, engine = _live_engine(tmp_path, monkeypatch, api)
    monkeypatch.setattr(engine, "_now", lambda: 1704067200.0)
    engine.cfg.min_gap_age = 0
    engine.positions = {"existing": {"event": "E", "capital": 1}}
    engine.approvals = {"events": {"E"}, "series": set()}
    engine.store.exchange_ts = 1e12
    engine.store.stream_since = 0
    engine.feed = _feed(["A", "B"])
    legs = [{"ticker": t, "status": "active", "expected_expiration_time": "2024-01-31T00:00:00Z"}
            for t in ("A", "B")]
    event = {"event_ticker": "E", "series_ticker": "S", "title": "Who wins the election?",
             "mutually_exclusive": True, "markets": legs}
    for t in ("A", "B"):
        engine.store.snapshot(t, [(0.47, 100)], [(0.52, 100)])

    def discover():
        engine.universe, _ = engine._select_events([event], {"S": {"fee_multiplier": 0.5}})

    discover()
    quote, _ = engine.evaluate("E")
    assert quote

    async def disqualify(_):
        if change == "approval":
            engine.approvals["events"].clear()
        elif change == "excluded":
            engine.cfg.exclude_series = "^S$"
        elif change == "class":
            event["title"] = "First to reach ten"
        elif change == "missing_expiry":
            for leg in legs:
                leg.pop("expected_expiration_time")
        elif change == "too_late":
            engine.cfg.max_days = 7
        elif change in {"suspended", "determined", "nonzero", "winner", "missing_value"}:
            omitted = {"ticker": "C", "status": "finalized", "result": "no", "settlement_value_dollars": "0.0000"}
            legs.append(omitted)
            discover()
            assert engine.universe["E"]["eligible"]
            omitted.update({"suspended": {"status": "inactive"}, "determined": {"status": "determined"},
                            "nonzero": {"settlement_value_dollars": "0.001"}, "winner": {"result": "yes"},
                            "missing_value": {"settlement_value_dollars": None}}[change])
        elif change == "removed":
            engine.universe.clear()
            return True
        discover()
        return True

    monkeypatch.setattr(engine, "_caught_up", disqualify)
    asyncio.run(engine.execute(quote))
    reason = "not_in_universe" if change == "removed" else "held_event_ineligible"
    assert engine.evaluate("E") == (None, reason)
    assert engine._risk_block("E") == reason
    assert asyncio.run(engine.send_basket(quote, {}, engine._now()))["refused"]["reason"] == reason
    assert not api.sent and not store.events(kinds=("order",))
    assert engine.exposure("E") == 1
    if change != "removed":
        assert engine.universe["E"]["tickers"] == ["A", "B"]
    if change == "approval":
        engine.approvals["events"].add("E")
        discover()
        engine.cfg.confirm_seconds = 0
        engine.dirty.add("E")
        asyncio.run(engine._allocate())
        assert sorted(o["ticker"] for o in api.sent) == ["A", "B"]


@pytest.mark.parametrize("approvals,required,trades", [({}, True, False), ({"events": {"E"}}, True, True),
                                                       ({"series": {"S"}}, True, True), ({}, False, True)])
def test_yes_on_every_leg_needs_proof_or_approval(tmp_path, monkeypatch, approvals, required, trades):
    """KXTOPMODEL-26JUL31: the asks summed under $1 because the winner was not listed. It paid nothing."""
    api = _LiveApi()
    store, engine = _live_engine(tmp_path, monkeypatch, api)
    monkeypatch.setattr(engine, "_now", lambda: 1704067200.0)
    engine.cfg.min_gap_age = engine.cfg.confirm_seconds = 0
    engine.cfg.require_candidate_approval = required
    engine.approvals = {"events": set(), "series": set(), **approvals}
    engine.store.exchange_ts, engine.store.stream_since = 1e12, 0
    engine.feed = _feed(["A", "B"])
    event = {"event_ticker": "E", "series_ticker": "S", "title": "Top AI model?", "mutually_exclusive": True, "markets": [
        {"ticker": t, "status": "active", "yes_ask_dollars": "0.48", "expected_expiration_time": "2024-01-31T00:00:00Z"}
        for t in ("A", "B")]}
    for t in ("A", "B"):
        engine.store.snapshot(t, [(0.47, 100)], [(0.52, 100)])
    engine.universe, _ = engine._select_events([event], {"S": {"fee_multiplier": 0.5}})
    assert engine.universe["E"]["class"] == "UNKNOWN" and engine.universe["E"]["eligible"]
    quote, why = engine.evaluate("E")
    engine.dirty.add("E")
    asyncio.run(engine._allocate())
    if trades:
        assert quote and quote.side == "long"
        assert sorted(o["ticker"] for o in api.sent) == ["A", "B"]
        engine.universe["E"]["approved"] = False  # withdrawn after the quote: the last check before sending
        assert asyncio.run(engine.send_basket(quote, {}, engine._now()))["refused"]["reason"] == "may_not_list_winner"
        assert len(api.sent) == 2
    else:
        assert (quote, why) == (None, "may_not_list_winner")
        assert not api.sent and not store.events(kinds=("order",))


def test_no_on_every_leg_needs_only_one_winner_at_most(tmp_path, monkeypatch):
    _, engine, _ = _two_legs(tmp_path, monkeypatch)
    engine.universe["E"].update({"class": "UNKNOWN", "approved": False, "numeric": False})
    engine.store.snapshot("A", [(0.55, 100)], [(0.43, 100)])
    engine.store.snapshot("B", [(0.55, 100)], [(0.43, 100)])
    quote, _ = engine.evaluate("E")
    assert quote and quote.side == "short"


@pytest.mark.parametrize("args", [
    ["--start", "2030-01-01T00:00:00"],
    ["--stop", "2020-01-01T00:00:00Z"],
    ["--start", "2030-01-01T00:00:00Z", "--stop", "2030-01-01T00:00:00Z"],
    ["--stop", "2030-01-01T00:00:00Z", "--duration", "0:20"],
])
def test_service_refuses_invalid_window_before_engine_setup(monkeypatch, args):
    monkeypatch.setattr(UnwindEngine, "__init__", lambda *_: pytest.fail("unexpected engine creation"))
    with pytest.raises(SystemExit):
        paper_ws.main(args, UnwindEngine, unwind.add_arguments)


def test_service_and_replay_issue_the_same_basket_on_identical_books(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from czquant.kalshi_tape import Tape
    from runner import run

    service, engine = _stream_engine(tmp_path, monkeypatch, latency=0)
    engine.cfg.max_apr = 20
    engine.cfg.confirm_seconds = 0
    start = 1704067200.0
    monkeypatch.setattr(engine, "_now", lambda: start)
    engine.universe["E"]["settle_ts"] = start + 30 * 86400
    expiry = datetime.fromtimestamp(engine.universe["E"]["settle_ts"], UTC).isoformat()
    members = {}
    for ticker, strike in [("A", "less"), ("B", "greater")]:
        engine.store.snapshot(ticker, [(0.47, 500)], [(0.52, 500)])
        members[ticker] = {"received": start,
                           "market": {"ticker": ticker, "event_ticker": "E", "status": "active",
                                      "strike_type": strike, "cap_strike": 10, "floor_strike": 10,
                                      "expected_expiration_time": expiry, "yes_ask_dollars": "0.48"},
                           "book": {"orderbook_fp": {"yes_dollars": [["0.47", "500"]],
                                                     "no_dollars": [["0.52", "500"]]}}}
    asyncio.run(engine._allocate())
    with Tape(tmp_path / "event.jsonl", event="E", environment="production", policy="websocket",
              clock={"offset_ms": 0, "uncertainty_ms": 0}, min_free_bytes=0) as tape:
        tape.write({"v": 1, "at": start, "markets": members, "series": {"ticker": "S", "fee_multiplier": 1},
                    "event": {"event_ticker": "E", "series_ticker": "S", "mutually_exclusive": True},
                    "stream": {"sid": 1, "seq": 2, "sent_ms": int(start * 1000)}})
        tape.write({"v": 1, "at": start + 0.6, "frame": {
            "type": "orderbook_delta", "seq": 3, "sid": 1, "msg": {
                "market_ticker": "B", "side": "yes", "price_dollars": "0.47", "delta_fp": "1",
                "ts_ms": int(start * 1000) + 500}}})
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps({"market": {"source": "replay", "dataset": "event.jsonl"},
                               "broker": {"mode": "paper", "capital": 1000, "latency_ms": 0, "output": "trial"},
                               "strategy": {"min_gap_age": 0}}))
    trial = Store(run(path))

    def submitted(store):
        return sorted((o["ticker"], o["side"], o["count"], o["price"])
                      for e in store.events(kinds=("order",)) if e["data"]["status"] == "intent"
                      for o in [e["data"]["order"]])

    assert len(submitted(service)) == 2
    assert submitted(service) == submitted(trial)
    trial.close()


def test_stop_keeps_the_service_running_until_active_orders_finish(tmp_path, monkeypatch):
    from types import SimpleNamespace

    _, engine = _engine(tmp_path, monkeypatch)
    engine.cfg.feed = "ws"
    engine.cfg.stop = engine._now()
    closed = []

    async def drain():
        await engine._closing.wait()
        await asyncio.sleep(0)
        closed.append(True)

    async def background():
        await asyncio.Event().wait()

    monkeypatch.setattr(engine, "_warm_legs", lambda: None)
    monkeypatch.setattr(engine, "allocate_loop", drain)
    monkeypatch.setattr(engine, "discover_loop", background)
    monkeypatch.setattr(paper_ws, "KalshiWSFeed", lambda _: SimpleNamespace(mode="websocket", run=background))
    asyncio.run(engine.run())
    assert closed == [True]
