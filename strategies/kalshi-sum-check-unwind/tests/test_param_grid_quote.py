import random

from czquant import basket
from param_grid import fast_quote


def test_matches_the_original_on_random_books():
    rng, traded, reasons = random.Random(7), 0, set()
    for _ in range(6000):
        n = rng.randint(2, 7)
        side = rng.choice(("bid", "ask"))
        weights = [rng.random() + 0.05 for _ in range(n)]
        total = sum(weights)
        gap = rng.uniform(-0.03, 0.12)
        legs = []
        for w in weights:
            fair = w / total
            top = round(min(0.99, max(0.001, fair * (1 - gap) if side == "bid" else fair * (1 + gap))), rng.choice((2, 3)))
            step = 0.01 if side == "bid" else -0.01
            levels = [(round(top + i * step, 4), rng.choice((rng.randint(1, 400), round(rng.uniform(0.01, 60), 2))))
                      for i in range(rng.randint(1, 6)) if 0 < top + i * step < 1]
            legs.append(basket.Leg("t", side, levels))
        opp = basket.Opportunity("E", legs, 1 if side == "bid" else n - 1, rng.choice((0.01, 0.5, 3, 40, 300)),
                                 rng.choice((0.5, 1, 1.0)))
        rules = {"max_sets": rng.choice((5, 500)), "max_capital": rng.choice((0.5, 20, 50, 1000, 1e9)),
                 "min_net": rng.choice((0.01, 0.05, 0.1, 1)), "risk_free": rng.choice((0, 0.05)),
                 "min_apr": rng.choice((None, 0.1, 1.0)), "max_apr": rng.choice((None, 20.0))}
        want, got = fast_quote.ORIGINAL(opp, **rules), fast_quote.best_quote(opp, **rules)
        assert got == want, (opp, rules)
        traded += want[0] is not None
        reasons.add(want[1])
    assert traded > 500
    assert reasons >= {"ok", "no_edge", "below_min_net", "below_risk_free", "below_min_apr", "above_max_apr", "capital_limit"}
