"""czquant.basket helpers, and every replay incident against the plain BasketEngine."""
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


def test_quote_charges_fees_and_hurdle():
    opp = Opportunity("E", [Leg("A", "bid", [(0.40, 100)]), Leg("B", "bid", [(0.50, 100)])], 1.0, 365.0)
    q = quote(opp, 10, 0.05)
    assert q and q.cost == 9.0 and q.fees == 0.35 and q.net == pytest.approx(0.65)
    assert q.excess == pytest.approx(0.65 - 9.35 * 0.05)
    assert quote(opp, 101, 0.05) is None


def simple_size(opp, limits, cfg):
    """Largest size within the cap and order cap that clears min_net."""
    for sets in range(min(basket.depth_sets(opp), cfg.max_sets), 0, -1):
        q = quote(opp, sets, cfg.risk_free)
        if q and q.capital <= limits.capital(cfg) and q.net >= cfg.min_net:
            return q
    return None


def make_engine(store, pool, adapter, books, universe, **config):
    from czquant.replay import always_detector
    engine = BasketEngine(EngineConfig(**config), store, pool, adapter, books, universe, always_detector, simple_size)
    return engine


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_incident(case, tmp_path):
    case.run(Harness(tmp_path, make_engine))


def test_dry_run_needs_live_and_pool_mode_must_match(tmp_path):
    h = Harness(tmp_path, make_engine)
    from czquant.replay import always_detector
    with pytest.raises(ValueError, match="dry_run requires live"):
        h.setup("paper", dry_run=True)
    engine, fake, store = h.setup("live")
    with pytest.raises(ValueError, match="paper runs need a paper pool"):
        BasketEngine(EngineConfig(), store, "replay-live", fake, h.books, h.universe,
                     always_detector, simple_size)
