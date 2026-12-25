"""One event's public Kalshi REST observations, read live or from monitor captures."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Iterator
from copy import deepcopy
from itertools import batched
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

from .basket import Book
from .kalshi import Kalshi

Poll = dict[str, Any]


def _poll(api: Kalshi, ticker: str) -> Poll:
    event = api.get(f"/events/{quote(ticker, safe='')}", {"with_nested_markets": "true"})["event"]
    if event["event_ticker"] != ticker:
        raise ValueError("Kalshi returned a different event")
    series = api.get(f"/series/{quote(event['series_ticker'], safe='')}")["series"]
    members = event.pop("markets")
    markets = {m["ticker"]: {"market": m} for m in members}
    if not markets or len(markets) != len(members):
        raise ValueError("empty or duplicate event membership")
    for group in batched(sorted(markets), 100):
        books = api.get("/markets/orderbooks", {"tickers": list(group)})["orderbooks"]
        received = time.time()
        if sorted(b["ticker"] for b in books) != list(group):
            raise ValueError("incomplete Kalshi order books")
        for book in books:
            markets[book["ticker"]].update(book=book, received=received)
    at = max(item["received"] for item in markets.values())
    return {"v": 1, "at": at, "event": event, "series": series, "markets": markets}


def _read(path: Path) -> Iterator[Poll]:
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            yield json.loads(line)


class KalshiMarket:
    """A complete, point-in-time observation. Call advance before reading the first poll."""

    def __init__(self, *, ticker: str = "", api: Kalshi | None = None, polls: Iterator[Poll] | None = None):
        self._ticker = ticker
        self._api = api
        self._polls = polls
        self._next: Poll | None = None
        self._poll: Poll = {}
        self._now = 0.0

    @classmethod
    def current(cls, event_ticker: str, *, api: Kalshi | None = None) -> KalshiMarket:
        """Poll the public event, fee schedule and full books on each advance."""
        return cls(ticker=event_ticker, api=api or Kalshi(authenticated=False))

    @classmethod
    def replay(cls, path: str | Path) -> KalshiMarket:
        """Read successive captured polls offline, rejecting gaps or changes of event."""
        return cls(polls=_read(Path(path)))

    def advance(self) -> bool:
        """Load the next complete observation. Return False at end of capture."""
        if self._polls is not None:
            row = self._next or next(self._polls, None)
            self._next = None
            if row is None:
                return False
        elif self._api is not None:
            row = _poll(self._api, self._ticker)
        else:
            raise ValueError("use KalshiMarket.current or KalshiMarket.replay")
        if row.get("v") != 1 or "error" in row:
            raise ValueError("unsupported or interrupted Kalshi recording")
        at = row["at"]
        event = row["event"]
        if not math.isfinite(at) or at <= self._now or not row["markets"]:
            raise ValueError("invalid Kalshi observation time or empty poll")
        if (self._ticker and self._ticker != event["event_ticker"]) or event["series_ticker"] != row["series"]["ticker"]:
            raise ValueError("inconsistent Kalshi event or series")
        for ticker, item in row["markets"].items():
            market = item["market"]
            if market["ticker"] != ticker or market["event_ticker"] != event["event_ticker"]:
                raise ValueError("inconsistent Kalshi event member")
            if item["book"].get("ticker", ticker) != ticker or not 0 < item["received"] <= at:
                raise ValueError("inconsistent Kalshi depth observation")
        self._ticker = event["event_ticker"]
        self._poll, self._now = row, at
        return True

    def next_at(self) -> float | None:
        """Return the next recorded receipt time for scheduling without changing the observation."""
        if self._next is None and self._polls is not None:
            self._next = next(self._polls, None)
        return self._next["at"] if self._next is not None else None

    def advance_to(self, at: float) -> None:
        """Wait to a UTC deadline. Include polls through that instant and refuse extrapolation beyond the capture."""
        if not math.isfinite(at) or at < self.now():
            raise ValueError("invalid or backwards deadline")
        if self._polls is None:
            time.sleep(max(0, at - time.time()))
            self._now = time.time()
            return
        while self._now < at:
            upcoming = self.next_at()
            if upcoming is None:
                raise EOFError("deadline beyond last Kalshi observation")
            if upcoming > at:
                self._now = at
                return
            self.advance()

    def write(self, stream: TextIO) -> None:
        """Append the original poll and receipt times to a JSONL stream."""
        if not self._poll:
            raise ValueError("no poll to record")
        print(json.dumps(self._poll, allow_nan=False, separators=(",", ":")), file=stream, flush=True)

    def now(self) -> float:
        """Return UTC epoch seconds at the current observation or deadline."""
        if not self._poll:
            raise ValueError("advance to the first observation before reading")
        return self._now

    @property
    def event(self) -> dict[str, Any]:
        return deepcopy(self._poll["event"])

    @property
    def series(self) -> dict[str, Any]:
        return deepcopy(self._poll["series"])

    @property
    def tickers(self) -> tuple[str, ...]:
        return tuple(self._poll["markets"])

    def market(self, ticker: str) -> dict[str, Any]:
        return deepcopy(self._poll["markets"][ticker]["market"])

    def book(self, ticker: str) -> dict[str, Any]:
        return deepcopy(self._poll["markets"][ticker]["book"])

    def received(self, ticker: str) -> float:
        return self._poll["markets"][ticker]["received"]

    def snapshot(self, tickers: list[str]) -> dict[str, Book]:
        return {t: Book.from_kalshi(self.book(t), self.received(t)) for t in tickers}

    def lag(self) -> None:
        """The REST snapshots carry local receipt times only."""
