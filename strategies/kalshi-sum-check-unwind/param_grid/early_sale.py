"""Would selling a complete basket before its event pays have earned more than holding it?

    python -m param_grid early_sale --db history.sqlite3 --gaps gaps-safe.pkl --sizes sizes.json --out early-sale.json

Baskets come from the gaps `history_gaps` found, at the live settings. After a purchase every hour's
closing quotes are checked, and the basket is sold at the first one where

    what the legs sell for, after fees  >=  payout / (1 + hurdle) ^ (days left / 365)

so a hurdle of 0 sells only above the payout, and 35% also sells when the cash would grow faster elsewhere.
A leg nobody bids for is kept and counted as worth nothing. A sale must also be possible at the previous
hour's close. Quotes have no sizes: every sale is assumed to fill whole, which flatters selling.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from paper_ws import settle_estimate

from param_grid import catalog, rank
from param_grid.history_fetch import Candle, Db, say
from param_grid.history_gaps import Gap, Look
from param_grid.history_trial import buy, drawn, simulate, timeline
from param_grid.priority import lower
from param_grid.tape_filter import unpickle

Row = dict[str, Any]
LIVE: Row = {"min_apr": 0.35, "reserve_frac": 0.5, "reserve_min_apr": 1.0, "reserve_max_days": 30.0, "max_event_frac": 0.5, "min_net": 0.05}
HURDLES = (0.0, 0.05, 0.35, 0.5, 1.0)
TICKS = (0.0, 0.001, 0.01)  # dollars given up on every leg sold: quotes show no sizes
WORTH = 0.7  # quotes below this share of the payout are not kept: no hurdle up to 100% sells there


@dataclass(slots=True)
class Chance:
    """One hour's close while a basket could be held."""
    at: int
    days: float                 # until the payout expected at the time
    prices: tuple[float, ...]   # what each leg that can be sold fetches per contract
    paid: float                 # dollars per set already paid by settled legs


Path_ = list[Chance]


def chances(e: Row, legs: tuple[str, ...], side: str, pays: int, hours: dict[str, list[Candle]], since: float, until: float) -> Path_:
    """Every hour's close after `since` at which the basket's quotes changed, and the hour after it."""
    markets = [m for m in e["markets"] if m["ticker"] in legs]
    rows = {t: {c[0]: c for c in hours.get(t, [])} for t in legs}
    moved = {at for r in rows.values() for at in r}
    last: dict[str, tuple[float, float]] = {}
    out: Path_ = []
    settles, turn = None, -math.inf
    status: dict[str, str | None] = {}
    times = sorted({x for m in markets for x in catalog.changes(m)})
    for at in sorted(moved | {at + 3600 for at in moved}):
        for t, r in rows.items():
            if (c := r.get(at)) is not None:
                last[t] = c[2], c[4]
        if not since < at <= until:
            continue
        if at >= turn:
            status = {m["ticker"]: catalog.status_at(m, at) for m in markets}
            turn = min((x for x in times if x > at), default=math.inf)
            settles = None
        open_ = [m for m in markets if status[m["ticker"]] == "active"]
        if not open_:
            break
        if settles is None or settles <= at:
            settles = settle_estimate(open_, at)[0]
            if settles is None:
                continue
        quotes = [last[m["ticker"]] for m in open_ if m["ticker"] in last]
        now = tuple(p for bid, ask in quotes if 0 < (p := bid if side == "long" else round(1 - ask, 6)) < 1)
        paid = 0.0
        for m in markets:
            if status[m["ticker"]] == "finalized":
                v = float(m["settlement_value_dollars"])
                paid += v if side == "long" else 1 - v
        if sum(now) + paid >= WORTH * pays:
            out.append(Chance(at, max((settles - at) / 86400, 0.0), now, paid))
    return out


def proceeds(prices: tuple[float, ...], fee: float, sets: int) -> float:
    """Dollars from selling `sets` of each leg, each leg's fee rounded up to the cent."""
    return sum(sets * p - math.ceil(round(fee * p * (1 - p) * sets * 100, 6)) / 100 for p in prices)


def sale(path: Path_, at: int, pays: int, fee: float, sets: int, hurdle: float, tick: float = 0.0) -> tuple[int, float] | None:
    """The first sale after `at` the rule allows: its time and the basket's total dollars back, or None to hold.

    `tick` dollars are given up on every leg."""
    before = -1
    for c in path:
        if c.at <= at:
            continue
        prices = tuple(p - tick for p in c.prices if p > tick)
        back = proceeds(prices, fee, sets) + c.paid * sets
        if back >= pays * sets / (1 + hurdle) ** (c.days / 365) - 1e-9:
            if before == c.at - 3600:
                return c.at, back
            before = c.at
    return None


def first_purchases(gaps: list[Gap], start: float, stop: float, sets: int, capital: float) -> list[tuple[Gap, Look, int, float]]:
    """(gap, look, sets, cost) of the first basket of each event and side at the live settings."""
    seen: set[tuple[str, str]] = set()
    out = []
    for _, offered in timeline(gaps, start, stop):
        for g, look in offered:
            key = g.event, look.side
            if key not in seen and (q := buy(look, g.fee, sets, capital * LIVE["max_event_frac"], LIVE)):
                seen.add(key)
                out.append((g, look, q[2], q[1]))
    return out


