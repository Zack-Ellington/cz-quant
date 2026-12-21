"""Pricing for hedged execution: rest a bid on Kalshi, hedge on Polymarket US when it fills.

A set is one contract on each outcome, so it pays $1. Bidding b for outcome i on Kalshi
locks in a profit if outcome j (the other one) can then be bought on Polymarket US for
less than 1 - b - fees. The resting bid is placed at the highest tick that still locks
`min_edge` per set at Polymarket's current ask, but never above one tick over Kalshi's
best bid (a higher bid would only give edge away) and never at or through Kalshi's ask
(post-only: it must rest, not trade).

Why Kalshi rests and Polymarket US hedges: on the BTC 15-minute markets Kalshi moves
first and Polymarket US quoters follow 100-300 ms later. A resting Kalshi bid fills when
Kalshi's price falls through it; the hedge, the other outcome on Polymarket US, has then
usually not yet risen. The reverse (resting on the slower venue) is the quote that gets
picked off.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

from czquant.book import levels as book_levels
from czquant.paper import KALSHI_MAKER, MAKER_FEE_TYPES

from sum_check import Offer, leg_fee, walk

CENT = Decimal("0.01")


def maker_rate(schedule: dict[str, Any]) -> Decimal:
    """Kalshi's maker fee coefficient for a series: 0.0175 x multiplier, or 0 without maker fees."""
    if schedule.get("fee_type", "quadratic") not in MAKER_FEE_TYPES:
        return Decimal(0)
    return KALSHI_MAKER * Decimal(str(schedule.get("fee_multiplier", "1")))


def maker_fee(rate: Decimal, price: Decimal, sets: int) -> Decimal:
    """Kalshi's maker fee for one fill of `sets` at `price`, rounded up to the cent."""
    return (rate * sets * price * (1 - price)).quantize(CENT, rounding=ROUND_CEILING)


@dataclass(frozen=True)
class MakerQuote:
    """One resting Kalshi bid and the Polymarket US leg that hedges it."""
    role: str  # outcome index of the Kalshi bid
    ticker: str
    contract: str
    limit: Decimal  # the price bid for `contract`
    sets: int
    best_bid: Decimal | None  # Kalshi's best bid for `contract` when quoted
    hedge: dict[str, Any]  # the Polymarket US leg: role, ticker, contract, tick, fee_coefficient, ask
    edge: Decimal  # per set, if it fills and the hedge is bought at the quoted ask

    @property
    def leading(self) -> bool:
        """Whether the bid is the best on Kalshi (ordinary sellers reach it first)."""
        return self.best_bid is None or self.limit > self.best_bid

    def key(self) -> tuple[str, str, Decimal]:
        return (self.ticker, self.contract, self.limit)

    def summary(self) -> dict[str, Any]:
        return {"role": self.role, "ticker": self.ticker, "contract": self.contract, "limit": str(self.limit),
                "sets": self.sets, "best_bid": None if self.best_bid is None else str(self.best_bid),
                "leading": self.leading, "edge": str(self.edge),
                "hedge": {k: str(v) for k, v in self.hedge.items()}}


def best_bid(raw_book: dict[str, Any], contract: str) -> Decimal | None:
    bids = book_levels(raw_book)[contract.lower()]
    return bids[0][0] if bids else None


def quotes(offers: dict[str, list[Offer]], kbooks: dict[str, dict[str, Any]], sets: int,
           min_edge: Decimal, rate: Decimal) -> tuple[list[MakerQuote], str]:
    """The resting Kalshi bids that could be shown now, best first, or ([], why).

    `offers` is the scan's offers per outcome role ("0", "1"); `kbooks` the Kalshi books
    by ticker. There are two candidates (bid outcome 0 and hedge with 1, or the reverse):
    a leading bid ranks first, then the larger edge. Only one is ever shown at a time:
    on a single Kalshi market, bids on both outcomes would net against each other.
    """
    if sets < 1:
        return [], "capital_limit"
    roles = sorted(offers)
    if len(roles) != 2:
        return [], "needs_two_outcomes"
    found: list[MakerQuote] = []
    why = "no_maker_price"
    for role, other in ((roles[0], roles[1]), (roles[1], roles[0])):
        kalshi = next((o for o in offers[role] if o.venue == "kalshi"), None)
        hedge = next((o for o in offers[other] if o.venue == "polymarket_us"), None)
        if kalshi is None or hedge is None:
            continue
        size = min(sets, int(sum((q for _, q in hedge.asks), Decimal(0))))
        if size < 1:
            why = "no_hedge_depth"
            continue
        fills = walk(hedge, Decimal(size))
        if not fills:
            why = "no_hedge_depth"
            continue
        hedge_cost = (sum((p * q for p, q in fills), Decimal(0)) + leg_fee(hedge, fills)) / size
        top = best_bid(kbooks[kalshi.ticker], kalshi.contract)
        ask = kalshi.asks[0][0] if kalshi.asks else None
        tick = kalshi.tick
        # Highest tick that still locks min_edge per set after the maker fee.
        limit = ((1 - hedge_cost - min_edge) / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
        while limit >= tick and 1 - limit - maker_fee(rate, limit, size) / size - hedge_cost < min_edge:
            limit -= tick
        caps = [limit]
        if top is not None:
            caps.append(top + tick)
        if ask is not None:
            caps.append(ask - tick)
        limit = min(caps)
        if limit < tick:
            continue
        edge = 1 - limit - maker_fee(rate, limit, size) / size - hedge_cost
        candidate = MakerQuote(role, kalshi.ticker, kalshi.contract, limit, size, top,
                               {"role": other, "ticker": hedge.ticker, "contract": hedge.contract,
                                "venue": hedge.venue, "tick": hedge.tick,
                                "fee_coefficient": dict(hedge.fee_schedule or ()).get("theta", "0"),
                                "ask": fills[-1][0]}, edge)
        found.append(candidate)
    found.sort(key=lambda q: (q.leading, q.edge), reverse=True)
    return found, ("ok" if found else why)
