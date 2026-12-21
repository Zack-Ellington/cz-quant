"""The quote-to-order path: diagnostics after orders, the recheck shortcut, leg order
and the per-scan record."""
import pytest

import trader
from tests.test_experiments import setup  # noqa: F401  (fixture)


def scans(store):
    return store.events(kinds=("observation",), observations=("scan_complete",))


def test_routes_are_measured_and_recorded_after_the_orders(setup, monkeypatch):
    store, create, build = setup
    engine = build(create())
    engine.step()
    events = store.events(kinds=("order", "observation"))
    intents = [e["sequence"] for e in events if e["type"] == "order" and e["data"]["status"] == "intent"]
    scan = [e for e in events if e["data"].get("kind") == "scan_complete"][-1]
    assert intents and scan["sequence"] > max(intents)
    assert scan["data"]["candidates"] == 1
    assert len(scan["data"]["quote"]["routes"]) == 2
    assert scan["data"]["quote"]["books"]["kalshi"]  # evidence kept for the selected basket


def test_a_repeated_scan_is_recorded_only_as_a_keepalive(setup, monkeypatch):
    store, create, build = setup
    engine = build(create(), min_edge=.9)  # no basket: every scan has the same outcome
    clock = [1000.0]
    monkeypatch.setattr(trader.time, "monotonic", lambda: clock[0])
    engine.scan()
    engine.scan()
    assert len(scans(store)) == 1
    assert "books" not in scans(store)[-1]["data"]["quote"]
    clock[0] += trader.SCAN_RECORD_KEEPALIVE + 1
    engine.scan()
    assert len(scans(store)) == 2
    engine.kalshi.asks = {"BOS": "0.80", "SAC": "0.80"}  # prices change: recorded at once
    engine.scan()
    assert len(scans(store)) == 3


@pytest.mark.parametrize("updated, expected", [(False, "unchanged_books"), (True, "repriced")])
def test_recheck_reprices_only_when_a_book_changed_since_the_scan(setup, monkeypatch, updated, expected):
    store, create, build = setup
    monkeypatch.setattr(trader.Engine, "streaming", property(lambda self: True))
    engine = build(create())
    basket = engine.scan()
    calls = []
    original = engine.price_pair
    monkeypatch.setattr(engine, "price_pair", lambda recheck=None: calls.append(recheck) or original(recheck))
    if updated:
        engine.changed.set()
    engine.execute(basket)
    assert len(calls) == (1 if updated else 0)
    intent = [e for e in store.events(kinds=("order",)) if e["data"]["status"] == "intent"][-1]
    assert intent["data"]["context"]["recheck"] == expected


def book(age):
    return {"execution_quote": {"receive_age_seconds": age}}


def test_the_lagging_venue_goes_first_and_otherwise_the_thinnest_book(setup):
    _, create, build = setup
    engine = build(create())
    legs = [{"venue": "kalshi", "depth": "10"}, {"venue": engine.pair.venue, "depth": "100"}]
    engine.scan_quote = {"books": {"kalshi": {"K": book(0.4)}, "polymarket": book(0.01)}}
    order, rule = engine.leg_order(legs)
    assert rule == "lagging_venue" and order[0]["venue"] == "kalshi"
    engine.scan_quote = {"books": {"kalshi": {"K": book(0.01)}, "polymarket": book(0.4)}}
    order, rule = engine.leg_order(legs)
    assert rule == "lagging_venue" and order[0]["venue"] == engine.pair.venue
    engine.scan_quote = {"books": {"kalshi": {"K": book(0.02)}, "polymarket": book(0.04)}}
    order, rule = engine.leg_order(legs)
    assert rule == "thinnest_book" and order[0]["depth"] == "10"
    engine.scan_quote = {"books": {}}  # REST books carry no update age
    assert engine.leg_order(legs)[1] == "thinnest_book"


@pytest.mark.parametrize("mode, dry_run", [("paper", False), ("live", True)])
def test_only_real_order_clients_are_kept_warm(setup, mode, dry_run):
    _, create, build = setup
    params = {"dry_run": True} if dry_run else {}
    assert build(create(mode=mode), **params).order_clients() == []  # nothing is sent


