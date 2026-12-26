"""Run the parameter grid and the cash-pool sweep on a reduced tape. Interrupted runs resume.

    python -m param_grid grid all --tape tape.pkl --survival survival.json --out results

Stages: `params` tunes the settings at the live $100 pool; `pool` sweeps the cash pool for the
best settings and the live ones; `params` again at the pool size where cash stops binding,
because the best settings may differ there; then `report.md`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import pickle
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from itertools import product
from multiprocessing import Pool
from pathlib import Path
from typing import Any

from param_grid import fast_quote, rank
from param_grid.priority import lower
from param_grid.report import write as write_report
from param_grid.tape_filter import Tape, read_tape_file, shrink, unpickle
from param_grid.trial import SHARED, Script, run

Row = dict[str, Any]
LATENCY_MS = 76
MIN_APR = [None, 0.10, 0.20, 0.35, 1.0]
RESERVE = [0.0, 0.15, 0.30, 0.50]
RESERVE_APR = [0.3, 1.0, 3.0]
RESERVE_DAYS = [7.0, 30.0]
EVENT_FRAC = [0.20, 0.35, 0.50]
MIN_NET = [0.05, 0.10]
AXES = {"min_apr": MIN_APR, "reserve_frac": RESERVE, "reserve_min_apr": RESERVE_APR,
        "reserve_max_days": RESERVE_DAYS, "max_event_frac": EVENT_FRAC, "min_net": MIN_NET}
LIVE = {"min_apr": None, "reserve_frac": 0.30, "reserve_min_apr": 1.0, "reserve_max_days": 7.0,
        "max_event_frac": 0.20, "min_net": 0.10}
TAPES = [25, 50, 100, 250]  # largest basket in dollars; anything larger uses every row
POOLS = [50, 100, 150, 200, 300, 500, 750, 1000, 1500, 2000, 3000, 5000, 7500, 10000, 20000, 50000]


def combinations() -> Iterator[Row]:
    """570 settings. With no reserve its two rules mean nothing, so they appear once."""
    for apr, reserve, frac, net in product(MIN_APR, RESERVE, EVENT_FRAC, MIN_NET):
        rules = product(RESERVE_APR, RESERVE_DAYS) if reserve else [(LIVE["reserve_min_apr"], LIVE["reserve_max_days"])]
        for reserve_apr, days in rules:
            yield {"min_apr": apr, "reserve_frac": reserve, "reserve_min_apr": reserve_apr, "reserve_max_days": days,
                   "max_event_frac": frac, "min_net": net}


def key(capital: float, settings: Row) -> str:
    return hashlib.sha256(json.dumps([float(capital), settings], sort_keys=True).encode()).hexdigest()[:16]


# ------------------------------------------------------------------ workers

@dataclass
class _Worker:
    """What one worker process keeps between runs."""
    folder: Path = Path()
    survival: Row | None = None
    scripts: dict[float, Script] = field(default_factory=dict)


_worker = _Worker()


def _start(folder: Path, survival: Row | None) -> None:
    lower()
    fast_quote.install()
    _worker.folder, _worker.survival = folder, survival


def _run(jobs: list[tuple[float, float, Row]]) -> list[Row]:
    """Combinations that share a tape, a capital and the settings a memo depends on."""
    cash = jobs[0][0]
    scripts, memo, out = _worker.scripts, {}, []
    if cash not in scripts:
        scripts.clear()
        scripts[cash] = unpickle(_worker.folder / f"script-{cash:g}.pkl")
    for _, capital, settings in jobs:
        clean = {k: v for k, v in settings.items() if v is not None}
        result = run(scripts[cash], capital, clean, latency_ms=LATENCY_MS, survival=_worker.survival, memo=memo)
        out.append({**result, "settings": settings, "key": key(capital, settings)})
    return out


def bucket(cash: float) -> float:
    """Pools of similar size share a tape: one cut for more cash holds everything a smaller one needs."""
    return next((c for c in TAPES if cash <= c), math.inf)


class Grid:
    def __init__(self, tape: Path, survival: Path | None, out: Path, workers: int):
        self.out, self.workers = out, workers
        self.survival = json.loads(survival.read_text()) if survival else None
        out.mkdir(parents=True, exist_ok=True)
        self.source = tape
        full = read_tape_file(tape)
        self.tape: Tape = replace(full, rows=[])  # what the report needs; the rows are read again for a new cut
        self.done = {}
        self.store = out / "runs.jsonl"
        if self.store.exists():
            for line in self.store.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:  # the line being written when the run was stopped
                    continue
                self.done[r["key"]] = r

    def prepare(self, cash: float) -> None:
        """Cut the tape for this pool size and store its replay, which every worker loads."""
        path = self.out / f"script-{cash:g}.pkl"
        if not path.exists():
            small = shrink(read_tape_file(self.source), cash)
            tmp = path.with_suffix(".tmp")
            with tmp.open("wb") as f:
                pickle.dump(Script(small), f, protocol=5)
            tmp.replace(path)
            print(f"{time.strftime('%H:%M:%S')} {path.name}: {len(small.rows):,} rows, {len(small.events)} events", flush=True)

    def run(self, label: str, jobs: list[tuple[float, Row]]) -> list[Row]:
        """Run (capital, settings) pairs, skipping finished ones; results in job order."""
        todo = []
        for capital, settings in jobs:
            if key(capital, settings) not in self.done:
                todo.append((bucket(capital * max(EVENT_FRAC)), capital, settings))
        groups: dict[tuple, list[tuple[float, float, Row]]] = {}
        for job in todo:
            groups.setdefault((job[0], job[1], *(job[2][k] for k in SHARED)), []).append(job)
        batches = sorted(groups.values(), key=lambda g: g[0][0])
        for cash in sorted({j[0] for j in todo}):
            self.prepare(cash)
        began, n = time.time(), 0
        if todo:
            with Pool(self.workers, _start, (self.out, self.survival)) as pool, self.store.open("a", encoding="utf-8") as f:
                for batch in pool.imap_unordered(_run, batches):
                    for r in batch:
                        self.done[r["key"]] = r
                        f.write(json.dumps(r) + "\n")
                    f.flush()
                    n += len(batch)
                    rate = (time.time() - began) / n
                    print(f"{time.strftime('%H:%M:%S')} {label}: {n}/{len(todo)}, {batch[-1]['seconds']:.0f}s for the last, "
                          f"{rate * (len(todo) - n) / 60:.0f} min left", flush=True)
        return [self.done[key(c, s)] for c, s in jobs]


def candidates(ranked: list[Row], count: int = 3) -> list[Row]:
    """Settings worth a cash sweep: the best one at each of the best minimum APRs, and the live ones.

    The top of the ranking is a cluster of near-copies that trade alike; the minimum APR is what
    separates groups.
    """
    best: dict[Any, Row] = {}
    for r in ranked:
        best.setdefault(r["settings"]["min_apr"], r["settings"])
    tested = list(best.values())[:count]
    return tested if LIVE in tested else [*tested, LIVE]


def everything(grid: Grid) -> None:
    combos = list(combinations())
    small = rank.table(grid.run("settings at $100", [(100, s) for s in combos]), AXES)
    tested = candidates(small)
    curves = [(s, rank.pool_curve(grid.run(f"cash pool {i + 1}/{len(tested)}", [(c, s) for c in POOLS])))
              for i, s in enumerate(tested)]
    write_report(grid.out, grid.tape, small, curves, None, LIVE)
    enough = curves[0][1]["enough"]
    if enough and enough != 100:
        large = rank.table(grid.run(f"settings at ${enough}", [(enough, s) for s in combos]), AXES)
        if large[0]["settings"] not in tested:
            curves.append((large[0]["settings"], rank.pool_curve(
                grid.run("cash pool, final settings", [(c, large[0]["settings"]) for c in POOLS]))))
        write_report(grid.out, grid.tape, small, curves, (enough, large), LIVE)
    print("DONE", grid.out / "report.md", flush=True)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=("pilot", "all"))
    p.add_argument("--tape", type=Path, required=True)
    p.add_argument("--survival", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--workers", type=int, default=4)
    a = p.parse_args()
    grid = Grid(a.tape, a.survival, a.out, a.workers)
    if a.command == "pilot":
        for r in grid.run("pilot", [(c, LIVE) for c in (100, 1000, 10000)]):
            print(r["capital"], r["seconds"], json.dumps(rank.score(r)))
        return
    everything(grid)
