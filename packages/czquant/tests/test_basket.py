"""czquant.basket helpers, and every replay incident against the plain BasketEngine."""
import random
from decimal import Decimal

import httpx
import pytest
from czquant import basket
from czquant.basket import BasketEngine, EngineConfig, Leg, Opportunity, quote
from czquant.replay import CASES, Harness, http_error


def test_price_str_has_two_to_four_decimals():
    assert [basket.price_str(p) for p in (0.2, 0.25, 0.1234, 0.12345, 1, 0.001)] == \
        ["0.20", "0.25", "0.1234", "0.1235", "1.00", "0.001"]


def test_only_definite_4xx_counts_as_refused():
    assert basket.definitely_rejected(http_error(400))
    assert not any(basket.definitely_rejected(e) for e in
                   (http_error(408), http_error(409), http_error(429), http_error(503), httpx.ReadTimeout("t"), None))


def test_unwind_matches_the_brewers_rays_sell_back():
    # 2026-10-28: Milwaukee missed, Tampa Bay filled 106 at 0.14 plus a $0.45 fee.
    orders = [{"ticker": "MIL", "side": "bid", "count": "106", "price": "0.85"},
              {"ticker": "TB", "side": "bid", "count": "106", "price": "0.14"}]
    results = [{"filled": "0"}, {"filled": "106", "fee": "0.45", "evidence": {"levels": [["0.14", "106"]]}}]
    [o] = basket.unwind_orders(orders, results, 0.10)
    assert (o["ticker"], o["side"], o["count"], o["price"], o["reduce_only"]) == ("TB", "ask", "106", "0.04", True)


def test_stranded_reads_each_legs_own_contract():
    legs = [{"ticker": "A", "contract": "YES", "qty": 10}, {"ticker": "B", "contract": "NO", "qty": 10}]
    ctx = {"trade_id": "t", "event": "E", "intended_legs": legs}
    lots = {"1": {"market": "A", "side": "yes", "quantity": Decimal(10), "cost": Decimal(4), "context": ctx},
            "2": {"market": "B", "side": "no", "quantity": Decimal(6), "cost": Decimal(3), "context": ctx},
            "3": {"market": "C", "side": "yes", "quantity": Decimal(5), "cost": Decimal(1), "context": {"trade_id": "m"}}}
    [s] = basket.stranded(lots)
    assert (s["ticker"], s["side"], s["excess"]) == ("A", "yes", Decimal(4))
    assert basket.stranded(lots, hold={"t"}) == []


def test_a_leg_that_does_not_sell_waits_twice_as_long_each_time_up_to_the_limit():
    retry, leg, other = basket.SellBackRetry(60, 600), {"trade_id": "t", "ticker": "A"}, {"trade_id": "t", "ticker": "B"}
    assert retry.due(leg, 0)
    assert [retry.tried(leg, Decimal(0), 0) for _ in range(5)] == [120, 240, 480, 600, 600]
    assert not retry.due(leg, 599) and retry.due(leg, 600) and retry.due(other, 0)
    assert retry.tried(leg, Decimal("0.5"), 600) == 0 and retry.due(leg, 600)  # a sale starts over
    assert retry.tried(leg, Decimal(0), 600) == 120
    assert basket.SellBackRetry(60, 0).tried(leg, Decimal(0), 0) == 0  # 0 tries at every check, as before


def test_has_buyer_reads_the_side_a_sell_back_trades_against():
    book = basket.Book([(0.04, 5), (0.03, 9)], [(0.06, 0), (0.08, 5)])
    sell, buy_back = {"side": "ask", "price": "0.04"}, {"side": "bid", "price": "0.08"}
    assert basket.has_buyer(book, sell) and basket.has_buyer(book, buy_back)
    assert basket.has_buyer(book, {**sell, "price": "0.041"}) is False
    assert basket.has_buyer(book, {**buy_back, "price": "0.07"}) is False  # the 0.06 level is empty
    assert basket.has_buyer(basket.Book([], []), sell) is False
    assert basket.has_buyer(None, sell) is None