def test_live_engine_warms_both_venues_order_clients():
    from types import SimpleNamespace as NS
    from czquant.kalshi import Kalshi
    from czquant.live import KalshiLive
    from czquant.polymarket_us import PolymarketUS, PolymarketUSLive
    kalshi, us = Kalshi(authenticated=False), PolymarketUS()
    engine = NS(live=True, cfg=NS(dry_run=False),
                brokers={"kalshi": NS(adapter=KalshiLive(kalshi)), "polymarket_us": NS(adapter=PolymarketUSLive(us))})
    assert {id(c) for c in trader.Engine.order_clients(engine)} == {id(kalshi), id(us)}


def test_warmer_keeps_going_past_failures_and_stops(monkeypatch):
    import threading
    calls = []
    done = threading.Event()

    class Client:
        def __init__(self, fail):
            self.fail = fail

        def warm(self):
            calls.append(self.fail)
            if len(calls) >= 6:
                done.set()
            if self.fail:
                raise ConnectionError("down")

    warmer = trader.ConnectionWarmer([Client(True), Client(False)], 0.01)
    warmer.start()
    assert done.wait(2)
    warmer.close()
    assert not warmer.thread.is_alive()
    assert calls.count(False) >= 3  # a failing venue does not stop the other's warm-ups


def test_every_recheck_refusal_is_recorded(setup):
    store, create, build = setup
    engine = build(create())
    for _ in range(3):
        engine.reject("E", "recheck_failed", every=True, why="no_edge")
        engine.reject("E", "basket_preflight")  # repeats every scan: throttled
    reasons = [e["data"]["reason"] for e in store.events(kinds=("observation",), observations=("reject",))]
    assert reasons.count("recheck_failed") == 3 and reasons.count("basket_preflight") == 1


def test_latency_report_times_each_opportunity(setup):
    import latency
    store, create, build = setup
    spec = create()
    engine = build(spec)
    engine.step()  # a basket fills on both venues
    engine.cfg.min_edge = .9
    engine.scan()  # the edge is gone
    rows, used = latency.opportunities(latency.read(latency.connect(store.path), spec.portfolio.values()))
    assert len(rows) == 1 and used > 0
    row = rows[0]
    assert row["outcome"] == "filled_both" and row["trade_id"]
    assert {row["leg1_venue"], row["leg2_venue"]} == {"kalshi", "polymarket_us"}
    assert row["scan_to_leg1_ms"] >= 0 and row["leg1_ms"] >= 0 and row["total_ms"] >= row["leg1_ms"]
    assert row["edge_visible_ms"] > 0
    assert "filled_both 1" in latency.summary(rows)


def test_an_unfinished_opportunity_waits_for_the_edge_to_close(setup):
    import latency
    store, create, build = setup
    spec = create()
    build(spec).step()
    rows, used = latency.opportunities(latency.read(latency.connect(store.path), spec.portfolio.values()))
    assert rows == [] and used == 0


def test_a_scan_reads_each_pools_ledger_once_for_all_basket_sizes(setup, monkeypatch):
    store, create, build = setup
    engine = build(create(), max_sets=20)
    calls = []
    original = type(store).reserved
    monkeypatch.setattr(type(store), "reserved", lambda self, pool: calls.append(pool) or original(self, pool))
    assert engine.scan() is not None
    # One read per pool for pricing and one for the route diagnostics, not one per size.
    assert len(calls) <= 2 * len(engine.brokers)


def test_orders_are_never_submitted_inside_a_scans_ledger_read(setup):
    _, create, build = setup
    engine = build(create())
    with engine.one_ledger_read(), pytest.raises(RuntimeError):
        engine.kalshi_broker.submit({"ticker": engine.pair.outcomes[0].kalshi, "side": "bid",
                                     "price": "0.5", "count": "1"})


