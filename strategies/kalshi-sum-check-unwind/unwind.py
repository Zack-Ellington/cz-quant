"""Sum check that sells back a partial basket. Paper only: nothing here can send an order.

Everything up to execution is the kalshi_sum_check paper trader (../kalshi_sum_check/paper_ws.py).
When the legs fill unequal quantities, the complete sets (the smallest fill across legs)
are kept and every contract above that is sold back at once with reduce-only IOC orders:
  * a YES leg is sold no lower than its entry price minus --unwind-slippage;
  * a NO leg (bought through a YES ask) is closed by buying YES back no higher than
    its entry YES price plus --unwind-slippage;
  * up to --unwind-attempts tries, --unwind-delay seconds apart, each on a fresh book.
Whatever cannot be sold within that limit stays open and settles like any other lot.

Usage
  uv run python unwind.py --feed rest
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from paper_ws import Config, Engine, Quote, leg_cost, log
from paper_ws import main as run_main

CENT = 0.01
SUB_CENT = 0.001  # Kalshi's tick in the tails: many basket legs trade below a cent


from pricing import price_str  # noqa: E402


def _limit(price: float) -> float:
    """A sell floor on the venue's grid: whole cents, or the smallest tick below one cent."""
    return round(price, 2) if price >= CENT else SUB_CENT


def _count(quantity: Decimal) -> str:
    return format(quantity.normalize(), "f")


@dataclass
class UnwindConfig(Config):
    unwind_slippage: float = 0.10
    unwind_attempts: int = 3
    unwind_delay: float = 1.0
    reconcile_every: float = 60.0  # seconds between checks of held baskets for one-sided legs
    reconcile_after: float = 120.0  # a basket this recent is left to its own repair
    hold_trades: list = field(default_factory=list)  # trade IDs whose legs are never sold back


def unwind_orders(orders: list, results: list, slippage: float) -> list[dict]:
    """Reduce-only IOC orders that leave every leg at the smallest fill."""
    filled = [(Decimal(str(result.get("filled") or 0)), leg_cost(order, result)[1])
              for order, result in zip(orders, results, strict=True)]
    keep = min(qty for qty, _ in filled)
    out = []
    for order, (qty, paid) in zip(orders, filled, strict=True):
        excess = qty - keep  # exact: fills can be fractions of a contract
        if excess <= 0:
            continue
        entry = paid / float(qty)  # per contract, fee included: the price that would break even
        if order["side"] == "bid":  # held YES: sell it
            side, limit = "ask", _limit(entry - slippage)
        else:  # held NO: buy YES back; NO cost c means YES price 1 - c
            side, limit = "bid", 1 - _limit(entry - slippage)
        out.append({"ticker": order["ticker"], "side": side, "count": _count(excess),
                    "price": price_str(limit), "time_in_force": "immediate_or_cancel",
                    "self_trade_prevention_type": "taker_at_cross", "reduce_only": True})
    return out


def stranded(lots: dict, hold=()) -> list[dict]:
    """Legs held beyond complete baskets, per trade, from the pool's open lots.

    Lots carry their basket's context (trade_id, side, intended_legs). A basket holds as
    many complete sets as its least-filled leg; anything above that on a leg is one-sided.
    Each item: {trade_id, event, ticker, side ("yes"/"no"), excess, entry (per contract)}.
    """
    trades: dict = {}
    for lot in lots.values():
        c = lot.get("context") or {}
        if not c.get("trade_id") or not c.get("intended_legs") or c.get("repair"):
            continue
        t = trades.setdefault(c["trade_id"], {"context": c, "legs": {}})
        side = "yes" if c.get("side") == "long" else "no"
        if lot["side"] != side:
            continue
        q, cost = t["legs"].get(lot["market"], (Decimal(0), Decimal(0)))
        t["legs"][lot["market"]] = (q + Decimal(str(lot["quantity"])), cost + Decimal(str(lot["cost"])))
    out = []
    for trade_id, t in trades.items():
        if trade_id in hold:
            continue
        c = t["context"]
        tickers = [leg["ticker"] for leg in c["intended_legs"]]
        sets = min(t["legs"].get(k, (Decimal(0), 0))[0] for k in tickers)
        for k in tickers:
            q, cost = t["legs"].get(k, (Decimal(0), Decimal(0)))
            if q > sets:
                out.append({"trade_id": trade_id, "event": c.get("event"), "ticker": k,
                            "side": "yes" if c.get("side") == "long" else "no",
                            "excess": q - sets, "entry": float(cost / q)})
    return out


def stranded_orders(items: list, slippage: float) -> list[dict]:
    """Reduce-only IOC sell-backs for stranded legs, no worse than entry minus slippage."""
    out = []
    for it in items:
        limit = _limit(it["entry"] - slippage)
        side, price = ("ask", limit) if it["side"] == "yes" else ("bid", 1 - limit)
        out.append({"ticker": it["ticker"], "side": side, "count": _count(it["excess"]),
                    "price": price_str(price), "time_in_force": "immediate_or_cancel",
                    "self_trade_prevention_type": "taker_at_cross", "reduce_only": True})
    return out