def _tx(record, reason, market, delta, cash, trade=None, side="yes", **context):
    context = {**({"trade_id": trade} if trade else {}), **context}
    return {"type": "transaction", "record_id": record, "data": {"reason": reason, "cash_delta": cash, "context": context,
            "legs": [{"market": market, "side": side, "quantity_delta": delta, "price": "0"}]}}


def test_own_lots_take_a_sale_from_its_own_trade_then_the_oldest():
    legs = [{"ticker": "A", "contract": "YES", "qty": 10}, {"ticker": "B", "contract": "YES", "qty": 10}]
    events = [_tx("1", "fill", "A", "10", "-4", "old", intended_legs=legs), _tx("2", "fill", "B", "10", "-5", "old", intended_legs=legs),
              _tx("3", "fill", "A", "6", "-3", "new", intended_legs=legs), _tx("4", "fill", "A", "-4", "1.6", "new", repair="unwind")]
    lots, settled = basket.own_lots(events)
    assert {i: (lot["quantity"], lot["cost"]) for i, lot in lots.items()} == {"1": (10, 4), "2": (10, 5), "3": (2, 1)}
    assert settled == set()
    [s] = basket.stranded(lots, settled=settled)
    assert (s["trade_id"], s["ticker"], s["excess"], s["entry"]) == ("new", "A", Decimal(2), 0.5)
    # More than the trade holds, or a sale with no trade: the rest comes from the oldest lots, as in the pool.
    lots, _ = basket.own_lots([*events, _tx("5", "fill", "A", "-3", "1", "new"), _tx("6", "fill", "A", "-1", "0.4")])
    assert {i: lot["quantity"] for i, lot in lots.items()} == {"1": 8, "2": 10}
    lots, settled = basket.own_lots([*events, _tx("7", "settlement", "A", "-12", "0", "old")])
    assert {i: lot["quantity"] for i, lot in lots.items()} == {"2": 10} and settled == {"A"}
    assert basket.stranded(lots, settled=settled) == []


def test_own_lots_hold_what_the_pool_holds_in_every_market():
    """Only the split between trades may differ from the pool's own accounting."""
    from czquant.accounting import replay
    rng = random.Random(7)
    for _ in range(50):
        events, held = [], {}
        for n in range(40):
            key = market, side = rng.choice("AB"), rng.choice(["yes", "no"])
            if held.get((market, "no" if side == "yes" else "yes")):
                continue
            sell = bool(held.get(key)) and rng.random() < 0.5
            qty = rng.randint(1, held[key]) if sell else rng.randint(1, 9)
            held[key] = held.get(key, 0) + (-qty if sell else qty)
            tx = _tx(str(n), "fill", market, str(-qty if sell else qty), "1" if sell else "-1", rng.choice(["x", "y", None]), side)
            events.append({**tx, "effective_at": str(n)})
        totals = [{}, {}]
        for total, lots in zip(totals, (replay(events).lots, basket.own_lots(events)[0]), strict=True):
            for lot in lots.values():
                key = lot["market"], lot["side"]
                total[key] = total.get(key, 0) + lot["quantity"]
        assert totals[0] == totals[1] == {k: v for k, v in held.items() if v}


def test_one_sided_reads_no_transactions_while_the_lots_are_even(tmp_path, monkeypatch):
    h = Harness(tmp_path, make_engine)
    engine, fake, _ = h.setup("live", unwind_attempts=0)
    from czquant.replay import basket as priced
    engine.execute(priced(h, 10))
    reads = []
    monkeypatch.setattr(basket, "own_lots", lambda events: reads.append(len(events)) or ({}, set()))
    assert basket.one_sided(engine.broker) == [] and reads == []
    fake.script[h.tickers[1]] = [4]
    engine.execute(priced(h, 10))
    basket.one_sided(engine.broker)
    assert reads == [5]  # the funding and four fills


