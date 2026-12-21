"""Hedged execution: a resting Kalshi bid, hedged on Polymarket US when it fills."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

import hedge
from sum_check import kalshi_offer, polymarket_us_offer
from tests.test_experiments import setup  # noqa: F401  (fixture)
from trader import Config

# No taker basket: Kalshi BOS 0.70 + Polymarket NO 0.38 and Kalshi SAC 0.45 + Polymarket YES 0.66
# both cost more than $1.
NO_ARB = {"BOS": "0.70", "SAC": "0.45"}


def observations(store, kind):
    return [e["data"] for e in store.events(kinds=("observation",), observations=(kind,))]


def hedged(build, create, **parameters):
    engine = build(create(), execution="hedge", **parameters)
    engine.kalshi.asks = dict(NO_ARB)
    return engine


def kbook(yes_bids=(), no_bids=()):
    return {"orderbook_fp": {"yes_dollars": [list(x) for x in yes_bids], "no_dollars": [list(x) for x in no_bids]}}


def offers_for(kalshi_book, poly_book, theta=D("0.095")):
    return {"0": [kalshi_offer("0", "K", kalshi_book, D(1), "YES"),
                  polymarket_us_offer("0", "PMUS:m", poly_book, theta, "YES")],
            "1": [kalshi_offer("1", "K", kalshi_book, D(1), "NO"),
                  polymarket_us_offer("1", "PMUS:m", poly_book, theta, "NO")]}


def test_the_bid_locks_min_edge_at_the_hedge_ask_and_stays_inside_kalshis_spread():
    # Kalshi YES: bid 0.40, ask 0.48. Polymarket US YES bid 0.50 (so NO costs 0.50), ask 0.53.
    kb = kbook(yes_bids=[("0.40", "50")], no_bids=[("0.52", "50")])
    pb = kbook(yes_bids=[("0.50", "50")], no_bids=[("0.47", "50")])
    quotes, why = hedge.quotes(offers_for(kb, pb), {"K": kb}, 10, D("0.01"), D(0))
    assert why == "ok"
    best = quotes[0]
    # Bid YES on Kalshi, hedge NO on Polymarket at 0.50 + fee (10 x 0.095 x 0.25 = 0.2375, rounded
    # up to 0.24): a lock price of 0.46, capped at one tick over the 0.40 best bid.
    assert (best.ticker, best.contract, best.limit, best.leading) == ("K", "YES", D("0.41"), True)
    assert best.hedge["contract"] == "NO" and best.hedge["ask"] == D("0.50")
    assert best.edge == 1 - D("0.41") - D("0.50") - D("0.24") / 10


def test_a_bid_that_cannot_lock_the_edge_below_kalshis_ask_is_not_shown():
    kb = kbook(yes_bids=[("0.40", "50")], no_bids=[("0.58", "50")])  # Kalshi YES ask 0.42
    pb = kbook(yes_bids=[("0.60", "50")], no_bids=[("0.58", "50")])  # Polymarket NO 0.40, YES 0.42
    quotes, why = hedge.quotes(offers_for(kb, pb), {"K": kb}, 10, D("0.01"), D(0))
    # YES: lock 0.57, capped one tick under the 0.42 ask, and leading over the 0.40 bid.
    # NO: hedged at 0.42 + 0.024 fee, so it locks 0.54, behind Kalshi's 0.58 NO bid.
    assert [(q.contract, q.limit, q.leading) for q in quotes] == [("YES", D("0.41"), True),
                                                                  ("NO", D("0.54"), False)]
    assert all(q.edge >= D("0.01") for q in quotes)


def test_maker_fees_apply_only_to_series_with_maker_fees():
    assert hedge.maker_rate({"fee_type": "quadratic"}) == 0
    assert hedge.maker_rate({"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1}) == D("0.0175")
    assert hedge.maker_fee(D("0.0175"), D("0.5"), 10) == D("0.05")  # 0.04375 rounded up


def test_hedge_execution_needs_paper_mode_on_polymarket_us(setup):
    _, create, build = setup
    with pytest.raises(ValueError, match="paper only"):
        Config(experiment=create(mode="live"), execution="hedge")
    with pytest.raises(ValueError, match="take or hedge"):
        Config(experiment=create("b"), execution="maker")


def test_a_bid_rests_without_trading_and_does_not_pause_the_engine(setup):
    store, create, build = setup
    engine = hedged(build, create)
    engine.step()
    assert engine.maker is not None and engine.counters["maker_orders"] == 1
    order = engine.kalshi_broker.orders(("acknowledged",))[0]
    assert order["context"]["maker"] and order["filled"] == 0
    assert not engine.kalshi_broker.state().lots and not engine.poly_broker.state().lots
    assert engine.live_block() is None and not engine.halted
    assert engine.kalshi_broker.available < 50  # the bid's cost is reserved
    # The same quote on the next scan leaves the bid alone.
    engine.step()
    assert engine.counters["maker_orders"] == 1 and not engine.maker["canceling"]


def test_a_filled_bid_is_hedged_on_polymarket_at_once(setup):
    store, create, build = setup
    engine = hedged(build, create)
    engine.step()
    quote = engine.maker["quote"]
    assert quote.hedge["venue"] == "polymarket_us"
    # Kalshi's ask falls through the bid: a seller there would have hit it.
    side = quote.ticker.rsplit("-", 1)[-1]
    engine.kalshi.asks[side] = str(quote.limit - D("0.02"))
    engine.tend_maker()
    record = observations(store, "hedge_execution")[-1]
    kalshi_fill, poly_fill = record["outcomes"]
    assert D(kalshi_fill["filled"]) == quote.sets and D(kalshi_fill["price_per_set"]) == quote.limit
    assert poly_fill["status"] == "filled" and D(poly_fill["filled"]) == quote.sets
    # One matched set per contract, under one trade, and nothing left to repair.
    lots = [lot for b in engine.brokers.values() for lot in b.state().lots.values()]
    assert {lot["context"]["trade_id"] for lot in lots} == {engine.positions and next(iter(engine.positions))}
    assert sum(lot["quantity"] for lot in lots) == 2 * quote.sets
    assert not engine.repairs and not engine.halted
    assert engine.maker is None  # filled in full


def test_a_short_hedge_takes_the_bid_down_and_leaves_recovery_the_rest(setup):
    store, create, build = setup
    engine = hedged(build, create)
    engine.step()
    quote = engine.maker["quote"]
    engine.poly.depth = "3"  # Polymarket US can hedge only 3
    side = quote.ticker.rsplit("-", 1)[-1]
    engine.kalshi.asks[side] = str(quote.limit - D("0.02"))
    engine.kalshi.depth = "4"  # 4 of the bid fill
    engine.tend_maker()
    kalshi_fill, poly_fill = observations(store, "hedge_execution")[-1]["outcomes"]
    assert D(kalshi_fill["filled"]) == 4 and D(poly_fill["filled"]) == 3
    assert engine.halted == "unmatched inventory requires automatic sell recovery"
    assert [(leg["ticker"], count) for leg, count, _ in engine.repairs] == [(quote.ticker, 1)]
    assert engine.maker is None or engine.maker["canceling"]


def test_a_short_hedge_is_repaired_even_after_earlier_trades_settled(setup):
    # Regression: on a long-lived pool, any earlier settled trade blocked every sell-back.
    store, create, build = setup
    engine = hedged(build, create)
    engine.step()
    quote = engine.maker["quote"]
    engine.kalshi.asks[quote.ticker.rsplit("-", 1)[-1]] = str(quote.limit - D("0.02"))
    engine.tend_maker()
    assert not engine.halted
    for broker in (engine.kalshi_broker, engine.poly_broker):
        for lot_id in list(broker.state().lots):
            # One side of a hedged set pays $1: the set settles at its locked-in profit.
            broker.settle(lot_id, "1" if broker is engine.kalshi_broker else "0", {"fixture": "earlier market"})
    engine.kalshi.asks = dict(NO_ARB)
    engine.step()
    quote = engine.maker["quote"]
    engine.poly.depth = "3"
    # A new price level: the paper book remembers what the first fill took at the old one.
    engine.kalshi.asks[quote.ticker.rsplit("-", 1)[-1]] = str(quote.limit - D("0.03"))
    engine.kalshi.depth = "4"
    engine.tend_maker()
    kalshi_fill, poly_fill = observations(store, "hedge_execution")[-1]["outcomes"]
    unmatched = D(kalshi_fill["filled"]) - D(poly_fill["filled"])
    assert unmatched > 0
    assert engine.halted == "unmatched inventory requires automatic sell recovery"
    assert [(leg["ticker"], count) for leg, count, _ in engine.repairs] == [(quote.ticker, unmatched)]


def test_a_hedge_is_never_bought_beyond_the_loss_allowance(setup):
    store, create, build = setup
    engine = hedged(build, create, hedge_max_loss=0)
    engine.step()
    quote = engine.maker["quote"]
    # Polymarket moves against the hedge before the bid fills.
    engine.poly.book_raw = lambda slug: {"marketData": {"marketSlug": slug, "state": "MARKET_STATE_OPEN",
        "transactTime": datetime.now(timezone.utc).isoformat(), "bids": [{"px": {"value": "0.10"}, "qty": "100"}],
        "offers": [{"px": {"value": "0.95"}, "qty": "100"}]}}
    engine.kalshi.asks[quote.ticker.rsplit("-", 1)[-1]] = str(quote.limit - D("0.02"))
    engine.tend_maker()
    kalshi_fill, poly_fill = observations(store, "hedge_execution")[-1]["outcomes"]
    # Break-even for the hedge is 1 - the Kalshi price; the IOC is limited to that and finds nothing.
    assert D(poly_fill["limit"]) <= 1 - D(kalshi_fill["price_per_set"])
    assert poly_fill["status"] == "canceled" and D(poly_fill["filled"]) == 0
    assert not engine.poly_broker.state().lots
    assert engine.halted == "unmatched inventory requires automatic sell recovery"


def test_the_bid_moves_only_after_the_reprice_interval_and_once_the_old_one_is_gone(setup):
    store, create, build = setup
    engine = hedged(build, create, maker_reprice_seconds=0)
    engine.step()
    first = engine.maker["id"]
    # Polymarket's ask for the hedge improves: the bid can go higher.
    engine.poly.book_raw = lambda slug: {"marketData": {"marketSlug": slug, "state": "MARKET_STATE_OPEN",
        "transactTime": datetime.now(timezone.utc).isoformat(), "bids": [{"px": {"value": "0.64"}, "qty": "10"}],
        "offers": [{"px": {"value": "0.64"}, "qty": "10"}]}}
    engine.step()  # cancel sent (paper latency 0: it lands at the next poll)
    assert engine.maker["id"] == first and engine.maker["canceling"]
    engine.step()  # the old bid is gone; the new one goes up
    engine.step()
    assert engine.maker is not None and engine.maker["id"] != first
    statuses = {o["client_order_id"]: o["status"] for o in engine.kalshi_broker.orders()}
    assert statuses[first] == "canceled"


def test_a_taker_basket_still_trades_once_the_bid_is_down(setup):
    store, create, build = setup
    engine = hedged(build, create)
    engine.step()
    assert engine.maker is not None
    engine.kalshi.asks = {"BOS": "0.55", "SAC": "0.70"}  # the usual basket is back
    # The bid sits far below the new asks, so it does not fill; it is taken down first.
    engine.step()
    assert engine.maker["canceling"]
    engine.step()
    engine.step()
    assert observations(store, "basket_execution")


def test_a_run_ends_with_no_bid_resting(setup):
    store, create, build = setup
    engine = hedged(build, create)
    engine.run(once=True)
    assert engine.maker is None
    assert not engine.kalshi_broker.orders(("acknowledged", "pending"))


def test_an_earlier_runs_paper_bid_is_canceled_at_start(setup):
    store, create, build = setup
    spec = create()
    first = build(spec, execution="hedge")
    first.kalshi.asks = dict(NO_ARB)
    first.step()
    left = first.maker["id"]
    second = build(replace(spec), execution="hedge")
    statuses = {o["client_order_id"]: o["status"] for o in second.kalshi_broker.orders()}
    assert statuses[left] == "canceled"


def resting_order(engine, price, count="5"):
    ticker = engine.pair.outcomes[0].kalshi
    return {"client_order_id": f"rest-{price}", "ticker": ticker, "side": "bid", "price": price,
            "count": count, "time_in_force": "good_till_canceled", "post_only": True}


def test_a_post_only_bid_that_would_trade_on_arrival_is_refused(setup):
    store, create, build = setup
    engine = hedged(build, create)
    result = engine.kalshi_broker.submit(resting_order(engine, "0.75"), {"maker": True})  # BOS ask 0.70
    assert result["status"] == "rejected" and result["reason"] == "post_only_cross"
    assert not engine.kalshi_broker.state().lots
    assert engine.kalshi_broker.orders()[0]["status"] == "rejected"


def test_a_resting_bid_fills_only_once_live_and_until_its_cancel_lands(setup, monkeypatch):
    store, create, build = setup
    engine = hedged(build, create)
    adapter, broker = engine.kalshi_broker.adapter, engine.kalshi_broker
    adapter.latency = 0.3
    clock = [100.0]
    monkeypatch.setattr("czquant.paper.time.monotonic", lambda: clock[0])
    assert broker.submit(resting_order(engine, "0.60"), {"maker": True})["status"] == "resting"
    engine.kalshi.asks["BOS"] = "0.58"  # through the bid, before it is live
    assert adapter.poll(broker, "rest-0.60")["new"] == "0"
    broker.cancel("rest-0.60")
    clock[0] += 0.31  # live now; the cancel has not landed yet
    polled = adapter.poll(broker, "rest-0.60")
    assert polled["status"] == "filled" and D(polled["new"]) == 5
    assert D(polled["execution"]["yes_price_max"]) == D("0.60")  # a maker fills at its own limit
    lots = list(broker.state().lots.values())
    assert [(lot["side"], lot["quantity"]) for lot in lots] == [("yes", 5)]


def test_a_canceled_resting_bid_is_gone_once_the_cancel_lands(setup, monkeypatch):
    store, create, build = setup
    engine = hedged(build, create)
    adapter, broker = engine.kalshi_broker.adapter, engine.kalshi_broker
    adapter.latency = 0.3
    clock = [100.0]
    monkeypatch.setattr("czquant.paper.time.monotonic", lambda: clock[0])
    broker.submit(resting_order(engine, "0.60"), {"maker": True})
    broker.cancel("rest-0.60")
    clock[0] += 0.31
    assert adapter.poll(broker, "rest-0.60")["status"] == "canceled"
    assert broker.orders()[0]["status"] == "canceled" and broker.available == 50