@pytest.mark.parametrize("mode", ["live", "paper"])
def test_live_kalshi_refuses_a_market_on_another_exchange(setup, mode):
    store, create, build = setup
    engine = build(create(mode=mode))
    market = engine.kalshi.market
    engine.kalshi.market = lambda ticker: {**market(ticker), "exchange_index": 2}
    engine.step()
    intents = [e for e in store.events(kinds=("order",)) if e["data"]["status"] == "intent"]
    reason = scans(store)[-1]["data"]["reason"]
    if mode == "live":  # the pool trades on exchange 0: the venue would answer market_not_found
        assert reason == "kalshi_exchange_mismatch" and not intents
    else:
        assert reason == "ok" and intents


def test_book_updates_between_scans_are_priced_together(setup, monkeypatch):
    import threading
    import time
    _, create, build = setup
    engine = build(create(), interval_seconds=5, min_scan_seconds=0.2)
    engine.cfg.execution_websocket = True
    times = []
    stop = threading.Event()

    def step(**kwargs):
        times.append(time.monotonic())
        if len(times) == 3:
            stop.set()
            raise KeyboardInterrupt()

    def publish():  # an update every 5 ms, as the Kalshi BTC book sends
        while not stop.is_set():
            engine.changed.set()
            time.sleep(.005)

    monkeypatch.setattr(engine, "step", step)
    publisher = threading.Thread(target=publish)
    publisher.start()
    with pytest.raises(KeyboardInterrupt):
        engine.run()
    publisher.join()
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert all(.15 <= g < 1 for g in gaps), gaps  # not one per 5 ms update, nor the 5 s watchdog (Windows clocks tick ~15 ms)


def test_min_scan_seconds_must_not_be_negative(setup):
    _, create, build = setup
    with pytest.raises(ValueError, match="min_scan_seconds"):
        build(create(), min_scan_seconds=-1)


def test_recovery_reruns_only_when_the_ledger_changed(setup, monkeypatch):
    store, create, build = setup
    engine = build(create(), min_edge=.9)  # scans only: nothing traded
    calls = []
    original = engine._recover
    monkeypatch.setattr(engine, "_recover", lambda: calls.append(1) or original())
    engine.step(); engine.step(); engine.step()
    assert not calls  # recovered when built; scan records alone change nothing to recover
    engine.kalshi_broker.observe("halt", {"reason": "operator halt"})
    engine.step()
    assert len(calls) == 1 and engine.halted == "operator halt"


def stamp_books(monkeypatch, engine, kalshi_time, poly_time):
    kbook, pbook = engine.kalshi_execution_book, engine.us_execution_book

    def stamped(book, at):
        return {**book, "execution_quote": {**(book.get("execution_quote") or {}), "exchange_time": at}}
    monkeypatch.setattr(engine, "kalshi_execution_book", lambda ticker: stamped(kbook(ticker), kalshi_time))
    monkeypatch.setattr(engine, "us_execution_book", lambda: stamped(pbook(), poly_time))


@pytest.mark.parametrize("poly_time, skew, expected", [
    (1000.00, None, "ok"),                       # no check configured
    (1000.00, 0.05, "polymarket_quote_behind"),  # Polymarket 120 ms behind Kalshi
    (1000.09, 0.05, "ok"),                       # 30 ms behind
    (1000.20, 0.05, "ok"),                       # Polymarket newer
])
def test_a_polymarket_quote_trailing_kalshi_is_not_traded(setup, monkeypatch, poly_time, skew, expected):
    store, create, build = setup
    engine = build(create(), max_quote_skew=skew)
    stamp_books(monkeypatch, engine, 1000.12, poly_time)
    engine.step()
    scan = scans(store)[-1]["data"]
    intents = [e for e in store.events(kinds=("order",)) if e["data"]["status"] == "intent"]
    assert scan["reason"] == expected and bool(intents) == (expected == "ok")
    assert engine.scan_quote["quote_skew_seconds"] == pytest.approx(1000.12 - poly_time)


def test_rest_books_without_exchange_times_are_not_filtered(setup):
    store, create, build = setup
    engine = build(create(), max_quote_skew=0)
    engine.step()
    assert scans(store)[-1]["data"]["reason"] == "ok" and engine.scan_quote["quote_skew_seconds"] is None


