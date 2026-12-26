"""Continuous pre-filter Kalshi market collection. Never opens an account or order client."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import batched
from pathlib import Path
from queue import Full, Queue

import httpx
from websockets.exceptions import ConnectionClosed

from .kalshi import Kalshi
from .kalshi_archive import Archive
from .kalshi_catalog import Row, active_tickers, discover
from .kalshi_market import SequenceGap, window
from .kalshi_stream import _public_frame, depth_connection, environment

log = logging.getLogger(__name__)

# Messages held while a burst or a catalog refresh delays processing. The websockets default (16)
# makes the reading and processing threads wait on each other for nearly every message.
_RECEIVE_QUEUE = 65536


@contextmanager
def _writer(archive: Archive) -> Iterator[Callable[[Row], None]]:
    pending: Queue[Row | None] = Queue(65536)

    def consume() -> None:
        while (item := pending.get()) is not None:
            archive.write(item)

    with ThreadPoolExecutor(1) as executor:
        writing = executor.submit(consume)

        def append(row: Row) -> None:
            if writing.done():
                writing.result()
            try:
                pending.put_nowait(row)
            except Full as exc:
                raise SequenceGap("capture writer is behind") from exc

        try:
            yield append
        finally:
            while not writing.done():
                try:
                    pending.put(None, timeout=0.1)
                    break
                except Full:
                    continue
            writing.result()


def _session_clock() -> Callable[[], float]:
    epoch = time.time()
    origin = time.monotonic()

    def read() -> float:
        elapsed = time.monotonic() - origin
        at = epoch + elapsed
        wall = time.time()
        if wall < at - 0.05 or wall > epoch + (time.monotonic() - origin) + 0.05:
            raise SequenceGap("local clock changed during capture")
        return at

    return read


def _collect(api: Kalshi, archive: Archive, interval_ms: int, refresh: float,
             stop: float | None, once: bool) -> None:
    catalog = discover(api, [], stop)
    wanted = active_tickers(catalog["events"])
    if not wanted:
        raise ValueError("no active markets")
    clock = _session_clock()
    archive.write({**catalog, "at": clock()})
    with depth_connection(api, max_queue=_RECEIVE_QUEUE) as socket, ThreadPoolExecutor(1) as worker, _writer(archive) as append:
        subscription = 0
        subscribed: set[str] = set()
        missing = wanted.copy()
        ready = False
        sid = seq = lifecycle_sid = None
        pending = None
        start = clock()
        deadline = start + 180
        refresh_at = start + refresh
        heartbeat = start + 5
        batches = iter(batched(sorted(wanted), 500))
        send_at = start
        socket.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {"channels": ["market_lifecycle_v2"]}}))
        while True:
            now = clock()
            if stop is not None and now >= stop:
                if not ready:
                    raise TimeoutError("stop before full coverage")
                if missing:
                    raise TimeoutError("stop before catalog expansion completed")
                append({"at": stop, "kind": "heartbeat"})
                return
            if missing and now >= deadline:
                raise TimeoutError(f"missing {len(missing)} opening snapshots")
            if now >= send_at:
                batch = next(batches, ())
                if batch:
                    subscription += 1
                    socket.send(json.dumps({"id": 1 + subscription, "cmd": "subscribe",
                                            "params": {"channels": ["orderbook_delta"], "market_tickers": batch,
                                                       "update_interval_ms": interval_ms}}))
                    subscribed.update(batch)
                    send_at = now + 0.15
                else:
                    send_at = float("inf")
            if now >= heartbeat:
                log.info("depth active=%d subscribed=%d pending=%d seq=%s", len(wanted), len(subscribed), len(missing), seq)
                if ready:
                    append({"kind": "heartbeat", "at": now})
                heartbeat = now + 5
            if ready and now >= refresh_at and pending is None and not missing:
                pending = worker.submit(discover, api, catalog["events"], stop)
            if pending is not None and pending.done():
                catalog = pending.result()
                pending = None
                wanted = active_tickers(catalog["events"])
                missing = wanted - subscribed
                batches = iter(batched(sorted(missing), 500))
                send_at = now
                deadline = now + 180
                refresh_at = now + refresh
                received = clock()
                if stop is not None and received >= stop:
                    append({"at": stop, "kind": "heartbeat"})
                    return
                append({**catalog, "at": received})
            wait = min(heartbeat, send_at, now + 0.5, stop or float("inf")) - clock()
            if wait <= 0:
                continue
            try:
                raw = socket.recv(timeout=wait)
            except TimeoutError:
                continue
            at = clock()
            if stop is not None and at >= stop:
                continue
            data = json.loads(raw)
            kind = data["type"]
            msg = data.get("msg", {})
            if kind == "error":
                raise ValueError(f"Kalshi rejected subscription id={data.get('id')} code={msg.get('code')}")
            if kind == "subscribed" and data.get("id") == 1:
                lifecycle_sid = msg["sid"]
                continue
            if kind == "unsubscribed":
                raise SequenceGap("subscription ended unexpectedly")
            if kind == "market_lifecycle_v2":
                if msg["market_ticker"] in subscribed:
                    append({"at": at, "kind": "lifecycle", "msg": {k: msg[k] for k in
                            ("market_ticker", "event_type", "close_ts", "result", "settlement_value_dollars") if k in msg}})
                continue
            if lifecycle_sid is not None and data.get("sid") == lifecycle_sid:
                continue
            if kind in ("ok", "subscribed") and (data.get("seq") is None or data.get("id") == 1):
                continue
            if kind not in ("ok", "subscribed", "orderbook_delta", "orderbook_snapshot"):
                raise ValueError(f"unexpected Kalshi depth message type={kind}")
            frame = _public_frame(data)
            if type(frame.get("sid")) is not int or type(frame.get("seq")) is not int:
                raise SequenceGap("missing sequence")
            if seq is not None and (frame["sid"] != sid or frame["seq"] != seq + 1):
                raise SequenceGap("Kalshi universe sequence gap")
            if seq is None and frame.get("sending_ts_ms") is not None:
                archive.opening_clock(start * 1000, frame["sending_ts_ms"], at * 1000)
            sid, seq = frame["sid"], frame["seq"]
            if kind in ("orderbook_snapshot", "orderbook_delta"):
                ticker = msg["market_ticker"]
                if ticker not in subscribed or (ticker in missing and kind != "orderbook_snapshot"):
                    raise SequenceGap("unexpected book or delta before snapshot")
                missing.discard(ticker)
            append({"at": at, "kind": "frame", "frame": frame})
            if not ready and not missing:
                ready = True
                append({"at": at, "kind": "ready"})
                log.info("ready markets=%d seq=%s tick_ms=%d", len(wanted), seq, interval_ms)
                if once:
                    return


def collect(path: Path, *, interval_ms: int, refresh: float, start: str | None, stop: str | None, once: bool,
            retries: int, chunk_seconds: float, min_free_bytes: int, max_bytes: int) -> None:
    """Record a full universe and isolate each connection in a fresh session."""
    first, last = window(start, stop)
    if first is not None:
        time.sleep(max(0, first - time.time()))
    if last is not None and time.time() >= last:
        raise ValueError("Kalshi recording window has ended")
    if retries:
        path.mkdir()
    for attempt in range(retries + 1):
        output = path / f"session-{attempt + 1:04d}" if retries else path
        api = Kalshi(authenticated=False)
        try:
            log.info("recording %s tick_ms=%d", output, interval_ms)
            with Archive(output, environment=environment(api.base), interval_ms=interval_ms, chunk_seconds=chunk_seconds,
                         min_free_bytes=min_free_bytes, max_bytes=max_bytes) as archive:
                _collect(api, archive, interval_ms, refresh, last, once)
            log.info("sealed %s", output)
            return
        except (SequenceGap, ConnectionClosed, ConnectionError, TimeoutError, httpx.TransportError) as exc:
            delay = 2 ** min(attempt, 6)
            if attempt >= retries or (last is not None and time.time() + delay >= last):
                raise
            log.warning("gap=%s reconnect_in_seconds=%d", type(exc).__name__, delay)
        finally:
            api.http.close()
        time.sleep(delay)
