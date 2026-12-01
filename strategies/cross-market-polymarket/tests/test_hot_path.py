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