def test_max_quote_skew_must_not_be_negative(setup):
    _, create, build = setup
    with pytest.raises(ValueError, match="max_quote_skew"):
        build(create(), max_quote_skew=-0.1)


def kbook(yes, no):
    return {"orderbook_fp": {"yes_dollars": [[str(yes), "10"]], "no_dollars": [[str(no), "10"]]}}


def test_kalshi_move_is_the_largest_top_change_within_the_window(setup, monkeypatch):
    _, create, build = setup
    engine = build(create(), kalshi_move_seconds=0.5)
    clock = iter([0.0, 0.2, 0.4, 1.0])
    monkeypatch.setattr(trader.time, "monotonic", lambda: next(clock))
    assert engine.kalshi_move({"A": kbook(.45, .53)}) == 0
    assert engine.kalshi_move({"A": kbook(.46, .53)}) == pytest.approx(.01)
    assert engine.kalshi_move({"A": kbook(.55, .44)}) == pytest.approx(.10)
    assert engine.kalshi_move({"A": kbook(.55, .44)}) == 0  # the earlier tops left the window


@pytest.mark.parametrize("move, expected", [(0.01, "ok"), (0.02, "kalshi_just_moved")])
def test_a_gap_right_after_a_kalshi_move_is_recorded_but_not_traded(setup, monkeypatch, move, expected):
    store, create, build = setup
    engine = build(create(), kalshi_move_seconds=0.5, kalshi_move_max=0.01)
    monkeypatch.setattr(engine, "kalshi_move", lambda books: move)
    engine.step()
    scan = scans(store)[-1]["data"]
    intents = [e for e in store.events(kinds=("order",)) if e["data"]["status"] == "intent"]
    assert scan["reason"] == expected and bool(intents) == (expected == "ok")
    if expected != "ok":  # the refused basket is kept for judging later
        assert scan["quote"]["filtered"]["basket"]["legs"] and scan["quote"]["legs"]


def test_filtered_scans_without_an_edge_keep_the_no_edge_reason(setup, monkeypatch):
    store, create, build = setup
    engine = build(create(), max_quote_skew=0.05, min_edge=0.9)
    stamp_books(monkeypatch, engine, 1000.12, 1000.0)
    engine.step()
    assert scans(store)[-1]["data"]["reason"] != "polymarket_quote_behind"


def test_a_pair_with_no_gap_before_fees_skips_sizing_with_the_same_reason(setup, monkeypatch):
    store, create, build = setup
    engine = build(create())
    calls = []
    real = trader.best
    monkeypatch.setattr(trader, "best", lambda *a, **k: calls.append(1) or real(*a, **k))
    monkeypatch.setattr(trader, "top_gap", lambda combo: trader.Decimal("-0.01"))
    engine.step()
    assert scans(store)[-1]["data"]["reason"] == "no_edge" and not calls
    monkeypatch.setattr(trader, "top_gap", lambda combo: trader.Decimal("0.05"))
    engine.step()
    assert calls


def test_measured_routes_without_a_gap_price_only_one_set():
    from decimal import Decimal as D
    import scan_capture
    from sum_check import Offer
    offers = {"0": [Offer("0", "kalshi", "K", ((D(".50"), D(100)),), fee_multiplier=D(1)),
                    Offer("0", "polymarket", "P", ((D(".52"), D(100)),), fee_schedule={"theta": "0.11"})],
              "1": [Offer("1", "kalshi", "K", ((D(".51"), D(100)),), fee_multiplier=D(1)),
                    Offer("1", "polymarket", "P", ((D(".50"), D(100)),), fee_schedule={"theta": "0.11"})]}
    seen = []
    real = scan_capture.price
    scan_capture.price = lambda combo, size, *a: seen.append(size) or real(combo, size, *a)
    try:
        routes = scan_capture.measure(offers, ["a", "b"], 20, D(100), lambda b: True)["routes"]
    finally:
        scan_capture.price = real
    assert max(seen) == 1 and all(not r["opportunity"] for r in routes)
