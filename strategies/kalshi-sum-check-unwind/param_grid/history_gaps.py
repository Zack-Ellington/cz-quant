"""Gaps visible at one-minute closes, from the quotes `history_fetch` stored.

    python -m param_grid history_gaps --db history.sqlite3 --out gaps.pkl

The strategy's own membership, coverage, date and fee rules decide what counts; the settings of the
grid are applied later, by `history_trial`. Quotes are carried forward: Kalshi writes a candle only
when something changed. Sizes are not in the data, so a gap says nothing about how much was on offer.
"""

from __future__ import annotations

import argparse
import math
import pickle
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from classifier import CANDIDATE_REASON, EXHAUSTIVE, classify
from paper_ws import Config, settle_estimate, settled_no

from param_grid import catalog
from param_grid.coverage import listed
from param_grid.history_fetch import Candle, Db, in_scope, possible_hours, say, sports
from param_grid.priority import lower

Row = dict[str, Any]
REJOIN = 300      # a gap gone for longer than this is a new one: the strategy's refill time
MIN_DAYS = 1 / 24
MIDS = 1 - Config.unknown_mid_gap  # the coverage check: the mids must sum to at least this


@dataclass(slots=True)
class Look:
    """What one minute's close offered."""
    at: int
    side: str
    prices: tuple[float, ...]  # paid per contract on each leg
    pays: int                  # dollars one set returns
    days: float


@dataclass
class Gap:
    event: str
    number: int
    fee: float
    looks: list[Look] = field(default_factory=list)
    paid: dict[str, float] = field(default_factory=dict)  # what the legs finally paid, once all have settled
    settled: float | None = None
    legs: tuple[str, ...] = ()
    safe: bool = False  # NO on every leg, or YES where a listed outcome must win; otherwise every leg can lose

    def value(self, side: str) -> float | None:
        """What one set finally returned, or None if it is not settled."""
        if self.settled is None:
            return None
        won = sum(self.paid.values())
        return won if side == "long" else len(self.legs) - won


def members(e: Row, at: float) -> tuple[list[Row], bool, bool, bool]:
    """The active legs, whether the strategy would enter them, and whether its strikes are numeric, and whether a listed one must win."""
    now = catalog.as_of(e, at)
    if now is None:
        return [], False, False, False
    legs = [m for m in now["markets"] if m["status"] == "active"]
    if len(legs) < 2 or not all(m["status"] == "active" or settled_no(m) for m in now["markets"]):
        return legs, False, False, False
    cls, why = classify(now, datetime.fromtimestamp(at, UTC))
    numeric = why.startswith("numeric") and cls == EXHAUSTIVE
    return legs, cls in Config.classes and why != CANDIDATE_REASON, why.startswith("numeric"), listed(now, numeric=numeric)


def offers(quotes: list[tuple[float, float]], fee: float) -> Iterable[tuple[str, tuple[float, ...], int]]:
    """Baskets whose best prices and unrounded fees leave a gain, from each leg's (bid, ask)."""
    n = len(quotes)
    for side, prices, pays in (("long", tuple(a for _, a in quotes), 1), ("short", tuple(round(1 - b, 6) for b, _ in quotes), n - 1)):
        if all(0 < p < 1 for p in prices) and sum(prices) + fee * sum(p * (1 - p) for p in prices) < pays - 1e-9:
            yield side, prices, pays


def find(e: Row, multiplier: float, hours: dict[str, list[Candle]], minutes: dict[str, list[Candle]],
         since: float, until: float) -> list[Gap]:
    ends = possible_hours(e, hours, 0.07 * multiplier, since, until)
    if not ends:
        return []
    fee = 0.07 * multiplier
    markets = {m["ticker"]: m for m in e["markets"]}
    fine = {t: {c[0]: c for c in rows} for t, rows in minutes.items()}
    coarse = {t: {c[0]: c for c in rows} for t, rows in hours.items()}
    first = min((h for rows in coarse.values() for h in rows), default=ends[0])
    last: dict[str, tuple[float, float]] = {}
    out: list[Gap] = []
    now: dict[str, Gap] = {}
    count, turn, checked = 0, -math.inf, first
    legs: list[Row] = []
    basket = numeric = covered = False
    for end in ends:
        for h in range(checked, end - 3600 + 1, 3600):  # carry the quotes up to where the minutes begin
            for t, rows in coarse.items():
                if h in rows:
                    last[t] = rows[h][2], rows[h][4]
        checked = end
        for at in range(end - 3540, end + 1, 60):
            for t, rows in fine.items():
                if at in rows:
                    last[t] = rows[at][2], rows[at][4]
            if not since <= at <= until:
                continue
            if at >= turn:
                legs, basket, numeric, covered = members(e, at)
                turn = min((x for m in e["markets"] for x in catalog.changes(m) if x > at), default=math.inf)
            if not basket or any(m["ticker"] not in last for m in legs):
                continue
            quotes = [last[m["ticker"]] for m in legs]
            if not numeric and sum(b + a for b, a in quotes) / 2 < MIDS:
                continue
            for side, prices, pays in offers(quotes, fee):
                settles = settle_estimate(legs, at)[0]
                if settles is None or settles <= at:
                    continue
                gap = now.get(side)
                names = tuple(m["ticker"] for m in legs)
                if gap is None or at - gap.looks[-1].at > REJOIN + 60 or gap.legs != names:
                    count += 1
                    gap = now[side] = Gap(e["event_ticker"], count, fee, legs=names, safe=side == "short" or covered)
                    final = {t: markets[t].get("settlement_value_dollars") for t in names}
                    times = [catalog.epoch(markets[t].get("settlement_ts")) for t in names]
                    if all(v is not None for v in final.values()) and all(times):
                        gap.paid = {t: float(v) for t, v in final.items() if v is not None}
                        gap.settled = max(x for x in times if x)
                    out.append(gap)
                gap.looks.append(Look(at, side, prices, pays, max((settles - at) / 86400, MIN_DAYS)))
    return out


def collect(db: Db) -> Row:
    dates, series = db.fact("dates"), db.fact("series")
    since, until = dates[0], dates[1]
    everything = bool(db.fact("complete"))  # half an event's minutes would show gaps that were not there
    gaps: list[Gap] = []
    seen = 0
    for e in db.events():
        if not in_scope(e, since) or (sports(e) and not everything):
            continue
        seen += 1
        names = [m["ticker"] for m in e["markets"]]
        minutes = {t: rows for t in names if (rows := db.minutely(t))}
        if minutes:
            multiplier = float((series.get(e["series_ticker"]) or {}).get("fee_multiplier", 1))
            gaps += find(e, multiplier, {t: db.hourly(t) for t in names}, minutes, since, until)
    return {"start": since, "stop": until, "events": seen, "gaps": gaps}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    lower()
    db = Db(a.db)
    if not db.fact("complete"):
        if not db.fact("complete without sports"):
            raise SystemExit("the download is not far enough: only half of some events' prices are here")
        say("sports are still downloading and are left out")
    found = collect(db)
    with a.out.open("wb") as f:
        pickle.dump(found, f, protocol=5)
    say(f"{len(found['gaps'])} gaps in {len({g.event for g in found['gaps']})} of {found['events']} events -> {a.out}")
