"""Continuous pre-filter Kalshi market collection. Never opens an account or order client."""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import batched
from multiprocessing import get_context
from pathlib import Path
from queue import Full, Queue
from threading import Event

import httpx
from websockets.exceptions import ConnectionClosed

from .kalshi import Kalshi
from .kalshi_archive import Archive, _line
from .kalshi_catalog import Row, active_tickers, discover
from .kalshi_market import SequenceGap, window
from .kalshi_stream import _public_frame, depth_connection, environment

log = logging.getLogger(__name__)

# Messages held while a burst or a catalog refresh delays processing. The websockets default (16)
# makes the reading and processing threads wait on each other for nearly every message.
_RECEIVE_QUEUE = 65536
# Opening snapshots requested but not yet received. Asking for more while behind makes Kalshi
# end the connection with error 25.
_MAX_REQUESTED = 5000


@dataclass(frozen=True)
class _Catalog:
    """One discovery result, encoded where it was collected."""

    body: bytes
    events: list[str]
    active: frozenset[str]

    def record(self, at: float) -> tuple[Row, bytes]:
        """Return the summary checked by the archive and the full row stamped with its receipt time."""
        return ({"kind": "catalog", "at": at, "events": self.events, "series": {}},
                self.body[:-2] + b',"at":' + json.dumps(at).encode() + b"}\n")


_tracked: list[Row] = []  # events followed through settlement, kept in the catalog process


def _load_catalog(first: bool, stop: float | None) -> _Catalog:
    api = Kalshi(authenticated=False)
    try:
        catalog = discover(api, [] if first else _tracked, stop)
    finally:
        api.http.close()
    _tracked[:] = catalog["events"]
    return _Catalog(_line(catalog), [e["event_ticker"] for e in _tracked], frozenset(active_tickers(_tracked)))


def _catalog_process() -> None:
    if hasattr(os, "nice"):
        os.nice(5)  # recording comes first when the CPU is short
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _catalog_worker() -> Executor:
    """Parsing and encoding the catalog takes seconds of CPU. In this process it would delay every message."""
    return ProcessPoolExecutor(1, mp_context=get_context("spawn"), initializer=_catalog_process)


@contextmanager
def _writer(archive: Archive) -> Iterator[Callable[..., None]]:
    pending: Queue[tuple[Row, bytes | None] | None] = Queue(65536)
    closing = Event()

    def consume() -> None:
        while (item := pending.get()) is not None:
            archive.write(*item)
            if pending.empty():
                closing.wait(0.05)  # write in batches: waking for each message slows the reader

    with ThreadPoolExecutor(1) as executor:
        writing = executor.submit(consume)

        def append(row: Row, line: bytes | None = None) -> None:
            if writing.done():
                writing.result()
            try:
                pending.put_nowait((row, line))
            except Full as exc:
                raise SequenceGap("capture writer is behind") from exc

        try:
            yield append
        finally:
            closing.set()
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


def _collect(api: Kalshi, archive: Archive, worker: Executor, interval_ms: int, refresh: float,
             stop: float | None, once: bool) -> None:
    catalog = worker.submit(_load_catalog, True, stop).result()
    wanted = set(catalog.active)
    if not wanted:
        raise ValueError("no active markets")
    clock = _session_clock()
    archive.write(*catalog.record(clock()))
    with depth_connection(api, max_queue=_RECEIVE_QUEUE) as socket, _writer(archive) as append:
        subscription = requested = 0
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
            if now >= send_at and requested <= _MAX_REQUESTED:
                batch = next(batches, ())
                if batch:
                    subscription += 1
                    socket.send(json.dumps({"id": 1 + subscription, "cmd": "subscribe",
                                            "params": {"channels": ["orderbook_delta"], "market_tickers": batch,
                                                       "update_interval_ms": interval_ms}}))
                    subscribed.update(batch)
                    requested += len(batch)
                    send_at = now + 0.15
                else:
                    send_at = float("inf")
            if now >= heartbeat:
                log.info("depth active=%d subscribed=%d pending=%d seq=%s", len(wanted), len(subscribed), len(missing), seq)
                if ready:
                    append({"kind": "heartbeat", "at": now})
                heartbeat = now + 5
            if ready and now >= refresh_at and pending is None and not missing:
                pending = worker.submit(_load_catalog, False, stop)
            if pending is not None and pending.done():
                catalog = pending.result()
                pending = None
                wanted = set(catalog.active)
                missing = wanted - subscribed
                batches = iter(batched(sorted(missing), 500))
                send_at = now
                deadline = now + 180
                refresh_at = now + refresh
                received = clock()
                if stop is not None and received >= stop:
                    append({"at": stop, "kind": "heartbeat"})
                    return
                append(*catalog.record(received))
            wait = min(heartbeat, send_at if requested <= _MAX_REQUESTED else now + 0.5, now + 0.5, stop or float("inf")) - clock()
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
                if ticker in missing:
                    missing.remove(ticker)
                    requested -= 1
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
                         min_free_bytes=min_free_bytes, max_bytes=max_bytes) as archive, _catalog_worker() as worker:
                _collect(api, archive, worker, interval_ms, refresh, last, once)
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
