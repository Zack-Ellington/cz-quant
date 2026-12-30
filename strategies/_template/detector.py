"""The strategy's rule: one book state in, one opportunity (or None) out.

The engine calls `detect` on every scan, and backtests import this same file, so the
rule that is tested on history is the rule that trades. Keep it pure: no I/O, no clock,
no ledger. Everything it needs comes in through `info` (from the universe) and `books`.

Example rule (the Kalshi sum check): in an event where exactly one outcome must win,
buying YES on every leg pays $1 per set, and buying NO on every leg pays $(n - 1). If the
best prices make either basket cheaper than its payout, that is an opportunity. Fees and
depth are the sizer's job; they only make a basket worse, so this never hides a real gap.
"""

from __future__ import annotations

from czquant.basket import Book, Leg, Opportunity


def detect(event: str, info: dict, books: dict[str, Book]) -> Opportunity | None:
    """`info`: {"tickers": [...], "days": days to payout, "fee_mult": series fee multiplier}.

    The event must be one you have checked is exhaustive (exactly one leg wins); the
    template only trades events listed in its config.
    """
    tickers = info["tickers"]
    if len(tickers) < 2 or any(t not in books for t in tickers):
        return None
    n = len(tickers)
    long_ok = all(books[t].yes_asks for t in tickers)
    short_ok = all(books[t].yes_bids for t in tickers)
    # Edge per set at the best prices: payout minus cost.
    long_edge = 1.0 - sum(books[t].yes_asks[0][0] for t in tickers) if long_ok else 0.0
    short_edge = (n - 1) - sum(1 - books[t].yes_bids[0][0] for t in tickers) if short_ok else 0.0
    if max(long_edge, short_edge) <= 1e-9:
        return None
    days, fee_mult = float(info.get("days", 1.0)), float(info.get("fee_mult", 1.0))
    if long_edge >= short_edge:
        legs = [Leg(t, "bid", list(books[t].yes_asks)) for t in tickers]
        return Opportunity(event, legs, 1.0, days, fee_mult, {"side": "long"})
    legs = [Leg(t, "ask", list(books[t].yes_bids)) for t in tickers]
    return Opportunity(event, legs, float(n - 1), days, fee_mult, {"side": "short"})
