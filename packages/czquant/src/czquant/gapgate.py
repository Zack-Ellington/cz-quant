"""Shared entry gates for prediction-market arbitrage: trade only gaps likely to last.

Our own code reaches the venue in a few milliseconds; misses come from racing gaps that
vanish before the orders land. On Kalshi streamed books (Dec 16-18, 238 gaps) a gap just
seen survived another 150 ms 32% of the time; one already 50 ms old survived 83% of the
time. So three checks, usable by any strategy that records gap lifetimes:

  age        wait until the gap has existed `min_age` seconds before ordering
  freshness  every leg's price must be recent (exchange timestamp or feed lag)
  survival   P(gap still open `horizon` later | it reached `min_age`), per series,
             from our own recorded lifetimes, shrunk toward the all-series rate when a
             series has few samples; the trade must pay after expected miss losses:
                 p * net  -  (1 - p) * miss_loss_frac * capital  >=  0
             Given the gap's age, the rate is that of gaps which lived that long: older
             gaps last better (Dec 15 to Jan 1, 641 gaps: 84% at 50 ms, 97% at 0.5 s, 99% at 10 s)

The table is built from `opportunity_closed` observations (fields: event, seconds,
traded). Gaps we traded are left out: our own fills end them early.
"""
from __future__ import annotations

import json
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass, field

# Ages (seconds) above min_age at which the table also counts survival.
AGES = (0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0)


def series_of(event: str) -> str:
    """Kalshi event tickers start with their series: KXATPMATCH-26DEC16PIGBOU -> KXATPMATCH."""
    return event.split("-", 1)[0]


def survival(lifetimes: Iterable[float], min_age: float, horizon: float) -> tuple[int, int]:
    """(gaps that reached min_age, of those the ones still open at min_age + horizon)."""
    reached = [s for s in lifetimes if s >= min_age]
    return len(reached), sum(s >= min_age + horizon for s in reached)


def build_table(records: Iterable[dict], min_age: float, horizon: float) -> dict:
    by_series: dict[str, list[float]] = {}
    for r in records:
        if r.get("traded") or r.get("seconds") is None or not r.get("event"):
            continue
        by_series.setdefault(series_of(r["event"]), []).append(float(r["seconds"]))
    everything = [s for v in by_series.values() for s in v]
    n, k = survival(everything, min_age, horizon)
    table = {"built_at": time.time(), "min_age": min_age, "horizon": horizon,
             "all": {"gaps": len(everything), "reached": n, "survived": k}, "series": {}}
    for s, v in sorted(by_series.items()):
        n, k = survival(v, min_age, horizon)
        table["series"][s] = {"gaps": len(v), "reached": n, "survived": k}
    table["ages"] = []
    for age in (a for a in AGES if a > min_age):
        n, k = survival(everything, age, horizon)
        row: dict = {"age": age, "all": {"reached": n, "survived": k}, "series": {}}
        for s, v in sorted(by_series.items()):
            n, k = survival(v, age, horizon)
            if n:
                row["series"][s] = {"reached": n, "survived": k}
        table["ages"].append(row)
    return table


@dataclass
class SurvivalTable:
    data: dict = field(default_factory=dict)
    prior_weight: float = 10.0  # a series needs ~10 aged gaps before its own rate dominates
    path: str | None = None
    mtime: float = 0.0

    @classmethod
    def load(cls, path: str | None, prior_weight: float = 10.0) -> SurvivalTable:
        t = cls(prior_weight=prior_weight, path=path)
        t.reload()
        return t

    def reload(self) -> bool:
        """Re-read the file if it changed. True if new data was loaded."""
        if not self.path or not os.path.exists(self.path):
            return False
        m = os.path.getmtime(self.path)
        if m == self.mtime:
            return False
        with open(self.path) as f:
            self.data = json.load(f)
        self.mtime = m
        return True

    def p(self, series: str, age: float | None = None) -> tuple[float | None, int]:
        """Shrunk survival rate for a series and its own sample count; None with no table.

        With `age`, the rate of gaps that reached the highest counted age not above it. Each
        age's all-series rate is shrunk toward the one below, so a few old gaps cannot swing it.
        Without `age`, or with a table that has no ages, every gap gets the rate at min_age."""
        if not self.data:
            return None, 0
        a = self.data["all"]
        if not a["reached"]:
            return None, 0
        p0 = a["survived"] / a["reached"]
        rows = self.data["series"]
        for row in self.data.get("ages", []) if age is not None else []:
            if row["age"] > age or not row["all"]["reached"]:
                break
            p0 = (row["all"]["survived"] + self.prior_weight * p0) / (row["all"]["reached"] + self.prior_weight)
            rows = row["series"]
        s = rows.get(series, {"reached": 0, "survived": 0})
        return (s["survived"] + self.prior_weight * p0) / (s["reached"] + self.prior_weight), s["reached"]


def expected_value(p: float, net: float, capital: float, miss_loss_frac: float) -> float:
    return p * net - (1 - p) * miss_loss_frac * capital


@dataclass
class GateConfig:
    min_age: float = 0.05
    max_feed_lag: float = 0.5
    min_survival: float = 0.0  # floor on p, besides the expected-value test
    miss_loss_frac: float = 0.01  # loss on a missed basket, as a share of its capital


def check(cfg: GateConfig, age: float, feed_lag: float | None, net: float, capital: float,
          p: float | None) -> tuple[str | None, float]:
    """None when the trade may go, else the reason; also the seconds to wait for age."""
    if feed_lag is not None and feed_lag > cfg.max_feed_lag:
        return "stale_prices", 0.0
    if age < cfg.min_age:
        return "too_young", cfg.min_age - age
    if p is not None:
        if p < cfg.min_survival:
            return "low_survival", 0.0
        if expected_value(p, net, capital, cfg.miss_loss_frac) < 0:
            return "negative_after_misses", 0.0
    return None, 0.0
