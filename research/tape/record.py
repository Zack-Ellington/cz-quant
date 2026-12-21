"""Record raw Kalshi order-book websocket traffic to the tape (see tape_format.py).

The websocket is the sum-check trader's own `feeds.KalshiWSFeed`, subclassed: every
message the feed accepts into its book store is written as it arrived, and its
sequence-gap resubscriptions and reconnects are written as events. The trader's code
is not changed.

Markets: every open market of the events the sum-check discovery looks at (mutually
exclusive, two or more active legs, series not in its EXCLUDE_SERIES), plus all open
markets of each --series, refreshed every --refresh-minutes.

    uv run python record.py --root ~/tape [--series KXFED --series KXCPI] [--keep-days 90]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import signal
import subprocess
import time
from pathlib import Path

import _strategy_path  # noqa: F401  (before feeds)
from feeds import KalshiWSFeed, OrderBookStore
from kalshi_client import KalshiClient
from tape_format import TapeWriter, now_us, prune, record, recover

log = logging.getLogger("tape")


def default_exclude() -> str:
    from paper_ws import EXCLUDE_SERIES  # the trader's own list, so the two never drift

    return EXCLUDE_SERIES


class RecordingStore(OrderBookStore):
    """The feed's store, noticing when the stream connects and drops."""

    def __init__(self, on_stream=None):
        self._stream_since = None
        self._on_stream = on_stream
        super().__init__()

    @property
    def stream_since(self):  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._stream_since

    @stream_since.setter
    def stream_since(self, value):
        before, self._stream_since = self._stream_since, value
        if self._on_stream is not None and (before is None) != (value is None):
            self._on_stream(value is not None)


class RecordingFeed(KalshiWSFeed):
    """KalshiWSFeed that writes what it applies, and its gap and reconnect events."""

    def __init__(self, writer_put, credentials=None, **kw):
        self.put = writer_put
        store = RecordingStore(on_stream=self._stream_event)
        super().__init__(store, credentials=credentials, **kw)
        self.recorded = 0

    def _stream_event(self, up: bool):
        self.put(record("connect" if up else "disconnect", None, {"reconnects": getattr(self, "reconnects", 0)}))

    def handle(self, raw: str | bytes):
        ts_local = now_us()
        gap = super().handle(raw)
        m = json.loads(raw)  # parsed a second time: the feed's handle() keeps its own copy
        typ, msg = m.get("type"), m.get("msg") or {}
        if typ == "error":
            self.put(record("error", None, msg, ts_local=ts_local))
            return gap
        if gap is not None or typ not in ("orderbook_snapshot", "orderbook_delta"):
            return gap
        sid = m.get("sid")
        if sid in self._dead:
            return gap
        ticker = msg.get("market_ticker")
        if typ == "orderbook_delta" and ticker not in self.store.books:
            return gap  # the feed ignored it too
        stamp = msg.get("ts_ms")
        self.put(record("snapshot" if typ == "orderbook_snapshot" else "delta", ticker, msg,
                        ts_local=ts_local, ts_exchange=int(stamp) if stamp else None,
                        seq=m.get("seq"), sid=sid))
        self.recorded += 1
        return gap

    async def _resubscribe(self, sid):
        tickers = list(self._sid_tickers.get(sid, []))
        for t in tickers:
            self.put(record("gap", t, {"sid": sid}))
        await super()._resubscribe(sid)
        for t in sorted(self.wanted & set(tickers)):
            self.put(record("resubscribe", t, {"old_sid": sid}))


def discover(client: KalshiClient, exclude: str, extra_series: list[str], categories: set[str]) -> set[str]:
    tickers = set()
    for ev in client.iter_open_events():
        if categories and (ev.get("category") or "") not in categories:
            continue
        if not ev.get("mutually_exclusive"):
            continue
        legs = [m for m in ev.get("markets") or [] if m.get("status") == "active"]
        if len(legs) < 2 or (exclude and re.search(exclude, ev.get("series_ticker") or "")):
            continue
        tickers.update(m["ticker"] for m in legs)
    for s in extra_series:
        for ev in client.iter_open_events(series_ticker=s):
            tickers.update(m["ticker"] for m in ev.get("markets") or [] if m.get("status") == "active")
    return tickers


def commit() -> str | None:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                              cwd=os.path.dirname(os.path.abspath(__file__)), timeout=5).stdout.strip() or None
    except Exception:
        return None


