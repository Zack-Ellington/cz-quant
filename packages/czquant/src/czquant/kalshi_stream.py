"""Public Kalshi depth capture on one authenticated, sequence-checked subscription."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TextIO

from websockets.sync.client import connect

from .kalshi import Kalshi
from .kalshi_market import KalshiDepth, KalshiMarket, event_details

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


def _public_frame(raw: str | bytes) -> dict[str, Any]:
    data = json.loads(raw)
    if data["type"] not in ("subscribed", "ok", "orderbook_snapshot", "orderbook_delta"):
        raise ValueError("Kalshi depth subscription failed or returned an unexpected message")
    frame = {k: data[k] for k in ("type", "id", "sid", "seq", "sending_ts_ms") if k in data}
    frame["msg"] = {k: v for k, v in data.get("msg", {}).items() if k in _PUBLIC}
    if frame["msg"].get("channel", "orderbook_delta") != "orderbook_delta":
        raise ValueError("unexpected Kalshi subscription")
    return frame


def record_depth(api: Kalshi, ticker: str, stream: TextIO, interval: float,
                 samples: int | None) -> Iterator[KalshiMarket]:
    """Write ordered snapshots and deltas. Yield full observations for independent monitoring."""
    last = 0.0

    def timestamp() -> float:
        nonlocal last
        last = max(time.time(), math.nextafter(last, math.inf))
        return last

    try:
        if api.base not in _HOSTS:
            raise ValueError("Kalshi streaming requires an official production or demo API endpoint")
        event, series = event_details(api, ticker)
        tickers = sorted(m["ticker"] for m in event["markets"])
        depth = KalshiDepth(tickers)
        signer = Kalshi(authenticated=True)
        try:
            headers = signer.headers("GET", _PATH)
        finally:
            signer.http.close()
        if not headers:
            raise ValueError("Kalshi streaming requires credentials for the public depth subscription")
        url = f"wss://{_HOSTS[api.base]}{_PATH}"
        with connect(url, additional_headers=headers, max_size=2**24) as socket, ThreadPoolExecutor(1) as worker:
            socket.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {
                "channels": ["orderbook_delta"], "market_tickers": tickers}}))
            deadline = time.monotonic() + 30
            while not depth.ready:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("incomplete Kalshi depth subscription")
                depth.apply(_public_frame(socket.recv(timeout=remaining)))

            count = 0
            while True:
                deadline = time.monotonic() + interval
                market = KalshiMarket.from_poll(depth.poll(event, series, timestamp()))
                market.write(stream)
                yield market
                count += 1
                if count == samples:
                    return
                pending = None
                while pending is None or not pending.done():
                    wait = deadline - time.monotonic()
                    if wait <= 0 and pending is None:
                        pending = worker.submit(event_details, api, ticker)
                    try:
                        raw = socket.recv(timeout=wait if pending is None else 0.01)
                    except TimeoutError:
                        if pending is None:
                            pending = worker.submit(event_details, api, ticker)
                        continue
                    at = timestamp()
                    frame = _public_frame(raw)
                    depth.apply(frame)
                    row = {"v": 1, "at": at, "frame": frame}
                    print(json.dumps(row, allow_nan=False, separators=(",", ":")), file=stream, flush=True)
                event, series = pending.result()
                if sorted(m["ticker"] for m in event["markets"]) != tickers:
                    raise ValueError("Kalshi event membership changed during capture")
    except Exception as exc:
        print(json.dumps({"v": 1, "at": timestamp(), "error": type(exc).__name__}), file=stream, flush=True)
        raise
