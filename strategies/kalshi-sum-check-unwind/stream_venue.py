"""Market data for the paper venue, read from the trader's own streamed order books.

The paper venue decides each fill from `client.book(ticker)`, read when the simulated order
arrives. Over REST that is two rate-limited requests per leg, so a 7-leg basket's last leg was
priced about a second late and a 54-leg basket's eight seconds late: the fills measured the
rate limit, not the trader. Here every leg reads its streamed book at its own arrival time.

Market status is not in the book, so one request covers the whole basket (`prefetch`).
If the stream is down, late or missing the market, that leg falls back to the REST book.
Every book kept as evidence says which source it came from.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future
from typing import Any

log = logging.getLogger("stream_venue")
STATUS_SECONDS = 5.0  # a status read this recently still holds, e.g. for the sell-back after a basket
STATUS_BATCH = 100  # tickers per request
CATCH_UP_SECONDS = 0.15  # how long to wait for the stream to reach the order's arrival time


class StreamVenue:
    """The `book`, `market` and `get` calls the paper venue makes."""

    def __init__(self, rest: Any, series: dict[str, Any] | None = None):
        self.rest = rest
        self.series = series or {}  # series ticker -> series, replaced at each discovery
        self.store: Any = None  # the OrderBookStore, once the trader has built it
        self._status: dict[str, tuple[float, Future]] = {}
        self._lock = threading.Lock()
        self.reads = {"stream": 0, "rest": 0}

    # -- books -----------------------------------------------------------------

    def book(self, ticker: str) -> dict[str, Any]:
        raw = self._streamed(ticker, time.time())
        source = "stream" if raw else "rest"
        with self._lock:
            self.reads[source] += 1
        if raw is None:
            raw = self.rest.book(ticker)
        return {**raw, "source": source}

    def _streamed(self, ticker: str, arrival: float) -> dict[str, Any] | None:
        """The book once the stream has applied everything Kalshi stamped before `arrival`."""
        store = self.store
        if store is None or store.stream_since is None:
            return None
        deadline = time.monotonic() + CATCH_UP_SECONDS
        while store.exchange_ts < arrival:
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.001)
        book = store.books.get(ticker)
        if book is None or not store._live(book):
            return None
        # Copied whole: the feed thread keeps changing these dicts. Formatted as REST sends them,
        # because the venue's record of taken depth is keyed by the price's text.
        sides = {"yes_dollars": list(book.yes.items()), "no_dollars": list(book.no.items())}
        return {"orderbook_fp": {name: [[f"{p:.4f}", f"{q:.2f}"] for p, q in sorted(rows)] for name, rows in sides.items()},
                "exchange_ts": store.exchange_ts}

    # -- market status ---------------------------------------------------------

    def prefetch(self, tickers: list[str]) -> None:
        """Read these markets' status together. Legs asking meanwhile wait for this answer."""
        for i in range(0, len(tickers), STATUS_BATCH):
            chunk = tickers[i:i + STATUS_BATCH]
            answers: dict[str, Future] = {t: Future() for t in chunk}
            with self._lock:
                self._status = {t: s for t, s in self._status.items() if time.monotonic() - s[0] < STATUS_SECONDS}
                self._status.update({t: (time.monotonic(), f) for t, f in answers.items()})
            found: dict[str, Any] = {}
            try:
                found = {m["ticker"]: m for m in self.rest.get(
                    "/markets", params={"tickers": ",".join(chunk), "limit": len(chunk)}).get("markets") or []}
            except Exception as exc:  # each leg then asks for itself
                log.warning("market status read failed: %s", exc, exc_info=True)
            finally:
                for t, f in answers.items():
                    f.set_result(found.get(t))

    def market(self, ticker: str) -> dict[str, Any]:
        with self._lock:
            at, answer = self._status.get(ticker, (0.0, None))
        if answer is not None and time.monotonic() - at < STATUS_SECONDS:
            market = answer.result(timeout=60)
            if market is not None:
                return market
        return self.rest.market(ticker)

    # -- fees ------------------------------------------------------------------

    def get(self, path: str, params: Any = None) -> dict[str, Any]:
        """The venue looks up a market's series for its fees; discovery already has them all."""
        if path.startswith("/series/"):
            series = self.series.get(path.removeprefix("/series/"))
            if series is not None:
                return {"series": series}
        return self.rest.get(path, params=params)
