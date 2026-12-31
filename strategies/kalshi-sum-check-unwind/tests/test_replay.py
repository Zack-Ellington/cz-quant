"""Every shared incident (czquant.replay.CASES), run against the sum check's own engine.

The adapter drives UnwindEngine's real code: `scan` is one `_allocate` pass (evaluate,
risk limits, gapgate, re-check, send), `execute` is `send_basket` (the path after the
re-check), `reconcile` and `_resume` are the engine's own. The harness books are loaded into
the engine's OrderBookStore through its public interface (snapshot, books[t].updated,
exchange_ts, stream_since); the websocket feed itself is not run.
"""
import asyncio
import time
from types import SimpleNamespace
from typing import Any, cast

import paper_ws
import pytest
from classifier import EXHAUSTIVE
from czquant import Broker
from czquant.basket import Quote as SharedQuote
from czquant.replay import CASES, Harness
from paper_ws import Quote
from unwind import UnwindConfig, UnwindEngine

NAMES = {"max_book_age": "stale_seconds"}  # EngineConfig name -> sum check name


class SumCheckTarget:
    def __init__(self, store, pool, adapter, books, universe, **config):
        cfg = {NAMES.get(k, k): v for k, v in config.items()}
        portfolio = f"test-{pool}"
        if not any(g["id"] == portfolio for g in store.reporting_portfolios()):
            store.create_portfolio(portfolio, [pool])
        self.engine = UnwindEngine(UnwindConfig(confirm_seconds=0.0, **cfg), portfolio=portfolio)
        e = self.engine
        e.broker = Broker(e.account, pool, adapter, e.run_id)  # the harness venue, not Kalshi
        e.venue.prefetch = lambda tickers: None
        e.feed = cast(Any, SimpleNamespace(mode="websocket", status=dict))
        self.books = books
        now = time.time()
        e.universe = {ev: {"title": ev, "series": "KXFAKE", "category": "test", "class": EXHAUSTIVE, "eligible": True,
                           "class_reason": "numeric strikes", "numeric": True, "settle_source": "test",
                           "settle_ts": now + u["days"] * 86400, "fee_type": "quadratic",
                           "fee_mult": u["fee_mult"], "tickers": list(u["tickers"]),
                           "outcomes": {t: t for t in u["tickers"]}} for ev, u in universe.items()}
        e.ticker_event = {t: ev for ev, u in e.universe.items() for t in u["tickers"]}
        e._resume()

    @property
    def broker(self):
        return self.engine.broker

    @property
    def halted(self):
        return self.engine.halted

    def _load_books(self):
        e, now = self.engine, time.time()
        e.store.stream_since = None  # books age from their last message
        for t in e.ticker_event:
            raw = self.books.fake.book(t)["orderbook_fp"]
            e.store.snapshot(t, [(float(p), float(q)) for p, q in raw["yes_dollars"]],
                             [(float(p), float(q)) for p, q in raw["no_dollars"]])
            e.store.books[t].updated = now - self.books.age
        e.store.exchange_ts = now - (self.books.feed_lag or 0.0)

    def scan(self):
        self._load_books()
        self.engine.dirty = set(self.engine.universe)
        asyncio.run(self.engine._allocate())

    def execute(self, q: SharedQuote) -> dict:
        self._load_books()
        return asyncio.run(self.engine.send_basket(Quote.from_basket(q), {}, time.time()))

    def reconcile(self):
        self._load_books()
        return asyncio.run(self.engine.reconcile())

    def resume(self):
        self.engine._resume()

    def exposure(self, event=None):
        return self.engine.exposure(event)


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_incident(case, tmp_path, monkeypatch):
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path))
    monkeypatch.delenv("KALSHI_API_KEY_ID", raising=False)
    monkeypatch.setattr(paper_ws, "Kalshi", lambda **_: SimpleNamespace(key_id="fixture"))

    def make_engine(store, pool, adapter, books, universe, **config):
        return SumCheckTarget(store, pool, adapter, books, universe, **config)

    case.run(Harness(tmp_path, make_engine))


def test_discovery_still_uses_the_event_classifier():
    # The shared basket module has a `classify` too; it must not shadow the event classifier.
    import classifier
    assert paper_ws.classify is classifier.classify