class Recorder:
    def __init__(self, args):
        self.args = args
        self.root = Path(args.root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        for f in recover(self.root):
            log.warning("recovered crashed part file into %s", f)
        self.writer = TapeWriter(self.root, compresslevel=args.compresslevel, on_rotate=self._checkpoint)
        self.feed = RecordingFeed(self.writer.write)
        self.client = KalshiClient(max_rps=args.max_rps)
        self.sha = commit()
        self.started = time.time()
        self.writer.write(record("meta", None, {"event": "start", "commit": self.sha, "args": vars(args)}))

    def _checkpoint(self, ts_us):
        """Top of each hour file: every held book, so the hour replays on its own."""
        out = [record("meta", None, {"event": "file", "commit": self.sha, "books": len(self.feed.store.books)}
                      if hasattr(self, "feed") else {"event": "file", "commit": None, "books": 0}, ts_local=ts_us)]
        if hasattr(self, "feed"):
            ex = int(self.feed.store.exchange_ts * 1000) or None
            for t, b in self.feed.store.books.items():
                if b.updated:
                    out.append(record("checkpoint", t, {"yes": sorted(b.yes.items()), "no": sorted(b.no.items())},
                                      ts_local=ts_us, ts_exchange=ex))
        return out

    async def universe_loop(self):
        exclude = default_exclude() if self.args.exclude is None else self.args.exclude
        while True:
            try:
                tickers = await asyncio.to_thread(discover, self.client, exclude, self.args.series, set(self.args.category))
                if self.args.max_markets:
                    tickers = set(sorted(tickers)[: self.args.max_markets])
                added = len(tickers - self.feed.wanted)
                self.feed.set_tickers(tickers)
                self.writer.write(record("universe", None, {"markets": len(tickers), "added": added}))
                log.info("universe: %d markets (%d new)", len(tickers), added)
            except Exception as e:
                log.exception("discovery failed")
                self.writer.write(record("error", None, {"where": "discovery", "error": str(e)[:300]}))
            await asyncio.sleep(self.args.refresh_minutes * 60)

    async def housekeeping_loop(self):
        last_prune = 0.0
        while True:
            await asyncio.sleep(self.args.flush_seconds)
            self.writer.flush()
            if time.time() - last_prune > 3600:
                last_prune = time.time()
                for d in prune(self.root, self.args.keep_days):
                    log.info("retention: removed %s", d)
            if self.args.stats_seconds and int(time.time()) % self.args.stats_seconds < self.args.flush_seconds:
                self.stats()

    def stats(self):
        t = os.times()
        cpu = t.user + t.system
        wall = time.time() - self.started
        log.info("stats: %s records=%d raw_bytes=%d cpu=%.1fs wall=%.0fs cpu_pct=%.2f",
                 json.dumps(self.feed.status()), self.writer.records, self.writer.bytes_in,
                 cpu, wall, 100 * cpu / max(wall, 1e-9))

    async def run(self):
        tasks = [asyncio.create_task(c) for c in (self.feed.run(), self.universe_loop(), self.housekeeping_loop())]
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):  # Windows
                pass
        try:
            if self.args.duration:
                await asyncio.wait_for(stop.wait(), self.args.duration)
            else:
                await stop.wait()
        except (asyncio.TimeoutError, KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.stats()
            self.writer.write(record("meta", None, {"event": "stop"}))
            self.writer.close()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", default=os.environ.get("TAPE_ROOT", "~/tape"), help="tape directory")
    p.add_argument("--series", action="append", default=[], help="also record every open market of this series")
    p.add_argument("--category", action="append", default=[], help="only events in this category (repeatable)")
    p.add_argument("--exclude", default=None, help="series regex to skip (default: the sum-check's EXCLUDE_SERIES)")
    p.add_argument("--refresh-minutes", type=float, default=10.0)
    p.add_argument("--keep-days", type=int, default=90, help="retention in days")
    p.add_argument("--flush-seconds", type=float, default=5.0, help="crash loses at most this much")
    p.add_argument("--compresslevel", type=int, default=6)
    p.add_argument("--max-rps", type=float, default=2.0, help="REST discovery rate (shares the machine budget)")
    p.add_argument("--max-markets", type=int, default=0, help="cap markets (0 = no cap), for tests")
    p.add_argument("--duration", type=float, default=0, help="stop after this many seconds (0 = run forever)")
    p.add_argument("--stats-seconds", type=int, default=300)
    return p.parse_args(argv)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    args = parse_args(argv)
    asyncio.run(Recorder(args).run())


if __name__ == "__main__":
    main()
