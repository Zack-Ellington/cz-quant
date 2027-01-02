"""REST fallback for the order-book feed, for running without a Kalshi API key.

Polls GET /markets/orderbooks in batches of 100 into the same OrderBookStore the
websocket feed (czquant.kalshi_feed.KalshiWSFeed) fills. A full sweep takes a few seconds.
"""

from __future__ import annotations

import asyncio
import logging
import time

from czquant.kalshi_feed import OrderBookStore, parse_book

log = logging.getLogger("feeds")


class RestPollFeed:
    mode = "rest_poll"

    def __init__(self, store: OrderBookStore, client):
        self.store = store
        self.client = client
        self.wanted: list[str] = []
        self.sweeps = 0
        self.last_sweep_s = None
        self.errors = 0

    def set_tickers(self, tickers):
        self.wanted = sorted(tickers)

    async def run(self):
        while True:
            started = time.monotonic()
            tickers = list(self.wanted)
            for i in range(0, len(tickers), 100):
                try:
                    books = await asyncio.to_thread(self.client.orderbooks, tickers[i : i + 100])
                except Exception as e:
                    self.errors += 1
                    log.warning("orderbook poll failed: %s", e, exc_info=True)
                    continue
                for t, raw in books.items():
                    b = parse_book(raw)
                    yes = [(p, q) for p, q in b.yes_bids]
                    no = [(round(1 - p, 6), q) for p, q in b.yes_asks]
                    self.store.snapshot(t, yes, no)
            self.sweeps += 1
            self.last_sweep_s = round(time.monotonic() - started, 2)
            await asyncio.sleep(0.5 if tickers else 2)

    def status(self):
        return {"mode": self.mode, "connected": True, "subscribed": len(self.wanted),
                "sweeps": self.sweeps, "sweep_seconds": self.last_sweep_s, "errors": self.errors}
