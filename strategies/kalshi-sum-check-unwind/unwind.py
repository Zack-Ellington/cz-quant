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
from dataclasses import dataclass, field
from decimal import Decimal


from paper_ws import Config, Engine, Quote, leg_cost, log, main as run_main

from czquant.basket import (CENT, SUB_CENT, count_str as _count, reconcile_lots, sell_floor as _limit,  # noqa: F401
                            stranded, stranded_orders, unwind, unwind_orders)
from pricing import price_str  # noqa: E402,F401


@dataclass
class UnwindConfig(Config):
    unwind_slippage: float = 0.10
    unwind_attempts: int = 3
    unwind_delay: float = 1.0
    reconcile_every: float = 60.0  # seconds between checks of held baskets for one-sided legs
    reconcile_after: float = 120.0  # a basket this recent is left to its own repair
    hold_trades: list = field(default_factory=list)  # trade IDs whose legs are never sold back


class UnwindEngine(Engine):
    strategy = "kalshi_sum_check_unwind"
    config_cls = UnwindConfig
    cfg: UnwindConfig

    def _held(self, order: dict) -> Decimal:
        """Contracts this pool can still close on the order's side (reduce-only limit)."""
        return self.broker._closing_quantity(order)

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
        return await reconcile_lots(self.broker.state().lots, set(self.cfg.hold_trades) | recent,
                             slippage=self.cfg.unwind_slippage, held=self._held, submit=self.submit_legs,
                             observe=self.broker.observe, logger=log)

    async def repair(self, q: Quote, context: dict, orders: list, results: list):
        record = await unwind(orders, results, context, slippage=self.cfg.unwind_slippage,
                              attempts=self.cfg.unwind_attempts, delay=self.cfg.unwind_delay,
                              held=self._held, submit=self.submit_legs, logger=log)
        self.broker.observe("basket_unwind", {"context": context, "complete": record["complete"], "legs": record["legs"]})
        log.info("UNWIND %s sold %s of %s", q.event,
                 {t: _count(n) for t, n in record["sold"].items()}, {t: _count(n) for t, n in record["planned"].items()})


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
