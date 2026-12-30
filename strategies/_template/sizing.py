"""Choose the basket size within the strategy's capital, order and return limits."""

from __future__ import annotations

from czquant.basket import EngineConfig, Limits, Opportunity, Quote, best_quote


def size(opp: Opportunity, limits: Limits, cfg: EngineConfig) -> Quote | None:
    """Return the feasible size with the most profit above the risk-free hurdle."""
    selected, _ = best_quote(opp, max_sets=cfg.max_sets, max_capital=limits.capital(cfg),
                             min_net=cfg.min_net, risk_free=cfg.risk_free,
                             min_apr=cfg.min_apr, max_apr=cfg.max_apr)
    return selected