class UnwindEngine(Engine):
    strategy = "kalshi_sum_check_unwind"
    config_cls = UnwindConfig
    cfg: UnwindConfig

    def _held(self, order: dict) -> Decimal:
        """Contracts this pool can still close on the order's side (reduce-only limit)."""
        return self.broker.closing_quantity(order)

    def _extra_tasks(self) -> list:
        return [self.reconcile_loop()] if self.cfg.reconcile_every > 0 else []

    async def reconcile_loop(self):
        """Sell back one-sided legs the per-basket repair never saw: baskets held when the
        trader (re)started, or left open by an error that stopped it mid-basket."""
        while True:
            try:
                await self.reconcile()
            except Exception:
                log.exception("RECONCILE failed; next try in %ss", self.cfg.reconcile_every)
            await asyncio.sleep(self.cfg.reconcile_every)

    async def reconcile(self):
        now = time.time()
        recent = {t for t, at in self._sent_trades.items() if now - at < self.cfg.reconcile_after}
        items = list(stranded(self.broker.state().lots, set(self.cfg.hold_trades) | recent))
        for it, order in zip(items, stranded_orders(items, self.cfg.unwind_slippage), strict=True):
            n = min(Decimal(order["count"]), Decimal(self._held(order)))
            if n <= 0:
                continue
            context = {"trade_id": it["trade_id"], "event": it["event"], "repair": "reconcile"}
            log.warning("RECONCILE %s %s: %s one-sided (entry %.4f); selling back at %s",
                        it["trade_id"], it["ticker"], n, it["entry"], order["price"])
            try:
                result = (await self.submit_legs([{**order, "count": _count(n), "client_order_id": str(uuid.uuid4())}],
                                                 context))[0]
                sold = result.get("filled", "0")
            except Exception as exc:
                log.warning("RECONCILE %s refused: %s", it["ticker"], exc, exc_info=True)
                sold = "0"
            self.broker.observe("basket_reconcile", {**context, "ticker": it["ticker"],
                                                     "excess": str(n), "sold": str(sold), "price": order["price"]})

    async def repair(self, q: Quote, context: dict, orders: list, results: list):
        legs = {o["ticker"]: o for o in unwind_orders(orders, results, self.cfg.unwind_slippage)}
        planned = {t: Decimal(o["count"]) for t, o in legs.items()}
        sold = dict.fromkeys(planned, Decimal(0))
        for attempt in range(self.cfg.unwind_attempts):
            pending = []
            for t, order in legs.items():
                left = planned[t] - sold[t]
                n = min(left, Decimal(self._held(order)))
                if n < left:
                    log.warning("UNWIND %s %s: %s left to sell, %s held", t, order["side"], left, n)
                if n > 0:
                    pending.append({**order, "count": _count(n), "client_order_id": str(uuid.uuid4())})
            if not pending:
                break
            if attempt:
                await asyncio.sleep(self.cfg.unwind_delay)
            # One refused leg must neither stop the trader nor hide what the others sold.
            outcomes = await asyncio.gather(
                *(self.submit_legs([o], {**context, "repair": "unwind", "attempt": attempt + 1}) for o in pending),
                return_exceptions=True)
            for order, outcome in zip(pending, outcomes, strict=True):
                if isinstance(outcome, Exception):
                    log.warning("UNWIND %s attempt %d refused: %s", order["ticker"], attempt + 1, outcome)
                elif isinstance(outcome, BaseException):
                    raise outcome
                else:
                    sold[order["ticker"]] += Decimal(str(outcome[0].get("filled") or 0))
        self.broker.observe("basket_unwind", {"context": context,
            "complete": all(sold[t] >= n for t, n in planned.items()),
            "legs": [{"ticker": t, "excess": float(n), "sold": float(sold[t])} for t, n in planned.items()]})
        log.info("UNWIND %s sold %s of %s", q.event,
                 {t: _count(n) for t, n in sold.items()}, {t: _count(n) for t, n in planned.items()})


def add_arguments(p, d):
    p.add_argument("--unwind-slippage", dest="unwind_slippage", type=float, default=d.unwind_slippage,
                   help="worst price per contract below break-even when selling back (0.10)")
    p.add_argument("--unwind-attempts", dest="unwind_attempts", type=int, default=d.unwind_attempts,
                   help="tries to sell back the unhedged legs (3)")
    p.add_argument("--unwind-delay", dest="unwind_delay", type=float, default=d.unwind_delay,
                   help="seconds between tries (1)")
    p.add_argument("--hold-trade", dest="hold_trades", action="append", default=list(d.hold_trades),
                   help="trade ID whose one-sided legs are kept, never sold back (repeatable)")
    p.add_argument("--reconcile-every", dest="reconcile_every", type=float, default=d.reconcile_every,
                   help="seconds between checks for one-sided legs (60; 0 turns it off)")


if __name__ == "__main__":
    run_main(engine_cls=UnwindEngine, add_arguments=add_arguments)
