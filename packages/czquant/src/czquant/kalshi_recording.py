"""Public event recording for the Kalshi market monitor."""

from __future__ import annotations

import logging
import time
from pathlib import Path

import httpx
from websockets.exceptions import ConnectionClosed

from .kalshi import Kalshi
from .kalshi_market import KalshiMarket, SequenceGap, window
from .kalshi_stream import environment, record_depth
from .kalshi_tape import Tape

log = logging.getLogger(__name__)


def _poll(market: KalshiMarket, tape: Tape, interval: float, samples: int | None) -> None:
    count = 0
    while True:
        before = time.monotonic()
        if not market.advance():
            if not count:
                raise TimeoutError("stop before opening checkpoint")
            return
        tape.write(market.observation())
        count += 1
        log.info("event=%s checkpoint=%d at=%s", market.event["event_ticker"], count, market.now())
        if count == samples:
            return
        delay = before + interval - time.monotonic()
        if market.stop is not None:
            delay = min(delay, market.stop - time.time())
        time.sleep(max(0, delay))


def record(path: Path, event: str, *, websocket: bool, interval: float, samples: int | None,
           start: str | None, stop: str | None, clock: dict[str, float], retries: int,
           chunk_seconds: float, min_free_bytes: int, max_bytes: int) -> None:
    """Capture one fixed event. Each retry starts a new independent recording after a gap."""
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
            with Tape(output, event=event, environment=environment(api.base),
                      policy="websocket" if websocket else "rest", clock=clock, chunk_seconds=chunk_seconds,
                      min_free_bytes=min_free_bytes, max_bytes=max_bytes) as tape:
                log.info("event=%s session=%s attempt=%d", event, output, attempt + 1)
                if websocket:
                    record_depth(api, event, tape, interval, samples, last)
                else:
                    _poll(KalshiMarket.current(event, api=api, stop=stop), tape, interval, samples)
            log.info("sealed %s", output)
            return
        except (SequenceGap, ConnectionClosed, ConnectionError, TimeoutError, httpx.TransportError) as exc:
            delay = 2 ** min(attempt, 6)
            if attempt >= retries or (last is not None and time.time() + delay >= last):
                raise
            log.warning("event=%s gap=%s reconnect_in_seconds=%d", event, type(exc).__name__, delay)
        finally:
            api.http.close()
        time.sleep(delay)
