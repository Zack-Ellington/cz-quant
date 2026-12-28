"""Download six months of Kalshi's public one-minute quotes for events that could have had a gap.

    python -m param_grid history_fetch --db history.sqlite3 [--since 2026-07-01] [--until 2026-12-27T17:55]

Three stages, each resumable: `events` (what existed), `hours` (hourly candles of every market in
scope), `minutes` (minute candles, only for hours whose best quotes could have made a gap). An hour is
kept when its lowest asks sum to under $1 or its highest bids to over $1: every gap inside passes.

Requests are unsigned, one at a time and paced: the live trader shares this machine's address.
Markets settled before Kalshi's cutoff sit in an archive that serves one market per request.

Out of scope: events that lived under 6 hours, and sports events that are wholly in the archive.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
import time
import zlib
from array import array
from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from paper_ws import EXCLUDE_SERIES

from param_grid import catalog
from param_grid.priority import lower

BASE = "https://external-api-read.kalshi.com/trade-api/v2"
MIN_LIFE = 6 * 3600.0
LOOKBACK = 400 * 86400.0       # archived markets are listed newest first: stop this far before the start
ARCHIVE_PERIODS = 4990         # per archive request (the limit is 5,000)
BATCH_PERIODS, BATCH_MARKETS = 9900, 100  # per live request (10,000 periods, 100 markets)
CHUNK = 6 * 3600               # live minute candles are requested by this stretch of the clock
Row = dict[str, Any]
Candle = tuple[int, float, float, float, float, float]  # end, bid high, bid close, ask low, ask close, volume


def say(text: str) -> None:
    print(f"{datetime.now(UTC):%m-%d %H:%M:%S} {text}", flush=True)


class Api:
    def __init__(self, per_second: float = 2.0, transport: httpx.BaseTransport | None = None):
        self.http = httpx.Client(base_url=BASE, timeout=90, transport=transport)
        self.gap, self.next = 1 / per_second, 0.0
        self.requests = self.refused = 0

    def get(self, path: str, **params: Any) -> Row | None:
        """The answer, or None if Kalshi says the request can't be served (400 or 404)."""
        for attempt in range(12):
            time.sleep(max(0.0, self.next - time.monotonic()))
            self.next = time.monotonic() + self.gap
            self.requests += 1
            try:
                r = self.http.get(path, params=params)
            except httpx.TransportError:
                time.sleep(min(60.0, 2.0 ** attempt))
                continue
            if r.status_code == 200:
                return r.json()
            if r.status_code in (400, 404):
                say(f"skipped {path}: {r.status_code} {r.text[:160]}")
                return None
            if r.status_code not in (429, 500, 502, 503, 504):
                r.raise_for_status()
            self.refused += 1
            time.sleep(max(float(r.headers.get("retry-after") or 0), min(60.0, 2.0 ** attempt)))
        raise RuntimeError(f"Kalshi kept refusing {path}")


def candle(c: Row) -> Candle:
    """The archive writes `close`, the live API `close_dollars`. No bid is 0 and no ask is 1."""
    def value(side: str, key: str, missing: float) -> float:
        q = c.get(side) or {}
        v = q.get(f"{key}_dollars", q.get(key))
        return missing if v in (None, "") else float(v)
    return (int(c["end_period_ts"]), value("yes_bid", "high", 0.0), value("yes_bid", "close", 0.0),
            value("yes_ask", "low", 1.0), value("yes_ask", "close", 1.0), float(c.get("volume_fp") or c.get("volume") or 0))


def pack(rows: Iterable[Candle]) -> bytes:
    return zlib.compress(array("d", [x for row in rows for x in row]).tobytes())


def unpack(blob: bytes) -> list[Candle]:
    a = array("d", zlib.decompress(blob))
    return [(int(a[i]), a[i + 1], a[i + 2], a[i + 3], a[i + 4], a[i + 5]) for i in range(0, len(a), 6)]


