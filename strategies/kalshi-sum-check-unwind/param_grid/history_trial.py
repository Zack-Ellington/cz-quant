"""The parameter grid on snapshot gaps, with assumed sizes.

    python -m param_grid history_trial --gaps gaps.pkl --out results.jsonl --size 20 [--from 2026-07-01 --to 2026-11-01]
    python -m param_grid history_trial --gaps gaps.pkl --out results.jsonl --sizes sizes.json --draws 50

A gap is bought at the first minute's close at which it had also stood a minute earlier, for as many
sets as pay the most under the strategy's cash, reserve, share-per-event, return and profit rules, up
to the size assumed for that gap. `--sizes` draws each gap's size from a list measured on full
recordings, zeros included: some snapshot gaps are only a hundredth of a contract.

Cash comes back when the event really paid, with what it really paid: nothing, if the winner was never listed.
Every order fills whole.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from functools import lru_cache
from multiprocessing import Pool
from pathlib import Path
from typing import Any

from param_grid import rank
from param_grid.grid import AXES, MIN_NET, combinations
from param_grid.history_gaps import Gap, Look
from param_grid.priority import lower
from param_grid.tape_filter import MAX_APR, RISK_FREE, unpickle

Row = dict[str, Any]
Timeline = list[tuple[int, list[tuple[Gap, Look]]]]
MOST = 100  # sets: the largest size measured
LOOSEST: Row = {"min_net": min(MIN_NET), "min_apr": None}


@lru_cache(None)
def ladder(prices: tuple[float, ...], pays: int, fee: float) -> tuple[tuple[float, float, int], ...]:
    """(profit, cost, sets) for 1 to MOST sets, each leg's fee rounded up to the cent."""
    out = []
    for k in range(1, MOST + 1):
        cost = k * sum(prices) + sum(math.ceil(round(fee * p * (1 - p) * k * 100, 6)) / 100 for p in prices)
        out.append((pays * k - cost, cost, k))
    return tuple(out)


def timeline(gaps: list[Gap], start: float, stop: float) -> Timeline:
    """Minutes at which a gap had also stood at the previous close and some setting could buy it, with that minute's prices."""
    by: dict[int, list[tuple[Gap, Look]]] = defaultdict(list)
    for g in gaps:
        for before, now in zip(g.looks, g.looks[1:], strict=False):
            if now.at - before.at == 60 and start <= now.at <= stop and buy(now, g.fee, MOST, math.inf, LOOSEST):
                by[now.at].append((g, now))
    return sorted(by.items(), key=lambda x: x[0])


def buy(look: Look, fee: float, size: int, cash: float, s: Row) -> tuple[float, float, int, float] | None:
    best = None
    hurdle = (1 + RISK_FREE) ** (look.days / 365) - 1
    for net, cost, k in ladder(look.prices, look.pays, fee):
        if k > size or cost > cash + 1e-9:
            break
        if net < s["min_net"] - 1e-9 or net <= cost * hurdle:
            continue
        growth = math.log1p(net / cost) * 365 / look.days
        if growth > math.log1p(MAX_APR):
            continue
        apr = math.expm1(growth)
        if (s["min_apr"] is None or apr >= s["min_apr"]) and (best is None or net > best[0]):
            best = net, cost, k, apr
    return best


def simulate(minutes: Timeline, start: float, stop: float, capital: float, s: Row, size: Callable[[Gap], int],
             leave: Callable[[Gap, Look, int], tuple[int, float] | None] | None = None) -> Row:
    """`leave` may sell a basket before its event pays: the time and the dollars back, or None to hold (`early_sale`)."""
    cash = capital
    held: list[Row] = []
    left: dict[tuple[str, int], int] = {}
    trades: list[Row] = []
    sizes: dict[tuple[str, int], int] = {}
    for at, offered in minutes:
        for h in [h for h in held if h["pays"] <= at]:
            cash += h["back"]
            held.remove(h)
        found = []
        for g, look in offered:
            key = g.event, g.number
            if key not in sizes:
                sizes[key] = min(size(g), MOST)
            n = left.get(key, sizes[key])
            if n > 0 and (q := buy(look, g.fee, n, capital * s["max_event_frac"], s)):
                found.append((-q[3], g.event, g.number, n, g, look))
        for _, event, number, n, g, look in sorted(found, key=lambda x: x[:3]):
            if cash < 1:
                break
            room = min(cash, capital * s["max_event_frac"] - sum(h["cost"] for h in held if h["event"] == event))
            q = buy(look, g.fee, n, room, s) if look.days <= s["reserve_max_days"] else None
            priority = q is not None and q[3] >= s["reserve_min_apr"]
            if not priority:
                kept = max(0.0, capital * s["reserve_frac"] - sum(h["cost"] for h in held if h["priority"]))
                q = buy(look, g.fee, n, min(room, cash - kept), s)
            if q is None:
                continue
            net, cost, k, apr = q
            value, pays = g.value(look.side), at + look.days * 86400
            if value is not None and g.settled is not None:
                net, pays = value * k - cost, g.settled
            sold = leave(g, look, k) if leave else None
            if sold is not None and sold[0] < pays:
                pays, net = sold[0], sold[1] - cost
            else:
                sold = None
            cash -= cost
            left[event, number] = n - k
            t = {"event": event, "side": look.side, "at": at, "pays": max(pays, at + 1), "settled": value is not None, "sets": k,
                 "cost": round(cost, 4), "profit": round(net, 4), "carry": round(net, 4), "apr": apr, "days": look.days, "repairs": 0,
                 "back": cost + net, "priority": priority, "sold": sold is not None}
            held.append(t)
            trades.append(t)
    return {"capital": capital, "settings": s, "start": start, "stop": stop, "trades": trades, "gaps": [], "halts": 0}