def test_quote_charges_fees_and_hurdle():
    opp = Opportunity("E", [Leg("A", "bid", [(0.40, 100)]), Leg("B", "bid", [(0.50, 100)])], 1.0, 365.0)
    q = quote(opp, 10, 0.05)
    assert q and q.cost == 9.0 and q.fees == 0.35 and q.net == pytest.approx(0.65)
    assert q.excess == pytest.approx(0.65 - 9.35 * 0.05)
    assert quote(opp, 101, 0.05) is None


def test_best_quote_checks_sizes_inside_a_price_level():
    opp = Opportunity("E", [Leg("A", "bid", [(0.12, 28)]), Leg("B", "bid", [(0.86, 28)])], 1, 30)
    selected, why = basket.best_quote(opp, max_sets=500, max_capital=200, min_net=0.10,
                                      risk_free=0.05, min_apr=None, max_apr=20)
    assert why == "ok" and selected is not None and selected.sets == 27
    assert selected == quote(opp, 27, 0.05)


def test_fractional_depth_at_exact_annual_return_limit():
    opp = Opportunity("E", [Leg("A", "bid", [(0.19, 0.2), (0.26, 0.1), (0.28, 1)]),
                            Leg("B", "bid", [(0.20, 1)])], 1, 365)
    selected, _ = basket.best_quote(opp, max_sets=1, max_capital=1, min_net=0.1,
                                    risk_free=0.05, min_apr=1, max_apr=1)
    assert selected is not None and selected.capital == 0.5 and selected.apr == 1


def test_best_quote_matches_exhaustive_pricing_across_books_and_limits():
    rng = random.Random(521)
    selected_sides = set()
    for _ in range(200):
        side = rng.choice(["bid", "ask"])
        legs = []
        for ticker in ("A", "B"):
            prices = sorted(rng.sample(range(25, 76), 3), reverse=side == "ask")
            levels = [(p / 100, rng.randint(1, 60) / 10) for p in prices]
            legs.append(Leg(ticker, side, levels))
        opp = Opportunity("E", legs, 1, rng.choice([0.25, 30, 365]), rng.choice([0.5, 1, 2]))
        cap, limit = rng.randint(0, 15), rng.randint(1, 18)
        floor, ceiling = rng.choice([None, 0.5]), rng.choice([None, 20])
        net = rng.choice([0, 0.10])
        choices = [q for size in range(1, limit + 1) if (q := quote(opp, size, 0.05)) is not None
                   and q.capital <= cap and q.net >= net and q.excess > 0
                   and (floor is None or q.apr >= floor) and (ceiling is None or q.apr <= ceiling)]
        expected = max(choices, key=lambda q: q.excess, default=None)
        selected, why = basket.best_quote(opp, max_sets=limit, max_capital=cap, min_net=net,
                                          risk_free=0.05, min_apr=floor, max_apr=ceiling)
        assert selected == expected
        assert (why == "ok") == (expected is not None)
        if selected:
            selected_sides.add(side)
    assert selected_sides == {"bid", "ask"}


def simple_size(opp, limits, cfg):
    """Largest size within the cap and order cap that clears min_net."""
    for sets in range(min(basket.depth_sets(opp), cfg.max_sets), 0, -1):
        q = quote(opp, sets, cfg.risk_free)
        if q and q.capital <= limits.capital(cfg) and q.net >= cfg.min_net:
            return q
    return None


def make_engine(store, pool, adapter, books, universe, **config):
    from czquant.replay import always_detector
    return BasketEngine(EngineConfig(**config), store, pool, adapter, books, universe, always_detector, simple_size)


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_incident(case, tmp_path):
    case.run(Harness(tmp_path, make_engine))


def test_dry_run_needs_live_and_pool_mode_must_match(tmp_path):
    h = Harness(tmp_path, make_engine)
    from czquant.replay import always_detector
    with pytest.raises(ValueError, match="dry_run requires live"):
        h.setup("paper", dry_run=True)
    _, fake, store = h.setup("live")
    with pytest.raises(ValueError, match="paper runs need a paper pool"):
        BasketEngine(EngineConfig(), store, "replay-live", fake, h.books, h.universe,
                     always_detector, simple_size)
