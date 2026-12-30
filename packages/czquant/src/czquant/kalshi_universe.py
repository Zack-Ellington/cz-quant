"""A receipt-ordered view of the Kalshi catalog, books and outcomes for one shared allocation."""

from __future__ import annotations

import os
from collections.abc import Iterator
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

from .basket import Book
from .kalshi_archive import archive_info, rows
from .kalshi_catalog import Row, active_tickers
from .kalshi_history import history
from .kalshi_market import Boundary, KalshiDepth, window


def history_root(saved: str | None = None) -> Path:
    """Locate the local Kalshi recordings, allowing a moved archive to override a saved path."""
    root = os.environ.get("KALSHI_HISTORY_DIR", saved)
    if not root or not root.strip():
        raise ValueError("set KALSHI_HISTORY_DIR to the local Kalshi recording directory")
    return Path(root).expanduser().resolve()


class KalshiUniverse:
    """A market view that applies only observations received through the current deadline."""

    def __init__(self, observations: Iterator[Row], info: Row, start: Boundary = None, stop: Boundary = None):
        self.info = info
        self.start, self.stop = window(start, stop)
        self._first = self.start if self.start is not None else info["start"]
        if not info["start"] <= self._first <= info["end"]:
            raise ValueError("start outside universe coverage")
        if self.stop is not None and not self._first < self.stop <= info["end"]:
            raise ValueError("stop outside universe coverage")
        self._rows = observations
        self._next = next(self._rows, None)
        self._now: float | None = None
        self._depth: KalshiDepth | None = None
        self._markets: dict[str, Row] = {}
        self._events: dict[str, Row] = {}
        self.refresh: dict[str, Row] | None = None
        self._received: dict[str, float] = {}
        self._unseen: set[str] = set()
        self._ready = False
        self.series: dict[str, Row] = {}
        self.changed: set[str] = set()
        self.discovery = False

    @classmethod
    def replay(cls, path: str | Path, *, start: Boundary = None, stop: Boundary = None) -> KalshiUniverse:
        """Freeze the current verified archive prefix and select a half-open window within its coverage."""
        info = archive_info(Path(path))
        return cls(rows(Path(path), manifest=info), info, start, stop)

    @classmethod
    def replay_range(cls, root: str | Path, *, start: Boundary, stop: Boundary,
                     session: str | None = None) -> KalshiUniverse:
        """Replay one verified session over [start, stop), including prior evidence for opening state."""
        first, last = window(start, stop)
        if first is None or last is None:
            raise ValueError("Kalshi replay requires market.start and market.stop")
        observations, info = history(Path(root), datetime.fromtimestamp(first, UTC), datetime.fromtimestamp(last, UTC),
                                     session=session)
        return cls(observations, info, start, stop)

    def now(self) -> float:
        if self._now is None:
            raise ValueError("advance to the first universe observation before reading")
        return self._now

    def stopped(self, at: float | None = None) -> bool:
        return self.stop is not None and (self.now() if at is None else at) >= self.stop

    def _catalog(self, row: Row) -> None:
        self.refresh = None
        self._events = {e["event_ticker"]: e for e in row["events"]}
        self.series = row["series"]
        wanted = active_tickers(row["events"])
        members = {}
        for event in self._events.values():
            for market in event["markets"]:
                ticker = market["ticker"]
                if ticker in members or market["event_ticker"] != event["event_ticker"]:
                    raise ValueError("inconsistent universe membership")
                market["series_ticker"] = event["series_ticker"]
                members[ticker] = market
        if self._markets.keys() - members.keys():
            raise ValueError("unresolved market missing from refresh")
        self._markets = members
        if self._depth is None and wanted:
            self._depth = KalshiDepth(list(wanted))
        elif self._depth is not None:
            self._depth.wanted.update(wanted)
        self._unseen = wanted - self._depth.books.keys() if self._depth is not None else wanted
        self.discovery = True
        self.changed.update(members)

    def _apply(self, row: Row) -> None:
        kind, at = row["kind"], row["at"]
        if kind == "catalog":
            self._catalog(row)
        elif kind == "frame":
            if self._depth is None:
                raise ValueError("missing catalog")
            frame = row["frame"]
            if self._depth.apply(frame):
                key = frame["msg"]["market_ticker"]
                self._received[key] = at
                self.changed.add(key)
                if key in self._unseen:
                    self._unseen.remove(key)
                    if not self._unseen:
                        self.discovery = True
                        self.refresh = None
        elif kind == "ready":
            if self._unseen:
                raise ValueError("missing opening depth")
            self._ready = True
        elif kind == "lifecycle":
            msg = row["msg"]
            ticker = msg["market_ticker"]
            market = self._markets[ticker]
            event = self._events[market["event_ticker"]]
            if self.refresh is not None and self._admitted(event):
                self.refresh[event["event_ticker"]] = event
            if "close_ts" in msg and msg["close_ts"] is not None:
                market["close_time"] = datetime.fromtimestamp(msg["close_ts"], UTC).isoformat()
                self.discovery = True
                self.changed.add(ticker)
            status = {"activated": "active", "deactivated": "inactive", "determined": "determined",
                      "settled": "settled", "finalized": "finalized"}.get(msg["event_type"])
            if status is not None:
                if status in {"settled", "finalized"} and msg.get("settlement_value_dollars") is None:
                    status = "determined"
                market["status"] = status
                for key in ("settlement_value_dollars", "result"):
                    if key in msg:
                        market[key] = msg[key]
                self.changed.add(ticker)
                self.discovery = True

    def next_at(self) -> float | None:
        if self._next is None:
            return None
        at = max(self._first, self._next["at"])
        return None if self.stopped(at) else at

    def advance(self) -> bool:
        """Expose the opening state or next timestamp, batching all messages with equal receipt time."""
        at = self.next_at()
        self.changed = set()
        self.refresh = None if self._now is None else {}
        self.discovery = False
        if at is None:
            if self.stop is not None:
                self._now = self.stop
            return False
        while self._next is not None and self._next["at"] <= at:
            self._apply(self._next)
            self._next = next(self._rows, None)
        if not self._ready:
            raise ValueError("recording has no complete universe")
        self._now = at
        return True

    def advance_to(self, at: float) -> None:
        """Advance through a decision or arrival deadline, retaining the original receipt times."""
        if not self.now() <= at:
            raise ValueError("invalid or backwards deadline")
        if at > (self.stop if self.stop is not None else self.info["end"]):
            raise EOFError("deadline beyond universe coverage")
        while (upcoming := self.next_at()) is not None and upcoming <= at:
            self.advance()
        self._now = at

    def _admitted(self, event: Row) -> bool:
        return all(m["status"] != "active" or m["ticker"] in self._received for m in event["markets"])

    @property
    def events(self) -> list[Row]:
        """Return events with complete active books, including previously admitted closed events."""
        return [e for e in self._events.values() if self._admitted(e)]

    def market(self, ticker: str) -> Row:
        return deepcopy(self._markets[ticker])

    def book(self, ticker: str) -> Row:
        if self._depth is None or self._markets[ticker]["status"] != "active" or ticker not in self._received:
            return {}
        depth = self._depth.books[ticker]
        return {"ticker": ticker, "orderbook_fp": {
            f"{side}_dollars": [[str(price), str(size)] for price, size in values.items()]
            for side, values in depth.items()}}

    def received(self, ticker: str) -> float:
        return self._received[ticker]

    def snapshot(self, tickers: list[str]) -> dict[str, Book]:
        return {t: Book.from_kalshi(self.book(t), self.received(t)) for t in tickers
                if t in self._received and self._markets[t]["status"] == "active"}

    def lag(self) -> float | None:
        stamp = self._depth.sent_ms if self._depth is not None else None
        clock = self.info["clock"]
        if stamp is None or not clock:
            return None
        return self.now() - (stamp + clock["offset_ms"] - clock["uncertainty_ms"]) / 1000