def each_basket(bought: list[tuple[Gap, Look, int, float]], paths: dict[tuple[str, int], Path_], hurdle: float, tick: float = 0.0) -> Row:
    """What the rule would have done to each basket, against holding it."""
    sold, extra, freed, by_length = 0, 0.0, [], defaultdict(lambda: [0, 0])
    for g, look, k, _ in bought:
        length = "under 7 days" if look.days < 7 else "7 to 30 days" if look.days < 30 else "over 30 days"
        by_length[length][1] += 1
        s = sale(paths.get((g.event, g.number), []), look.at, look.pays, g.fee, k, hurdle, tick)
        if s is None:
            continue
        ends = g.settled or look.at + look.days * 86400
        sold += 1
        by_length[length][0] += 1
        extra += s[1] - look.pays * k
        freed.append((ends - s[0]) / 86400)
    return {"hurdle": hurdle, "baskets": len(bought), "sold": sold, "extra": round(extra, 2),
            "median_days_freed": round(statistics.median(freed), 1) if freed else None, "sold_of": {k: tuple(v) for k, v in sorted(by_length.items())}}


def pool(gaps: list[Gap], paths: dict[tuple[str, int], Path_], start: float, stop: float, capital: float, sizes: list[int], draws: int,
         hurdle: float | None, tick: float = 0.0) -> Row:
    """The live settings on one cash pool, averaged over size draws; `hurdle` None holds everything."""
    minutes = timeline(gaps, start, stop)

    def leave(g: Gap, look: Look, k: int) -> tuple[int, float] | None:
        return None if hurdle is None else sale(paths.get((g.event, g.number), []), look.at, look.pays, g.fee, k, hurdle, tick=tick)

    runs = [simulate(minutes, start, stop, capital, LIVE, drawn(sizes, seed), leave) for seed in range(draws)]
    scores = [rank.score(r) for r in runs]
    return {"hurdle": hurdle, "apr": statistics.fmean(s["apr"] for s in scores), "earned": statistics.fmean(s["earned"] for s in scores),
            "baskets": statistics.fmean(s["baskets"] for s in scores), "sold": statistics.fmean(sum(t["sold"] for t in r["trades"]) for r in runs),
            "aprs": [s["apr"] for s in scores]}


def study(db: Db, known: Row, sizes: list[int], draws: int, capital: float, periods: dict[str, tuple[float, float]], progress: Callable[[str], None] = say) -> Row:
    gaps = [g for g in known["gaps"] if g.safe]
    wanted = {(g.event, g.number): (g, look) for _, offered in timeline(gaps, known["start"], known["stop"])
              for g, look in reversed(offered) if buy(look, g.fee, 100, capital, LIVE)}
    paths: dict[tuple[str, int], Path_] = {}
    shared: dict[tuple[str, str, tuple[str, ...]], Path_] = {}
    for (event, number), (g, look) in wanted.items():
        key = event, look.side, g.legs
        if key not in shared:
            e = db.event(event)
            if e is None:
                raise ValueError(f"{event} is not in the download")
            shared[key] = chances(e, g.legs, look.side, look.pays, {t: db.hourly(t) for t in g.legs}, known["start"], known["stop"])
        paths[event, number] = shared[key]
    progress(f"{len(wanted)} gaps the live settings could buy, in {len({k[0] for k in wanted})} events")
    out: Row = {}
    for name, (start, stop) in periods.items():
        bought = first_purchases(gaps, start, stop, 20, capital)
        out[name] = {}
        for tick in TICKS:
            pools = [pool(gaps, paths, start, stop, capital, sizes, draws, h, tick) for h in (None, *HURDLES)]
            hold = pools[0]["aprs"]
            for p in pools:
                p["better_draws"] = sum(a > b + 1e-12 for a, b in zip(p["aprs"], hold, strict=True))
                p["worse_draws"] = sum(a < b - 1e-12 for a, b in zip(p.pop("aprs"), hold, strict=True))
            out[name][f"{tick:g} worse"] = {"each": [each_basket(bought, paths, h, tick) for h in HURDLES], "pool": pools}
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", type=Path, required=True)
    p.add_argument("--gaps", type=Path, required=True)
    p.add_argument("--sizes", type=Path, required=True, help="JSON list of sizes to draw from")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--draws", type=int, default=30)
    p.add_argument("--capital", type=float, default=100)
    p.add_argument("--split", default="2026-11-01", help="UTC date between the two periods")
    a = p.parse_args()
    lower()
    known = unpickle(a.gaps)
    split = datetime.fromisoformat(a.split).replace(tzinfo=UTC).timestamp()
    found = study(Db(a.db), known, json.loads(a.sizes.read_text()), a.draws, a.capital, {"before": (known["start"], split), "after": (split, known["stop"])})
    a.out.write_text(json.dumps(found, indent=1))
    for name, ticks in found.items():
        for tick, parts in ticks.items():
            for part, rows in parts.items():
                print(name, tick, part)
                for row in rows:
                    print("  ", row)
