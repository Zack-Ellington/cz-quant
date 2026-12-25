"""Live order books for the paper trader.

Two feeds fill the same OrderBookStore:

  KalshiWSFeed   Kalshi's `orderbook_delta` WebSocket channel: one snapshot per
                 market, then signed deltas. Requires an API key (the socket
                 rejects anonymous connections with HTTP 401). Sequence gaps
                 trigger a resubscribe; disconnects reconnect with backoff.
  RestPollFeed   Polls GET /markets/orderbooks in batches of 100. Slower (a full
                 sweep every few seconds) but needs no key, so the environment can
                 run and be tested before a production key is set up.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict

from kalshi_client import load_credentials, signed_headers
from pricing import Book, parse_book

log = logging.getLogger("feeds")

WS_URL = "wss://api.elections.kalshi.com/trade-api/ws/v2"
WS_PATH = "/trade-api/ws/v2"
SUBSCRIBE_CHUNK = 200  # tickers per subscribe command


def _price(p, dollars: bool) -> float:
    return round(float(p) if dollars else float(p) / 100, 6)


def _levels(msg: dict, side: str):
    """[(price_dollars, qty)] from a snapshot, whichever encoding Kalshi sent."""
    for key, dollars in ((f"{side}_dollars_fp", True), (f"{side}_dollars", True), (side, False)):
        if key in msg:
            return [(_price(p, dollars), float(q)) for p, q in msg[key] or []]
    return []


class LocalBook:
    """One market's bids, keyed by price, from Kalshi's YES and NO perspectives."""

    __slots__ = ("moved", "no", "snapshot_at", "top_no", "top_yes", "updated", "yes")

    def __init__(self):
        self.yes: dict[float, float] = {}
        self.no: dict[float, float] = {}
        self.updated = 0.0
        self.snapshot_at = 0.0
        # Best bid on each side (0 = none), and whether either changed since last looked at.
        self.top_yes = self.top_no = 0.0
        self.moved = True

    def snapshot(self, yes, no, *, received=None):
        self.yes = {p: q for p, q in yes if q > 0}
        self.no = {p: q for p, q in no if q > 0}
        self.top_yes, self.top_no = max(self.yes, default=0.0), max(self.no, default=0.0)
        self.moved = True
        self.updated = self.snapshot_at = time.time() if received is None else received

    def apply_delta(self, side: str, price: float, delta: float):
        levels = self.yes if side == "yes" else self.no
        q = levels.get(price, 0.0) + delta
        if q > 1e-9:
            levels[price] = q
        else:
            levels.pop(price, None)
        top = self.top_yes if side == "yes" else self.top_no
        if price >= top:  # nothing below the best price can change it
            best = price if price in levels else max(levels, default=0.0)
            if best != top:
                if side == "yes":
                    self.top_yes = best
                else:
                    self.top_no = best
                self.moved = True
        self.updated = time.time()

    def to_book(self) -> Book:
        return parse_book({"yes_dollars": list(self.yes.items()), "no_dollars": list(self.no.items())})


class OrderBookStore:
    """Books by ticker, plus paper fills that the real book doesn't know about.

    A paper fill takes no real liquidity, so without this overlay the engine would
    "fill" the same resting orders over and over. Consumed quantity is subtracted
    when a book is read. It's only forgotten once the real level has been absent for
    `refill_seconds`: a level that flickers out of one snapshot (or is cancelled and
    re-posted by the same maker) is still the liquidity that was already taken.
    The engine rebuilds the overlay from open trades in the ledger on start.
    """

    def __init__(self, on_update=None, refill_seconds: float = 300.0, *, now=None):
        self.now = now or time.time
        self.books: dict[str, LocalBook] = defaultdict(LocalBook)
        # ticker -> {(side, price): [qty, gone_since or None]}
        self.consumed: dict[str, dict[tuple[str, float], list]] = defaultdict(dict)
        self.on_update = on_update  # callback(ticker)
        self.refill_seconds = refill_seconds
        self.messages = 0
        # Set by a streaming feed: the connection's start time while it is up, else None.
        # A streamed book with no messages is unchanged, not old, so while the stream is up
        # any book snapshotted on it counts as current however quiet its market is.
        self.stream_since: float | None = None
        # Kalshi's own clock: the stamp on the message being applied, and the latest applied.
        self.message_ts: float | None = None
        self.exchange_ts = 0.0

    def _changed(self, ticker):
        self.messages += 1
        b = self.books[ticker]
        overlay = self.consumed.get(ticker)
        if overlay:
            now = self.now()
            for key, entry in list(overlay.items()):
                side, price = key
                if price in (b.yes if side == "yes" else b.no):
                    entry[1] = None
                elif entry[1] is None:
                    entry[1] = now
                if entry[1] is not None and now - entry[1] >= self.refill_seconds:
                    del overlay[key]
        if self.on_update:
            self.on_update(ticker)

    def snapshot(self, ticker, yes, no, *, received=None):
        self.books[ticker].snapshot(yes, no, received=self.now() if received is None else received)
        self._changed(ticker)

    def delta(self, ticker, side, price, delta):
        self.books[ticker].apply_delta(side, price, delta)
        self._changed(ticker)

    def book(self, ticker) -> Book | None:
        b = self.books.get(ticker)
        if b is None or not b.updated:
            return None
        overlay = self.consumed.get(ticker) or {}
        yes = {p: q - overlay.get(("yes", p), (0.0,))[0] for p, q in b.yes.items()}
        no = {p: q - overlay.get(("no", p), (0.0,))[0] for p, q in b.no.items()}
        return parse_book({"yes_dollars": [(p, q) for p, q in yes.items() if q > 1e-9],
                           "no_dollars": [(p, q) for p, q in no.items() if q > 1e-9]})

    def consume(self, ticker, side_book: str, price: float, qty: float):
        """Record a paper fill. side_book is the YES-view side taken: 'ask' or 'bid'.
        A YES ask at p is a NO bid at 1 - p; a YES bid at p is a YES bid."""
        key = ("no", round(1 - price, 6)) if side_book == "ask" else ("yes", round(price, 6))
        entry = self.consumed[ticker].setdefault(key, [0.0, None])
        entry[0] += qty
        entry[1] = None

    def load_consumed(self, rows):
        """Replace the overlay with the paper venue's own record of taken liquidity.

        rows: (ticker, side, native_price, quantity, absent_since). The paper broker nets
        these from every fill, so pricing against anything else sizes baskets on depth
        the venue will refuse, and legs come back canceled or partial.
        """
        overlay: dict[str, dict[tuple[str, float], list]] = defaultdict(dict)
        for ticker, side, price, qty, absent_since in rows:
            overlay[ticker][(side, round(float(price), 6))] = [float(qty), absent_since]
        self.consumed = overlay

    def consumed_qty(self, ticker) -> float:
        return sum(e[0] for e in (self.consumed.get(ticker) or {}).values())

    def _live(self, b) -> bool:
        return self.stream_since is not None and b.snapshot_at >= self.stream_since

    def skew(self, tickers) -> float:
        """Seconds between the oldest and newest of these books: legs read at different moments.

        Streamed books that are live are all current now, so they are in step whatever
        their last change was."""
        books = [b for b in (self.books.get(t) for t in tickers) if b is not None and b.updated]
        if len(books) != len(tickers):
            return float("inf")
        now = self.now()
        times = [now if self._live(b) else b.updated for b in books]
        return max(times) - min(times)

    def age(self, ticker) -> float:
        b = self.books.get(ticker)
        if not b or not b.updated:
            return float("inf")
        return 0.0 if self._live(b) else self.now() - b.updated


class KalshiWSFeed:
    mode = "websocket"

    def __init__(self, store: OrderBookStore, url: str = WS_URL, credentials=None):
        self.store = store
        self.url = url
        self.key_id, self.private_key = credentials or load_credentials()
        if not self.private_key:
            raise RuntimeError("The Kalshi WebSocket needs KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH.")
        self.wanted: set[str] = set()
        self.subscribed: set[str] = set()
        self._ws = None
        self._next_id = 1
        self._cmd_tickers: dict[int, list[str]] = {}
        self._sid_tickers: dict[int | None, list[str]] = {}
        self._seq: dict[int, int] = {}
        self._dead: set[int] = set()  # cancelled sids whose last messages may still arrive
        self.connected = False
        self.reconnects = 0
        self.gaps = 0
        self.errors = 0

    def set_tickers(self, tickers):
        self.wanted = set(tickers)

    async def _subscribe(self, tickers):
        if self._ws is None:
            raise RuntimeError("self._ws not set")
        for i in range(0, len(tickers), SUBSCRIBE_CHUNK):
            chunk = tickers[i : i + SUBSCRIBE_CHUNK]
            cid = self._next_id
            self._next_id += 1
            self._cmd_tickers[cid] = chunk
            await self._ws.send(json.dumps({"id": cid, "cmd": "subscribe",
                                            "params": {"channels": ["orderbook_delta"], "market_tickers": chunk}}))
            self.subscribed.update(chunk)

    def _drop(self, tickers):
        """Forget these books and let the sync loop subscribe the wanted ones again."""
        for ticker in tickers:
            self.store.books.pop(ticker, None)
        self.subscribed.difference_update(tickers)

    async def _resubscribe(self, sid):
        """Messages were lost on `sid`: cancel it and subscribe every market it carried."""
        if self._ws is None:
            raise RuntimeError("self._ws not set")
        tickers = self._sid_tickers.pop(sid, [])
        self._seq.pop(sid, None)
        self._dead.add(sid)
        self.gaps += 1
        self._drop(tickers)
        cid = self._next_id
        self._next_id += 1
        await self._ws.send(json.dumps({"id": cid, "cmd": "unsubscribe", "params": {"sids": [sid]}}))
        await self._subscribe(sorted(self.wanted & set(tickers)))

    def handle(self, raw: str | bytes):
        """Apply one message. Returns a sid needing resubscription, or None.

        Kalshi keeps one subscription per channel: the first subscribe is answered with
        `subscribed`, and later ones add markets to the same sid and are answered with `ok`.
        That `ok` takes a number in the sid's sequence, so it has to be counted like a book
        message, and a lost message means every market on the sid needs a new snapshot.
        """
        m = json.loads(raw)
        typ, msg = m.get("type"), m.get("msg") or {}
        sid = m.get("sid") if m.get("sid") is not None else (msg.get("sid") if isinstance(msg, dict) else None)
        if typ == "error":
            self.errors += 1
            log.warning("ws error: %s", msg)
            self._drop(self._cmd_tickers.pop(m.get("id"), []))  # not subscribed: try again
            return None
        if typ in ("subscribed", "ok"):
            tickers = self._cmd_tickers.pop(m.get("id"), [])
            if sid in self._dead:  # added to a subscription that has since been cancelled
                self._drop(tickers)
            else:
                self._sid_tickers.setdefault(sid, []).extend(tickers)
        if sid in self._dead:
            return None
        seq = m.get("seq")
        if sid is not None and seq is not None:
            last = self._seq.get(sid)
            if last is not None and seq != last + 1:
                return sid
            self._seq[sid] = seq
        if typ not in ("orderbook_snapshot", "orderbook_delta"):
            return None
        ticker = msg.get("market_ticker")
        stamp = msg.get("ts_ms")
        message_ts = float(stamp) / 1000 if stamp else None
        self.store.message_ts = message_ts
        if message_ts is not None:
            self.store.exchange_ts = max(self.store.exchange_ts, message_ts)
        if typ == "orderbook_snapshot":
            self.store.snapshot(ticker, _levels(msg, "yes"), _levels(msg, "no"))
        elif ticker in self.store.books:  # a change to a book we hold no snapshot of is not a book
            dollars = "price_dollars" in msg
            price = _price(msg["price_dollars"] if dollars else msg["price"], dollars)
            delta = float(msg["delta_fp"] if "delta_fp" in msg else msg["delta"])
            self.store.delta(ticker, msg["side"], price, delta)
        return None

    async def run(self):
        import websockets

        backoff = 1.0
        while True:
            try:
                headers = signed_headers(self.key_id, self.private_key, "GET", WS_PATH)
                async with websockets.connect(self.url, additional_headers=headers, max_size=2**24,
                                              ping_interval=10, open_timeout=15) as ws:
                    self._ws, self.connected, backoff = ws, True, 1.0
                    self.store.stream_since = time.time()
                    self.subscribed.clear()
                    self._seq.clear()
                    self._sid_tickers.clear()
                    self._cmd_tickers.clear()
                    self._dead.clear()
                    pending = asyncio.create_task(self._sync_loop())
                    try:
                        async for raw in ws:
                            gap = self.handle(raw)
                            if gap is not None:
                                await self._resubscribe(gap)
                    finally:
                        pending.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network drop, auth refusal, server close
                log.warning("websocket disconnected: %s", e, exc_info=True)
            self.connected = False
            self.store.stream_since = None  # books age from their last message until resubscribed
            self.reconnects += 1
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def _sync_loop(self):
        """Subscribe tickers the universe added (removals are simply ignored downstream)."""
        while True:
            new = sorted(self.wanted - self.subscribed)
            if new:
                await self._subscribe(new)
            await asyncio.sleep(2)

    def status(self):
        return {"mode": self.mode, "connected": self.connected, "subscribed": len(self.subscribed),
                "reconnects": self.reconnects, "seq_gaps": self.gaps, "errors": self.errors}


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
