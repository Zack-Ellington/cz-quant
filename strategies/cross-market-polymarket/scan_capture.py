"""Record scan prices using the execution pricer, without another market connection."""
from collections.abc import Callable
from decimal import Decimal

from sum_check import Basket, Offer, price


def measure(offers: dict[str, list[Offer]], names: list[str], max_sets: int,
            capital: Decimal, fundable: Callable[[Basket], bool]) -> dict:
    legs = []
    for i, name in enumerate(names):
        k, p = offers[str(i)]
        legs.append({"name": name, "kalshi": k.ticker, "polymarket": p.ticker,
                     "kalshi_ask": k.asks[0][0] if k.asks else None,
                     "polymarket_ask": p.asks[0][0] if p.asks else None})
    routes = []
    for i, j in ((0, 1), (1, 0)):
        combo = (offers[str(i)][0], offers[str(j)][1])
        feasible = []
        one = None
        # Before fees, one set at the best asks bounds every size's net per set: when it
        # is not positive no size can profit, so only the one-set price is worth recording.
        sizes = max_sets if top_gap(combo) > 0 else 1
        for size in range(1, sizes + 1):
            basket = price(combo, size, 1, 0)
            if basket is None:
                break
            q = {"sets": size, "net": basket.net, "net_per_set": basket.edge,
                 "fee_per_set": basket.fees / size,
                 "kalshi_price": basket.legs[0]["vwap"], "polymarket_price": basket.legs[1]["vwap"]}
            if size == 1:
                one = q
            if basket.capital <= capital and fundable(basket):
                feasible.append(q)
        best = max(feasible, key=lambda q: q["net"], default=None)
        gap = max(feasible, key=lambda q: (q["net_per_set"], q["net"]), default=None)
        routes.append({"id": str(i), "name": f"{names[i]} on Kalshi + {names[j]} on Polymarket",
                       "one_set": one, "best": best, "max_gap": gap,
                       "opportunity": bool(gap and gap["net_per_set"] > 0)})
    return {"legs": legs, "routes": routes, "capital_limit": capital}


def top_gap(combo: tuple[Offer, ...]) -> Decimal:
    """1 - the sum of each leg's best ask (no fees); -1 when a leg has no ask."""
    if not all(o.asks for o in combo):
        return Decimal(-1)
    return 1 - sum((o.asks[0][0] for o in combo), Decimal(0))
