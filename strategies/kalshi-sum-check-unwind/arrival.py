"""Execution-only depth for the Kalshi paper broker at simulated order arrival."""

from __future__ import annotations

import math
from pathlib import Path

from czquant.kalshi_market import KalshiDepth, KalshiMarket
from czquant.kalshi_tape import read_rows


def _finite(value, field: str) -> float:
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError(f"expected a finite {field} on the WebSocket recording")
    return float(value)


class ArrivalBooks:
    """Stream a second cursor in exchange order. Keep all strategy reads on the receipt cursor."""

    def __init__(self, source: KalshiMarket, path: Path, clock: dict):
        self.source = source
        self.offset_ms = _finite(clock.get("offset_ms"), "measured clock offset")
        self.uncertainty_ms = _finite(clock.get("uncertainty_ms"), "clock uncertainty")
        if self.uncertainty_ms < 0:
            raise ValueError("negative clock uncertainty")
        self._updates = self._frames(path)
        self._pending = next(self._updates, None)
        self._execution: dict = {}
        self._last_exchange = 0.0

    def _local_time(self, stamp, received: float) -> float:
        at = (_finite(stamp, "exchange timestamp") + self.offset_ms) / 1000
        if at > received + self.uncertainty_ms / 1000:
            raise ValueError("exchange timestamp after local receipt, check clock calibration")
        return at

    def _frames(self, path: Path):
        records = read_rows(path)
        first = next(records)
        self.depth = KalshiDepth.restore(first)
        if self.depth.sent_ms is not None:
            self._local_time(self.depth.sent_ms, first["at"])
        previous = 0.0
        for row in records:
            if "frame" not in row:
                checkpoint = KalshiDepth.restore(row)
                if (self.depth.seq, self.depth.books) != (checkpoint.seq, checkpoint.books):
                    raise ValueError("venue depth differs from checkpoint")
                continue
            frame = row["frame"]
            if frame["type"] in ("subscribed", "ok"):
                self.depth.apply(frame)
                continue
            at = self._local_time(frame["msg"].get("ts_ms"), row["at"])
            if at < previous:
                raise ValueError("exchange updates out of time order")
            if "sending_ts_ms" in frame:
                sent = self._local_time(frame["sending_ts_ms"], row["at"])
                if sent < at:
                    raise ValueError("exchange send precedes the depth change")
            previous = at
            yield at, frame

    def validate_remaining(self):
        """Verify the remaining exchange clock and sequence before certifying the run."""
        while self._pending is not None:
            self.depth.apply(self._pending[1])
            self._pending = next(self._updates, None)

    def observe(self):
        """Refresh the causal freshness watermark using only locally received messages."""
        row = self.source.observation()
        header = row["stream"]
        stamp = header.get("ts_ms")
        if stamp is None and not self._last_exchange:
            stamp = header.get("sent_ms")
        if stamp is not None:
            self._last_exchange = max(self._last_exchange, self._local_time(stamp, row["at"]))

    def lag(self) -> float:
        """Return the conservative elapsed seconds since the most recent known change."""
        return self.source.now() - self._last_exchange + self.uncertainty_ms / 1000

    def arrive(self):
        """Advance the broker's books only when exchange ordering against arrival is unambiguous."""
        arrival = self.source.now()
        margin = (self.uncertainty_ms + 1) / 1000
        while self._pending is not None:
            at, frame = self._pending
            if at > arrival + margin:
                break
            if at >= arrival - margin:
                raise ValueError("order arrival overlaps the uncertainty of a depth update")
            self.depth.apply(frame)
            self._pending = next(self._updates, None)
        if self._pending is None:
            raise EOFError("exchange depth does not cover order arrival")
        event = {**self.source.event, "markets": [self.source.market(t) for t in self.source.tickers]}
        self._execution = self.depth.poll(event, self.source.series, arrival)["markets"]

    def book(self, ticker: str) -> dict:
        return self._execution[ticker]["book"]

    def market(self, ticker: str) -> dict:
        return self.source.market(ticker)
