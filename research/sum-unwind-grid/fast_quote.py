"""`czquant.basket.best_quote`, vectorised. The grid prices tens of millions of books.

Same arithmetic in the same order, so the chosen size and the reason match the original;
`tests/test_fast_quote.py` compares them on random books. The winning size is priced by the
original `quote`.
"""

from __future__ import annotations

import numpy as np
from czquant import basket

ORIGINAL = basket.best_quote


def _totals(leg: basket.Leg, multiplier: float, limit: int) -> tuple[np.ndarray, np.ndarray]:
    """Cumulative cost and rounded fee for 1, 2, ... sets, up to the leg's depth."""
    yes, base, sizes = [], [], []
    depth = notional = fee_base = 0.0
    nxt = 1
    for price, quantity in leg.levels:
        last = min(int(np.floor(depth + quantity + 1e-9)), limit)
        if last >= nxt:
            s = np.arange(nxt, last + 1, dtype=float)
            take = np.minimum(s - depth, quantity)
            yes.append(notional + take * price)
            base.append(fee_base + take * price * (1 - price))
            sizes.append(s)
            nxt = last + 1
        if nxt > limit:
            break
        depth += quantity
        notional += quantity * price
        fee_base += quantity * price * (1 - price)
    if not sizes:
        return np.empty(0), np.empty(0)
    y, b, s = np.concatenate(yes), np.concatenate(base), np.concatenate(sizes)
    fee = np.ceil(np.round(basket.TAKER_COEF * multiplier * b * 100, 6)) / 100
    return (y if leg.side == "bid" else s - y), fee


def best_quote(opp: basket.Opportunity, *, max_sets: int, max_capital: float, min_net: float, risk_free: float,
               min_apr: float | None, max_apr: float | None) -> tuple[basket.Quote | None, str]:
    days = max(opp.days, basket.MIN_DAYS)
    hurdle = (1 + risk_free) ** (days / 365) - 1
    legs = [_totals(leg, opp.fee_mult, max_sets) for leg in opp.legs]
    n = min(len(paid) for paid, _ in legs)
    if not n:
        return None, "no_edge"
    cost, fees = np.zeros(n), np.zeros(n)
    for paid, fee in legs:
        cost += paid[:n]
        fees += fee[:n]
    capital = np.round(cost + fees, 6)
    over = np.flatnonzero(capital > max_capital)
    if over.size:
        n = int(over[0])
        if not n:
            return None, "capital_limit"
        cost, capital = cost[:n], capital[:n]
    payout = opp.payout_per_set * np.arange(1, n + 1)
    net = np.round(payout - capital, 6)
    small = net < min_net
    excess = np.round(net - capital * hurdle, 6)
    poor = ~small & (excess <= 0)
    rest = ~small & ~poor
    low = high = np.zeros(n, dtype=bool)
    if rest.any() and (min_apr is not None or max_apr is not None):
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            apr = np.minimum(np.expm1(np.log1p(net / capital) * 365 / days), basket.APR_CAP)
        if min_apr is not None:
            low = rest & (apr < min_apr)
        if max_apr is not None:
            high = rest & ~low & (apr > max_apr)
    good = rest & ~low & ~high
    if good.any():
        size = int(np.argmax(np.where(good, excess, -np.inf))) + 1
        return basket.quote(opp, size, risk_free), "ok"
    code = np.select([small & (payout > cost), poor, low, high], [1, 2, 3, 4], 0)
    last = np.flatnonzero(code)
    names = ("no_edge", "below_min_net", "below_risk_free", "below_min_apr", "above_max_apr")
    return None, names[int(code[last[-1]])] if last.size else "no_edge"


def install() -> None:
    basket.best_quote = best_quote
