"""Record raw Kalshi order-book websocket traffic to the tape (see tape_format.py).

The websocket is `czquant.kalshi_feed.KalshiWSFeed`, the feed the traders use, subclassed: every
message the feed accepts into its book store is written as it arrived, and its
sequence-gap resubscriptions and reconnects are written as events.

Markets: every open market of the events the sum-check discovery looks at (mutually
exclusive, two or more active legs, series not in EXCLUDE_SERIES), plus all open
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

from czquant.kalshi import Kalshi
from czquant.kalshi_feed import KalshiWSFeed, OrderBookStore
from tape_format import TapeWriter, free_space_guard, now_us, prune, raw_line, record, recover

log = logging.getLogger("tape")


REST_URL = "https://api.elections.kalshi.com/trade-api/v2"  # the exchange the websocket is on
# Copied from kalshi-sum-check-unwind/paper_ws.py: projects never import each other. When the
# trader's list changes, change this one too, or pass --exclude.
EXCLUDE_SERIES = (r"^KX(ATP|WTA|ITF|DAVIS|UNITEDCUP|CS2|DOTA|LOL|VALORANT|R6|OW|COD|RL)"
                  r"|^KX(EPL|SERIEA|LALIGA|BUNDES|LIGUE|UCL|UEL|UECL|MLS|SOCCER|FACUP|EFL|EREDIV|LIGAMX|BRASIL"
                  r"|SAUDI|COPA|ARGPREM|SCOTPREM|PORT|TURK|NBA|WNBA|NCAAMB|NCAAWB|EUROLEAGUE|NBL|CBA|NFL|NCAAF"
                  r"|NHL|KHL|AHL|SHL|MLB|NPB|KBO).*(GAME|MATCH)$")


class EventLister:
    """Open events with their markets, at most `max_rps` pages a second."""

    def __init__(self, api: Kalshi, max_rps: float):
        self.api, self.pause = api, 1.0 / max_rps

    def iter_open_events(self, series_ticker: str | None = None):
        params = {"status": "open", "with_nested_markets": "true", "limit": 200}
        if series_ticker:
            params["series_ticker"] = series_ticker
        while True:
            page = self.api.get("/events", params)
            yield from page.get("events") or []
            if not page.get("cursor"):
                return
            params["cursor"] = page["cursor"]
            time.sleep(self.pause)


class RecordingStore(OrderBookStore):
    """The feed's store: writes each message the feed applies, and notices when the
    stream connects and drops.

    KalshiWSFeed calls snapshot()/delta() exactly for the messages it accepts (sequence
    checked, live subscription, a delta only onto a book it holds), so recording here
    keeps the tape identical to the live store without parsing the message twice.
    The frame itself is written verbatim as the payload.
    """

    def __init__(self, writer, on_stream=None):
        self._stream_since = None
        self._on_stream = on_stream
        self.writer = writer
        self.frame: str = ""  # the raw message being applied, set by RecordingFeed.handle
        self.frame_ts = 0
        self.recorded = 0
        super().__init__()

    @property
    def stream_since(self):  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._stream_since

    @stream_since.setter
    def stream_since(self, value):
        before, self._stream_since = self._stream_since, value
        if self._on_stream is not None and (before is None) != (value is None):
            self._on_stream(value is not None)

    def _record(self, type_: str, ticker: str):
        ex = self.message_ts
        self.writer.write_line(self.frame_ts, raw_line(self.frame_ts, None if ex is None else round(ex * 1000),
                                                       ticker, type_, self.frame))
        self.recorded += 1

    def snapshot(self, ticker, yes, no):
        super().snapshot(ticker, yes, no)
        self._record("snapshot", ticker)

    def delta(self, ticker, side, price, delta):
        super().delta(ticker, side, price, delta)
        self._record("delta", ticker)


class RecordingFeed(KalshiWSFeed):
    """KalshiWSFeed that writes what it applies, and its gap and reconnect events."""

    def __init__(self, writer, credentials, **kw):
        self.writer = writer
        store = RecordingStore(writer, on_stream=self._stream_event)
        super().__init__(store, credentials, **kw)
        self.rstore = store

    @property
    def recorded(self) -> int:
        return self.rstore.recorded

    def put(self, rec: dict):
        self.writer.write(rec)

    def _stream_event(self, up: bool):
        self.put(record("connect" if up else "disconnect", None, {"reconnects": getattr(self, "reconnects", 0)}))

    def handle(self, raw: str | bytes):
        text = raw if isinstance(raw, str) else raw.decode()
        self.rstore.frame, self.rstore.frame_ts = text, now_us()
        gap = super().handle(text)
        if '"error"' in text[:40]:
            m = json.loads(text)
            if m.get("type") == "error":
                self.put(record("error", None, m.get("msg"), ts_local=self.rstore.frame_ts))
        return gap

    async def _resubscribe(self, sid):
        tickers = list(self._sid_tickers.get(sid, []))
        for t in tickers:
            self.put(record("gap", t, {"sid": sid}))
        await super()._resubscribe(sid)
        for t in sorted(self.wanted & set(tickers)):
            self.put(record("resubscribe", t, {"old_sid": sid}))


def discover(client: EventLister, exclude: str, extra_series: list[str], categories: set[str]) -> set[str]:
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
        api = Kalshi(base_url=REST_URL)
        self.feed = RecordingFeed(self.writer, (api.key_id, api.key))
        self.client = EventLister(api, args.max_rps)
        self.sha = commit()
        self.started = time.time()
        self.stop = asyncio.Event()
        self.exit_code = 0
        t = os.times()
        self._last_stats = (t.user + t.system, self.started, 0)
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
        exclude = EXCLUDE_SERIES if self.args.exclude is None else self.args.exclude
        if self.args.also_exclude:
            exclude = "|".join(f"(?:{x})" for x in [exclude, *self.args.also_exclude] if x)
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
            removed, ok = free_space_guard(self.root, int(self.args.min_free_gb * 1e9))
            for d in removed:
                log.warning("disk: under %.1f GB free, removed oldest day %s", self.args.min_free_gb, d)
            if not ok:
                log.error("disk: under %.1f GB free with only today's tape left; stopping", self.args.min_free_gb)
                self.exit_code = 2  # systemd: RestartPreventExitStatus=2
                self.stop.set()
                return
            if self.args.stats_seconds and time.time() - self._last_stats[1] >= self.args.stats_seconds:
                self.stats()

    def stats(self):
        """CPU (all threads) and records since the last stats line, and in total."""
        t = os.times()
        cpu, wall = t.user + t.system, time.time()
        lc, lw, lr = self._last_stats
        self._last_stats = (cpu, wall, self.writer.records)
        log.info("stats: %s records=%d raw_bytes=%d cpu=%.1fs wall=%.0fs interval_cpu_pct=%.2f interval_rec_per_s=%.0f",
                 json.dumps(self.feed.status()), self.writer.records, self.writer.bytes_in, cpu, wall - self.started,
                 100 * (cpu - lc) / max(wall - lw, 1e-9), (self.writer.records - lr) / max(wall - lw, 1e-9))

    async def run(self):
        tasks = [asyncio.create_task(c) for c in (self.feed.run(), self.universe_loop(), self.housekeeping_loop())]
        stop = self.stop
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
    p.add_argument("--exclude", default=None, help="series regex to skip (default: EXCLUDE_SERIES)")
    p.add_argument("--also-exclude", action="append", default=[],
                   help="series regex to skip in addition to --exclude (repeatable)")
    p.add_argument("--refresh-minutes", type=float, default=10.0)
    p.add_argument("--keep-days", type=int, default=90, help="retention in days")
    p.add_argument("--min-free-gb", type=float, default=5.0,
                   help="delete oldest days to keep this much disk free; stop if only today is left")
    p.add_argument("--flush-seconds", type=float, default=5.0, help="crash loses at most this much")
    p.add_argument("--compresslevel", type=int, default=1, help="gzip level; 1 is cheapest on CPU")
    p.add_argument("--max-rps", type=float, default=2.0, help="REST discovery rate (shares the machine budget)")
    p.add_argument("--max-markets", type=int, default=0, help="cap markets (0 = no cap), for tests")
    p.add_argument("--duration", type=float, default=0, help="stop after this many seconds (0 = run forever)")
    p.add_argument("--stats-seconds", type=int, default=300)
    return p.parse_args(argv)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    args = parse_args(argv)
    async def go():
        rec = Recorder(args)
        await rec.run()
        return rec.exit_code

    raise SystemExit(asyncio.run(go()))


if __name__ == "__main__":
    main()
