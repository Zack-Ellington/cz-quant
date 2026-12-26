"""Public Kalshi depth capture on one authenticated, sequence-checked subscription."""

from __future__ import annotations

import json
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from websockets.sync.client import connect

from .kalshi import Kalshi
from .kalshi_market import KalshiDepth, event_details
from .kalshi_tape import Tape

log = logging.getLogger(__name__)

_PATH = "/trade-api/ws/v2"
_HOSTS = {
    "https://external-api.kalshi.com/trade-api/v2": "external-api-ws.kalshi.com",
    "https://api.elections.kalshi.com/trade-api/v2": "external-api-ws.kalshi.com",
    "https://external-api.demo.kalshi.co/trade-api/v2": "external-api-ws.demo.kalshi.co",
    "https://demo-api.kalshi.co/trade-api/v2": "external-api-ws.demo.kalshi.co",
}
_PUBLIC = {
    "market_ticker", "market_id", "clock", "price_dollars", "price", "side", "delta_fp", "delta",
    "yes_dollars_fp", "no_dollars_fp", "yes_dollars", "no_dollars", "yes", "no",
    "ts", "ts_ms", "channel", "sid",
}


def _public_frame(data: dict[str, Any]) -> dict[str, Any]:
    if data["type"] not in ("subscribed", "ok", "orderbook_snapshot", "orderbook_delta"):
        raise ValueError("Kalshi depth subscription failed or returned an unexpected message")
    frame = {k: data[k] for k in ("type", "id", "sid", "seq", "sending_ts_ms") if k in data}
    frame["msg"] = {k: v for k, v in data.get("msg", {}).items() if k in _PUBLIC}
    if frame["msg"].get("channel", "orderbook_delta") != "orderbook_delta":
        raise ValueError("unexpected Kalshi subscription")
    return frame


def environment(base: str) -> str:
    if base not in _HOSTS:
        return "custom"
    return "demo" if "demo" in _HOSTS[base] else "production"


def depth_connection(api: Kalshi, *, max_queue: int = 16):
    """Open an authenticated market-data socket on the selected official endpoint.

    max_queue bounds the messages buffered in memory before the socket stops reading.
    """
    if api.base not in _HOSTS:
        raise ValueError("Kalshi streaming requires an official production or demo API endpoint")
    signer = Kalshi(authenticated=True)
    try:
        headers = signer.headers("GET", _PATH)
    finally:
        signer.http.close()
    if not headers:
        raise ValueError("Kalshi streaming requires credentials for the public depth subscription")
    return connect(f"wss://{_HOSTS[api.base]}{_PATH}", additional_headers=headers, max_size=2**24,
                   max_queue=max_queue)


def record_depth(api: Kalshi, ticker: str, tape: Tape, interval: float,
                 samples: int | None, stop: float | None) -> None:
    """Capture a single uninterrupted subscription until the checkpoint count or exclusive UTC stop."""
    if api.base not in _HOSTS:
        raise ValueError("Kalshi streaming requires an official production or demo API endpoint")
    event, series = event_details(api, ticker)
    tickers = sorted(m["ticker"] for m in event["markets"])
    depth = KalshiDepth(tickers)
    last = wall = 0.0

    def timestamp() -> float:
        nonlocal last, wall
        now = time.time()
        if now < wall:
            raise ValueError("Kalshi capture clock moved backwards")
        wall = now
        last = max(now, math.nextafter(last, math.inf))
        return last

    def remaining() -> float:
        return math.inf if stop is None else stop - time.time()

    if remaining() <= 0:
        raise TimeoutError("stop before subscription")
    with depth_connection(api) as socket, ThreadPoolExecutor(1) as worker:
        request_ms = time.time() * 1000
        socket.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {
            "channels": ["orderbook_delta"], "market_tickers": tickers}}))
        deadline = time.monotonic() + 30
        while not depth.ready:
            wait = min(deadline - time.monotonic(), remaining())
            if wait <= 0:
                raise TimeoutError("incomplete Kalshi depth subscription")
            raw = socket.recv(timeout=wait)
            read_ms = time.time() * 1000
            frame = _public_frame(json.loads(raw))
            if frame["type"] == "orderbook_snapshot" and frame.get("sending_ts_ms") is not None:
                tape.opening_clock(request_ms, frame["sending_ts_ms"], read_ms)
            depth.apply(frame)
        if not tape.meta["clock"]:
            log.warning("event=%s missing opening clock evidence, diagnostic capture only", ticker)
        else:
            log.info("event=%s clock=%s", ticker, tape.meta["clock"])

        count = frames = 0
        min_lag = max_lag = None
        while True:
            at = timestamp()
            if stop is not None and at >= stop:
                if not count:
                    raise TimeoutError("stop before opening checkpoint")
                return
            deadline = time.monotonic() + interval
            tape.write(depth.poll(event, series, at))
            count += 1
            log.info("event=%s checkpoint=%d seq=%s frames=%d min_read_minus_send_ms=%s max_read_minus_send_ms=%s",
                     ticker, count, depth.seq, frames, min_lag, max_lag)
            if count == samples:
                return
            pending = None
            while pending is None or not pending.done():
                left = remaining()
                if left <= 0:
                    return
                wait = deadline - time.monotonic()
                if wait <= 0 and pending is None:
                    pending = worker.submit(event_details, api, ticker)
                try:
                    raw = socket.recv(timeout=min(left, wait if pending is None else 0.01))
                except TimeoutError:
                    if remaining() <= 0:
                        return
                    if pending is None:
                        pending = worker.submit(event_details, api, ticker)
                    continue
                at = timestamp()
                if stop is not None and at >= stop:
                    return
                frame = _public_frame(json.loads(raw))
                depth.apply(frame)
                tape.write({"v": 1, "at": at, "frame": frame})
                frames += 1
                if frame.get("sending_ts_ms") is not None:
                    lag = at * 1000 - frame["sending_ts_ms"]
                    min_lag = lag if min_lag is None else min(min_lag, lag)
                    max_lag = lag if max_lag is None else max(max_lag, lag)
            event, series = pending.result()
            if sorted(m["ticker"] for m in event["markets"]) != tickers:
                raise ValueError("Kalshi event membership changed during capture")