class Db:
    def __init__(self, path: Path):
        self.sql = sqlite3.connect(path)
        self.sql.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS facts(name TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS events(ticker TEXT PRIMARY KEY, series TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS hours(market TEXT PRIMARY KEY, candles BLOB);
            CREATE TABLE IF NOT EXISTS minutes(market TEXT, start INTEGER, stop INTEGER, candles BLOB, PRIMARY KEY(market, start));
        """)

    def fact(self, name: str) -> Any:
        row = self.sql.execute("SELECT value FROM facts WHERE name=?", (name,)).fetchone()
        return json.loads(row[0]) if row else None

    def note(self, name: str, value: Any) -> None:
        self.sql.execute("INSERT OR REPLACE INTO facts VALUES(?,?)", (name, json.dumps(value)))

    def event(self, ticker: str) -> Row | None:
        row = self.sql.execute("SELECT data FROM events WHERE ticker=?", (ticker,)).fetchone()
        return json.loads(row[0]) if row else None

    def events(self) -> Iterator[Row]:
        for name, in self.sql.execute("SELECT ticker FROM events ORDER BY ticker").fetchall():
            e = self.event(name)
            if e is not None:
                yield e

    def save(self, e: Row) -> None:
        self.sql.execute("INSERT OR REPLACE INTO events VALUES(?,?,?)", (e["event_ticker"], e["series_ticker"], json.dumps(e)))

    def hourly(self, market: str) -> list[Candle]:
        row = self.sql.execute("SELECT candles FROM hours WHERE market=?", (market,)).fetchone()
        return unpack(row[0]) if row else []

    def minutely(self, market: str) -> list[Candle]:
        rows = self.sql.execute("SELECT candles FROM minutes WHERE market=? ORDER BY start", (market,)).fetchall()
        return [c for blob, in rows for c in unpack(blob)]


def span(e: Row) -> tuple[float, float]:
    opens = [t for m in e["markets"] if (t := catalog.epoch(m.get("open_time")))]
    closes = [t for m in e["markets"] if (t := catalog.epoch(m.get("close_time")))]
    return (min(opens), max(closes)) if opens and closes else (0.0, 0.0)


def in_scope(e: Row, since: float) -> bool:
    if e.get("skip") or not e["markets"]:
        return False
    first, last = span(e)
    return last - first >= MIN_LIFE and last > since and catalog.tradable(e)


# ------------------------------------------------------------------ stage 1: what existed

def list_events(api: Api, db: Db, since: float) -> None:
    for status in ("settled", "closed", "open"):
        while not db.fact(f"listed {status}"):
            cursor = db.fact(f"cursor {status}")
            extra: Row = {"cursor": cursor} if cursor else {}
            if status != "open":
                extra["min_close_ts"] = int(since)
            page = api.get("/events", status=status, with_nested_markets="true", limit=200, **extra)
            if page is None:
                raise RuntimeError(f"could not list {status} events")
            for e in page["events"]:
                if not e.get("mutually_exclusive") or re.search(EXCLUDE_SERIES, e.get("series_ticker") or ""):
                    continue
                e["markets"] = e.get("markets") or []
                first, last = span(e)
                if e["markets"] and last - first < MIN_LIFE:
                    continue
                db.save(catalog.slim(e))
            db.note(f"cursor {status}", page.get("cursor"))
            if not page.get("cursor"):
                db.note(f"listed {status}", True)
            db.sql.commit()
        kept = db.sql.execute("SELECT count(*) FROM events").fetchone()[0]
        say(f"listed {status} events: {kept} kept so far")


def wanted_series(api: Api, db: Db, cutoff: float) -> list[str]:
    """Series whose archive is needed: whole events, or the settled legs of events still listed."""
    if (known := db.fact("archive series")) is not None:
        return known
    whole: dict[str, list[str]] = defaultdict(list)
    partly: set[str] = set()
    for e in db.events():
        if e["markets"]:
            if span(e)[0] < cutoff:
                partly.add(e["series_ticker"])
        elif e.get("category") != "Sports":
            whole[e["series_ticker"]].append(e["event_ticker"])
    out = set(partly)
    for series, names in whole.items():
        if series in partly:
            continue
        for name in {names[0], names[len(names) // 2]}:  # do this series' events live long enough?
            page = api.get("/historical/markets", event_ticker=name, limit=1000)
            first, last = span({"markets": page["markets"]}) if page and page["markets"] else (0.0, 0.0)
            if last - first >= MIN_LIFE:
                out.add(series)
                break
    db.note("archive series", sorted(out))
    db.sql.commit()
    return sorted(out)


def list_archive(api: Api, db: Db, since: float, cutoff: float) -> None:
    todo = wanted_series(api, db, cutoff)
    for i, series in enumerate(todo):
        if db.fact(f"archived {series}"):
            continue
        found: dict[str, list[Row]] = defaultdict(list)
        cursor = None
        while True:
            page = api.get("/historical/markets", series_ticker=series, limit=1000, **({"cursor": cursor} if cursor else {}))
            if page is None:
                break
            for m in page["markets"]:
                found[m["event_ticker"]].append(m)
            cursor = page.get("cursor")
            oldest = min((catalog.epoch(m.get("created_time")) or since for m in page["markets"]), default=0.0)
            if not cursor or oldest < since - LOOKBACK:
                break
        for name, markets in found.items():
            e = db.event(name)
            if e is None or (e.get("category") == "Sports" and not e["markets"]):
                continue
            have = {m["ticker"] for m in e["markets"]}
            e["markets"] += [m for m in markets if m["ticker"] not in have]
            db.save(catalog.slim(e))
        db.note(f"archived {series}", True)
        db.sql.commit()
        if i % 50 == 0:
            say(f"archive listing: {i + 1} of {len(todo)} series, {api.requests} requests, {api.refused} refused")
    say(f"archive listing: {len(todo)} series done")


# ------------------------------------------------------------------ stage 2: hourly candles

def archived(m: Row, cutoff: float) -> bool:
    settled = catalog.epoch(m.get("settlement_ts"))
    return settled is not None and settled < cutoff


def window(m: Row, since: float, until: float) -> tuple[int, int]:
    """Whole hours covering the market's life inside the study."""
    a = max(since, catalog.epoch(m.get("open_time")) or since)
    b = min(until, catalog.epoch(m.get("close_time")) or until)
    return math.floor(a / 3600) * 3600, math.ceil(b / 3600) * 3600


def batches(jobs: list[tuple[int, int, str]], period: int) -> Iterator[tuple[int, int, list[str]]]:
    """Markets with similar spans together, within the live API's limits."""
    group: list[tuple[int, int, str]] = []
    lo = hi = 0
    for a, b, t in sorted(jobs):
        x, y = (min(lo, a), max(hi, b)) if group else (a, b)
        if group and (len(group) == BATCH_MARKETS or (len(group) + 1) * ((y - x) // period + 1) > BATCH_PERIODS):
            yield lo, hi, [g[2] for g in group]
            group, x, y = [], a, b
        group.append((a, b, t))
        lo, hi = x, y
    if group:
        yield lo, hi, [g[2] for g in group]


def archive_candles(api: Api, ticker: str, a: int, b: int, minutes: int) -> list[Candle]:
    out: list[Candle] = []
    step = ARCHIVE_PERIODS * minutes * 60
    for x in range(a, b, step):
        page = api.get(f"/historical/markets/{ticker}/candlesticks", start_ts=x + 1, end_ts=min(b, x + step), period_interval=minutes)
        out += [candle(c) for c in (page or {}).get("candlesticks") or []]
    return out


def live_candles(api: Api, tickers: list[str], a: int, b: int, minutes: int) -> dict[str, list[Candle]]:
    page = api.get("/markets/candlesticks", market_tickers=",".join(tickers), start_ts=a + 1, end_ts=b, period_interval=minutes) or {}
    out = {m["market_ticker"]: [candle(c) for c in m.get("candlesticks") or []] for m in page.get("markets") or []}
    for t in tickers:
        if t not in out:  # archived since the cutoff was read
            out[t] = archive_candles(api, t, a, b, minutes)
    return out


class Progress:
    def __init__(self, api: Api, name: str, total: int):
        self.api, self.name, self.total, self.began, self.done, self.told = api, name, total, time.monotonic(), 0, 0.0

    def step(self, n: int = 1) -> None:
        self.done += n
        now = time.monotonic()
        if now - self.told >= 300 or self.done == self.total:
            left = (now - self.began) / self.done * (self.total - self.done) / 3600
            say(f"{self.name}: {self.done} of {self.total}, {left:.1f} h left, {self.api.requests} requests, {self.api.refused} refused")
            self.told = now


def fetch_hours(api: Api, db: Db, since: float, until: float, cutoff: float) -> None:
    have = {t for t, in db.sql.execute("SELECT market FROM hours")}
    old, new = [], []
    for e in db.events():
        if not in_scope(e, since):
            continue
        for m in e["markets"]:
            a, b = window(m, since, until)
            if b > a and m["ticker"] not in have:
                (old if archived(m, cutoff) else new).append((a, b, m["ticker"]))
    work = list(batches(new, 3600))
    say(f"hourly candles: {len(new)} markets in {len(work)} batches, then {len(old)} archived markets")
    progress = Progress(api, "hourly", len(work) + len(old))
    for a, b, tickers in work:
        for t, rows in live_candles(api, tickers, a, b, 60).items():
            db.sql.execute("INSERT OR REPLACE INTO hours VALUES(?,?)", (t, pack(rows)))
        db.sql.commit()
        progress.step()
    for a, b, t in sorted(old, reverse=True):  # newest first, so a partial download is the recent months
        db.sql.execute("INSERT OR REPLACE INTO hours VALUES(?,?)", (t, pack(archive_candles(api, t, a, b, 60))))
        db.sql.commit()
        progress.step()


# ------------------------------------------------------------------ stage 3: minute candles where a gap was possible

def possible_hours(e: Row, hours: dict[str, list[Candle]], since: float, until: float) -> list[int]:
    """Ends of the hours in which the best quotes, taken at their best separate moments, make a gap."""
    by = {t: {c[0]: c for c in rows} for t, rows in hours.items()}
    life = {m["ticker"]: window(m, since, until) for m in e["markets"]}
    ends = sorted({h for rows in by.values() for h in rows} | {b for _, b in life.values()})
    if not ends:
        return []
    last: dict[str, tuple[float, float]] = {}
    out = []
    for h in range(ends[0], ends[-1] + 1, 3600):
        asks = bids = 0.0
        legs = 0
        for t, (a, b) in life.items():
            c, prev = by.get(t, {}).get(h), last.get(t)
            if c is not None:
                last[t] = c[2], c[4]
            if not a < h <= b:
                continue
            legs += 1
            asks += min(c[3] if c else 1.0, prev[1] if prev else 1.0)
            bids += max(c[1] if c else 0.0, prev[0] if prev else 0.0)
        if legs >= 2 and (asks < 1 - 1e-9 or bids > 1 + 1e-9):
            out.append(h)
    return out


def spans(ends: list[int], limit: int) -> list[tuple[int, int]]:
    """Hours joined into the fewest stretches of at most `limit` seconds."""
    out: list[tuple[int, int]] = []
    for h in ends:
        if out and h - out[-1][0] <= limit:
            out[-1] = out[-1][0], h
        else:
            out.append((h - 3600, h))
    return out


def fetch_minutes(api: Api, db: Db, since: float, until: float, cutoff: float) -> None:
    have = set(db.sql.execute("SELECT market, start FROM minutes"))
    old: list[tuple[int, int, str]] = []
    new: dict[int, list[tuple[int, int, str]]] = defaultdict(list)  # by stretch, so a stored start is always a stretch's
    events = kept = 0
    for e in db.events():
        if not in_scope(e, since):
            continue
        events += 1
        hours = {m["ticker"]: db.hourly(m["ticker"]) for m in e["markets"]}
        moved = {c[0] for rows in hours.values() for c in rows}  # without a candle the quotes stood still
        ends = [h for h in possible_hours(e, hours, since, until) if h in moved]
        kept += bool(ends)
        whole = spans(ends, ARCHIVE_PERIODS * 60)
        chunks = sorted({(h - 1) // CHUNK * CHUNK for h in ends})
        for m in e["markets"]:
            a, b = window(m, since, until)
            if archived(m, cutoff):
                old += [(x, y, m["ticker"]) for x, y in whole if x < b and y > a and (m["ticker"], x) not in have]
            else:
                for x in chunks:
                    if x < b and x + CHUNK > a and (m["ticker"], x) not in have:
                        new[x].append((x, x + CHUNK, m["ticker"]))
    work = [w for x in sorted(new) for w in batches(new[x], 60)]
    say(f"minute candles: {kept} of {events} events could have had a gap; {len(work)} batches, then {len(old)} archive requests")
    progress = Progress(api, "minute", len(work) + len(old))
    for a, b, tickers in work:
        for t, rows in live_candles(api, tickers, a, b, 1).items():
            db.sql.execute("INSERT OR REPLACE INTO minutes VALUES(?,?,?,?)", (t, a, b, pack(rows)))
        db.sql.commit()
        progress.step()
    for a, b, t in sorted(old, reverse=True):
        db.sql.execute("INSERT OR REPLACE INTO minutes VALUES(?,?,?,?)", (t, a, b, pack(archive_candles(api, t, a, b, 1))))
        db.sql.commit()
        progress.step()


def fetch(api: Api, db: Db, since: float, until: float) -> None:
    dates = db.fact("dates")
    if dates is None:
        page = api.get("/historical/cutoff")
        listing = api.get("/series")
        if page is None or listing is None:
            raise RuntimeError("Kalshi did not give its archive date and series")
        dates = [since, until, catalog.epoch(page["market_settled_ts"])]
        db.note("series", {s["ticker"]: {k: s[k] for k in ("ticker", "fee_multiplier", "fee_type") if k in s} for s in listing["series"]})
        db.note("dates", dates)
        db.sql.commit()
    elif dates[:2] != [since, until]:
        raise ValueError(f"this database covers {dates[:2]}; use another file for other dates")
    list_events(api, db, since)
    list_archive(api, db, since, dates[2])
    fetch_hours(api, db, since, until, dates[2])
    fetch_minutes(api, db, since, until, dates[2])
    db.note("complete", True)
    db.sql.commit()
    say(f"complete: {api.requests} requests, {api.refused} refused")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", type=Path, required=True)
    p.add_argument("--since", default="2026-07-01")
    p.add_argument("--until", default="2026-12-27T17:55")
    p.add_argument("--rate", type=float, default=2.0, help="requests per second (2)")
    a = p.parse_args()
    if not 0 < a.rate <= 3:
        sys.exit("--rate must be above 0 and at most 3: the live trader shares this address")
    lower()
    since, until = (datetime.fromisoformat(x).replace(tzinfo=UTC).timestamp() for x in (a.since, a.until))
    fetch(Api(a.rate), Db(a.db), since, until)