def drawn(sizes: list[int], seed: int) -> Callable[[Gap], int]:
    """The same gap gets the same size under every setting of a draw."""
    return lambda g: random.Random(f"{seed} {g.event} {g.number}").choice(sizes)


# ------------------------------------------------------------------ many settings, many draws

_minutes: dict[str, Any] = {}


def _start(path: Path, start: float, stop: float, only_safe: bool) -> None:
    lower()
    _minutes["all"] = timeline([g for g in unpickle(path)["gaps"] if g.safe or not only_safe], start, stop)


def _run(job: tuple[Row, float, float, float, list[int], int]) -> Row:
    """One setting's scores, averaged over the draws."""
    s, start, stop, capital, sizes, draws = job
    scores = []
    for seed in range(draws):
        run = simulate(_minutes["all"], start, stop, capital, s, drawn(sizes, seed))
        scores.append(rank.score(run))
    aprs = sorted(x["apr"] for x in scores)
    keys = ("apr", "without_best_event", "earned", "profit", "mean_deployed", "baskets", "events", "losers")
    return {"settings": s, "capital": capital, **{k: statistics.fmean(x[k] for x in scores) for k in keys},
            "apr_low": aprs[int(0.1 * (len(aprs) - 1))], "apr_high": aprs[int(0.9 * (len(aprs) - 1))]}


def table(rows: list[Row]) -> list[Row]:
    """Order by the APR without the best event, averaged with the neighbouring settings, as `rank` does."""
    for r in rows:
        near = [o["without_best_event"] for o in rows if rank.neighbours(r["settings"], o["settings"], AXES)]
        r["robust"] = sum(near) / len(near)
    return sorted(rows, key=lambda r: (-r["robust"], -r["apr"]))


def run_all(gaps: Path, settings: list[Row], start: float, stop: float, capital: float, sizes: list[int], draws: int, workers: int,
            *, only_safe: bool = False) -> list[Row]:
    jobs = [(s, start, stop, capital, sizes, draws) for s in settings]
    with Pool(workers, _start, (gaps, start, stop, only_safe)) as pool:
        return table(pool.map(_run, jobs, chunksize=4))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--gaps", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    size = p.add_mutually_exclusive_group(required=True)
    size.add_argument("--size", type=int)
    size.add_argument("--sizes", type=Path, help="JSON list of sizes to draw from")
    p.add_argument("--draws", type=int, default=50)
    p.add_argument("--capital", type=float, default=100)
    p.add_argument("--only-safe", action="store_true", help="buy YES on every leg only where a listed outcome must win")
    p.add_argument("--from", dest="start")
    p.add_argument("--to", dest="stop")
    p.add_argument("--workers", type=int, default=3)
    a = p.parse_args()
    known = unpickle(a.gaps)
    start, stop = (datetime.fromisoformat(x).replace(tzinfo=UTC).timestamp() if x else known[k] for x, k in ((a.start, "start"), (a.stop, "stop")))
    sizes, draws = ([a.size], 1) if a.size else (json.loads(a.sizes.read_text()), a.draws)
    rows = run_all(a.gaps, list(combinations()), start, stop, a.capital, sizes, draws, a.workers, only_safe=a.only_safe)
    with a.out.open("w", encoding="utf-8") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    for r in rows[:10]:
        print(r["settings"], f"APR {r['apr']:.1%} ({r['apr_low']:.1%} to {r['apr_high']:.1%}), without best event {r['without_best_event']:.1%}, "
                             f"baskets {r['baskets']:.0f}, losers {r['losers']:.1f}")
