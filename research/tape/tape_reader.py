"""Read and replay the Kalshi order-book tape. This is what backtests import.

    from tape_reader import replay
    for ts_us, ticker, book, rec in replay("~/tape", start, end, {"KXFOO-25-A"}):
        print(ts_us, ticker, book.top_yes, book.top_no)

Books are the sum-check trader's own `feeds.LocalBook`, rebuilt with the same parsing
(`feeds._levels`, `feeds._price`), so a replayed book matches what the live store held.
Each hour file opens with a checkpoint of every book, so replay of a range reads only
from the top of the hour containing `start` (silently) and yields from `start` on.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path

import _strategy_path  # noqa: F401  (before feeds)
from feeds import LocalBook, _levels, _price
import json

from tape_format import files, iter_raw_lines


def to_us(t) -> int:
    """Microseconds from a datetime, an ISO string or epoch seconds."""
    if isinstance(t, str):
        t = datetime.fromisoformat(t)
    if isinstance(t, datetime):
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return int(t.timestamp() * 1e6)
    return int(float(t) * 1e6)


def records(root: str | Path, start, end, tickers: Iterable[str] | None = None) -> Iterator[dict]:
    """Records with start <= ts_local <= end, in arrival order. Connection-wide events
    (ticker null) always pass the ticker filter."""
    s, e = to_us(start), to_us(end)
    want = set(tickers) if tickers is not None else None
    # Byte prefilter so a one-market replay does not parse every market's lines.
    keys = None if want is None else [b'"ticker":null'] + [b'"ticker":' + json.dumps(t).encode() for t in want]
    for f in files(Path(root).expanduser(), s, e):
        for line in iter_raw_lines(f):
            if keys is not None and not any(k in line[:200] for k in keys):
                continue
            r = json.loads(line)
            if r["ts_local"] > e:
                break
            if r["ts_local"] < s:
                continue
            if want is not None and r["ticker"] is not None and r["ticker"] not in want:
                continue
            yield r


class Replayer:
    """Applies records to books, the way KalshiWSFeed applies messages to its store."""

    def __init__(self):
        self.books: dict[str, LocalBook] = {}

    def apply(self, r: dict) -> str | None:
        """Apply one record; returns the ticker whose book changed, if any."""
        typ, ticker, p = r["type"], r["ticker"], r["payload"]
        if typ in ("snapshot", "delta"):
            p = p["msg"]  # the websocket frame; book fields are in its msg
        if typ == "snapshot":
            self.books.setdefault(ticker, LocalBook()).snapshot(_levels(p, "yes"), _levels(p, "no"))
            return ticker
        if typ == "checkpoint":
            self.books.setdefault(ticker, LocalBook()).snapshot(
                [tuple(x) for x in p["yes"]], [tuple(x) for x in p["no"]])
            return ticker
        if typ == "delta":
            b = self.books.get(ticker)
            if b is None:  # the live feed ignores a change to a book it holds no snapshot of
                return None
            dollars = "price_dollars" in p
            price = _price(p["price_dollars"] if dollars else p["price"], dollars)
            b.apply_delta(p["side"], price, float(p["delta_fp"] if "delta_fp" in p else p["delta"]))
            return ticker
        if typ == "gap":  # the feed dropped this book; it is unknown until the next snapshot
            self.books.pop(ticker, None)
        elif typ == "disconnect":  # every book is stale until resubscribed
            self.books.clear()
        return None


def replay(root: str | Path, start, end, tickers: Iterable[str] | None = None) -> Iterator[tuple[int, str, LocalBook, dict]]:
    """Yields (ts_local_us, ticker, book, record) after every book change in [start, end].

    `book` is live (it keeps changing); copy what you need. A gap or disconnect removes
    a book, and nothing is yielded for it until its next snapshot.
    """
    s = to_us(start)
    hour_start = s - s % 3_600_000_000
    rp = Replayer()
    for r in records(root, hour_start / 1e6, end, tickers):
        changed = rp.apply(r)
        if changed is not None and r["ts_local"] >= s and r["type"] != "checkpoint":
            yield r["ts_local"], changed, rp.books[changed], r


def best(book: LocalBook) -> tuple[float | None, float | None]:
    """(best YES bid, best YES ask) in dollars; a YES ask is 1 - the best NO bid."""
    bid = book.top_yes or None
    ask = round(1 - book.top_no, 6) if book.top_no else None
    return bid, ask
