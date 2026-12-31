"""Kalshi sum check with automatic sell-back of excess contracts.

Paper by default. --live can submit real orders. Use --live --dry-run to record
order requests on a live pool without sending them.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from decimal import Decimal

from czquant.basket import Book, SellBackRetry, has_buyer, one_sided, reconcile_lots, unwind
from czquant.basket import count_str as _count
from paper_ws import Config, Engine, Quote, log
from paper_ws import main as run_main


@dataclass
class UnwindConfig(Config):
    unwind_slippage: float = 0.10
    unwind_attempts: int = 3
    unwind_delay: float = 1.0
    reconcile_every: float = 60.0  # seconds between checks of held baskets for one-sided legs
    reconcile_after: float = 120.0  # a basket this recent is left to its own repair
    reconcile_retry_max: float = 3600.0  # longest wait between tries to sell a leg nobody buys
    hold_trades: list = field(default_factory=list)  # trade IDs whose legs are never sold back


class UnwindEngine(Engine):
    strategy = "kalshi_sum_check_unwind"
    config_cls = UnwindConfig
    cfg: UnwindConfig

    def _held(self, order: dict) -> Decimal:
        """Contracts this pool can still close on the order's side (reduce-only limit)."""
        return self.broker.closing_quantity(order)

    def _init_state(self, cfg):
        super()._init_state(cfg)
        self.sell_retry = SellBackRetry(self.cfg.reconcile_every, self.cfg.reconcile_retry_max)

    def _extra_tasks(self) -> list:
        return [self.reconcile_loop()] if self.cfg.reconcile_every > 0 else []

    async def reconcile_loop(self):
        """Sell back one-sided legs the per-basket repair never saw: baskets held when the
        trader (re)started, or left open by an error that stopped it mid-basket."""
        while not self._closing.is_set():
            if self._outside_window():
                await self._closing.wait()
                return
            try:
                await self.reconcile()
            except Exception:
                log.exception("RECONCILE failed; next try in %ss", self.cfg.reconcile_every)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._closing.wait(), self.cfg.reconcile_every)

    def _held_trades(self):
        now = self._now()
        recent = {t for t, at in self._sent_trades.items() if now - at < self.cfg.reconcile_after}
        return set(self.cfg.hold_trades) | recent

    async def reconcile(self):
        return await reconcile_lots(one_sided(self.broker, self._held_trades()), slippage=self.cfg.unwind_slippage,
                                    held=self._held, submit=self.submit_legs, observe=self.broker.observe, logger=log,
                                    retry=self.sell_retry, clock=self._now, buyer=self._buyer)

    def _buyer(self, order: dict) -> bool | None:
        """Does the current book hold anyone to sell to? None when it is missing or old: then one try will tell."""
        book = self.store.book(order["ticker"]) if self.store.age(order["ticker"]) <= self.cfg.stale_seconds else None
        return has_buyer(None if book is None else Book(book.yes_bids, book.yes_asks), order)

    async def _wait(self, seconds: float):
        if seconds:
            await asyncio.sleep(seconds)

    async def repair(self, q: Quote, context: dict, orders: list, results: list):
        record = await unwind(orders, results, context, slippage=self.cfg.unwind_slippage,
                              attempts=self.cfg.unwind_attempts, delay=self.cfg.unwind_delay,
                              held=self._held, submit=self.submit_legs, logger=log, wait=self._wait)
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
    p.add_argument("--reconcile-retry-max", dest="reconcile_retry_max", type=float, default=d.reconcile_retry_max,
                   help="longest wait before offering a leg nobody bought again; the wait doubles from --reconcile-every (3600)")


if __name__ == "__main__":
    run_main(engine_cls=UnwindEngine, add_arguments=add_arguments)
