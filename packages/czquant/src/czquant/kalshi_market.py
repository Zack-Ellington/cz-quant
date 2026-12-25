"""One event's public Kalshi observations, read live or from monitor captures."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Iterator
from copy import deepcopy
from decimal import Decimal
from itertools import batched
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

from .basket import Book
from .book import levels
from .kalshi import Kalshi
from .store import decimal

Poll = dict[str, Any]


def event_details(api: Kalshi, ticker: str) -> tuple[dict[str, Any], dict[str, Any]]:
    event = api.get(f"/events/{quote(ticker, safe='')}", {"with_nested_markets": "true"})["event"]
    if event["event_ticker"] != ticker:
        raise ValueError("Kalshi returned a different event")
    series = api.get(f"/series/{quote(event['series_ticker'], safe='')}")["series"]
    return event, series


def _poll(api: Kalshi, ticker: str) -> Poll:
    event, series = event_details(api, ticker)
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


class KalshiDepth:
    """One fixed event subscription. Discard it on a sequence gap or disconnect."""

    def __init__(self, tickers: list[str]):
        self.wanted = set(tickers)
        if not self.wanted or len(tickers) != len(self.wanted):
            raise ValueError("expected distinct market tickers")
        self.books: dict[str, dict[str, dict[Decimal, Decimal]]] = {}
        self.sid: int | None = None
        self.seq: int | None = None
        self.sent_ms: int | None = None

    @property
    def ready(self) -> bool:
        return self.wanted == self.books.keys()

    def apply(self, frame: dict) -> bool:
        """Apply one ordered frame and return whether it carried a book update."""
        kind, msg = frame["type"], frame.get("msg", {})
        if kind not in ("subscribed", "ok", "orderbook_snapshot", "orderbook_delta"):
            raise ValueError("unexpected order book channel message")
        sid = frame.get("sid", msg.get("sid"))
        if type(sid) is not int or self.sid not in (None, sid):
            raise ValueError("unexpected subscription ID")
        self.sid = sid
        seq = frame.get("seq")
        if seq is not None:
            if type(seq) is not int or (self.seq is not None and seq != self.seq + 1):
                raise ValueError("order book sequence gap")
            self.seq = seq
        if kind in ("subscribed", "ok"):
            return False
        ticker = msg["market_ticker"]
        if ticker not in self.wanted or seq is None:
            raise ValueError("unexpected or unsequenced order book")
        self.sent_ms = frame.get("sending_ts_ms") or msg.get("ts_ms")
        if kind == "orderbook_snapshot":
            self.books[ticker] = {side: dict(rows) for side, rows in levels(msg).items()}
        else:
            if ticker not in self.books or msg.get("side") not in ("yes", "no"):
                raise ValueError("delta without snapshot or side")
            side = self.books[ticker][msg["side"]]
            price = decimal(msg["price_dollars"]) if "price_dollars" in msg else decimal(msg["price"]) / 100
            qty = side.get(price, Decimal(0)) + decimal(msg.get("delta_fp", msg.get("delta")))
            if not 0 <= price <= 1 or qty < 0:
                raise ValueError("invalid price or negative depth")
            if qty:
                side[price] = qty
            else:
                side.pop(price, None)
        return True

    def poll(self, event: dict, series: dict, at: float) -> Poll:
        """Freeze a complete cross-section with the latest observed metadata."""
        members = {m["ticker"]: m for m in event["markets"]}
        if not self.ready or members.keys() != self.wanted or len(members) != len(event["markets"]):
            raise ValueError("incomplete or changed event membership")
        markets = {}
        for ticker, member in members.items():
            book = self.books[ticker]
            raw = {f"{side}_dollars": [[f"{p:.4f}", str(q)] for p, q in sorted(rows.items())]
                   for side, rows in book.items()}
            market = {**member, "yes_bid_dollars": str(max(book["yes"], default=Decimal(0))),
                      "yes_ask_dollars": str(1 - max(book["no"], default=Decimal(0)))}
            markets[ticker] = {"market": market, "received": at,
                               "book": {"ticker": ticker, "orderbook_fp": raw}}
        return {"v": 1, "at": at, "event": {k: v for k, v in event.items() if k != "markets"},
                "series": series, "markets": markets,
                "stream": {"sid": self.sid, "seq": self.seq, "sent_ms": self.sent_ms}}

    @classmethod
    def restore(cls, poll: Poll) -> KalshiDepth:
        """Restore the last applied sequence and book state from a checkpoint."""
        depth = cls(list(poll["markets"]))
        header = poll["stream"]
        depth.sid, depth.seq, depth.sent_ms = header["sid"], header["seq"], header["sent_ms"]
        if type(depth.sid) is not int or type(depth.seq) is not int:
            raise ValueError("checkpoint needs subscription and sequence")
        for ticker, item in poll["markets"].items():
            depth.books[ticker] = {side: dict(rows) for side, rows in levels(item["book"]).items()}
        return depth


def _read(path: Path) -> Iterator[Poll]:
    depth = None
    event, series = {}, {}
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            if row.get("v") != 1 or "error" in row:
                raise ValueError("unsupported or interrupted Kalshi recording")
            if "frame" in row:
                if depth is None:
                    raise ValueError("frame before checkpoint")
                depth.apply(row["frame"])
                row = depth.poll(event, series, row["at"])
            elif "stream" in row:
                checkpoint = KalshiDepth.restore(row)
                if depth and (checkpoint.books, checkpoint.sid, checkpoint.seq) != (depth.books, depth.sid, depth.seq):
                    raise ValueError("checkpoint differs from received depth")
                depth = checkpoint
                event = {**row["event"], "markets": [item["market"] for item in row["markets"].values()]}
                series = row["series"]
            elif depth:
                raise ValueError("mixed streamed and polled books")
            yield row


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
    def from_poll(cls, row: Poll) -> KalshiMarket:
        """Open a single complete observation for immediate reading."""
        market = cls(polls=iter([row]))
        market.advance()
        return market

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

    def lag(self) -> float | None:
        """Age of the latest exchange message in seconds, unavailable for REST polls."""
        sent = self._poll.get("stream", {}).get("sent_ms")
        return max(0.0, self.now() - sent / 1000) if sent else None
