"""How big a basket may be: per-event cap, pool share, order cap and the APR test.

Defaults are the Kalshi sum check's live settings (2026-12-21): an event may hold 20% of
the pool's equity, all trades together 100%, at most 500 sets per order; a trade must
clear $0.10 after fees, beat a 5% risk-free rate compounded to payout, and have an APR
of at most 2000% (higher is usually a stale or crossed book).
"""

from __future__ import annotations

import math

from czquant.basket import EngineConfig, Limits, Opportunity, Quote, depth_sets, quote


def size(opp: Opportunity, limits: Limits, cfg: EngineConfig) -> Quote | None:
    """The size with the most profit above the risk-free hurdle that every limit allows."""
    cap = limits.capital(cfg)
    top = min(depth_sets(opp), cfg.max_sets)
    if top < 1 or cap <= 0:
        return None
    # Capital rises with size: binary-search the largest size within the cap.
    lo, hi = 0, top
    while lo < hi:
        mid = (lo + hi + 1) // 2
        q = quote(opp, mid, cfg.risk_free)
        if q is not None and q.capital <= cap:
            lo = mid
        else:
            hi = mid - 1
    if lo < 1:
        return None
    # Edge only changes where some leg moves to its next price level.
    sizes = {lo}
    for leg in opp.legs:
        cum = 0.0
        for _, qty in leg.levels:
            cum += qty
            if cum >= lo:
                break
            sizes.add(int(math.floor(cum + 1e-9)))
    best = None
    for s in sorted(x for x in sizes if 1 <= x <= lo):
        q = quote(opp, s, cfg.risk_free)
        if q is None or q.net < cfg.min_net or q.excess <= 0:
            continue
        if (cfg.min_apr is not None and q.apr < cfg.min_apr) or (cfg.max_apr is not None and q.apr > cfg.max_apr):
            continue
        if best is None or q.excess > best.excess:
            best = q
    return best
