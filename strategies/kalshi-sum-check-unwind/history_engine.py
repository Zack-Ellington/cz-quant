"""Run the strategy's own trial engine on the history that `param_grid history_fetch` (PR 89) downloaded.

    python history_engine.py pin  --db history.sqlite3 --runs RUNS --start 2026-07-01 --stop 2026-12-27T17:00
    python history_engine.py grid --runs RUNS --start ... --stop ... --out OUT [--capital 100] [--workers 3]

`pin` turns the downloaded candles into the pinned input that `market.source: historical_api` (PR 90) reads, at
the path that source looks for, so the trial starts without downloading anything. `grid` writes one trial
config per parameter combination and runs each through the unchanged `runner.run`: the same engine, paper
broker and ledger as any other trial. Rank the ledgers with `reports/capacity` (`compare.py --rank`).

What the download kept, and so what a trial sees:

- Minute candles only for hours in which the event's quotes could have made a gap (PR 89's hourly test).
  Outside those hours there are no quotes, so nothing can trade there; held baskets still settle.
- Only the closing bid and ask of each minute. A side with no quote is recorded by PR 89 as 0 (bid) or 1 (ask)
  and is passed on as missing.
- Each series' current fee rate. PR 89 kept no dated fee changes, so the current schedule is assumed throughout
  and every series is listed under `coverage.assumed_current_fee_series`.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import zlib
from array import array
from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import product
from multiprocessing import Pool
from pathlib import Path
from typing import Any

from czquant import kalshi_historical
from czquant.config import load_config
from czquant.kalshi import Kalshi
from czquant.kalshi_market import window

Row = dict[str, Any]

# The live trader's settings (trade.sh with presets/low.json and UnwindConfig defaults), as trial settings.
# The miss-loss charge (0.024 live) needs a frozen survival table: pass one with --survival.
LIVE: Row = {"min_gap_age": 0.05, "max_feed_lag": 0.5, "max_apr": 20.0, "reserve_frac": 0.30, "reserve_min_apr": 1.0}
LIVE_LATENCY_MS = 76  # measured round trip from the PC, as PR 87 uses
ASSUMPTIONS: Row = {"depth_per_side": 20, "quote_max_age_seconds": 60, "replenish": "each_candle"}

# PR 87's axes. With no reserve its two rules mean nothing, so they appear once: 570 combinations.
MIN_APR = [None, 0.10, 0.20, 0.35, 1.0]
RESERVE = [0.0, 0.15, 0.30, 0.50]
RESERVE_APR = [0.3, 1.0, 3.0]
RESERVE_DAYS = [7.0, 30.0]
EVENT_FRAC = [0.20, 0.35, 0.50]
MIN_NET = [0.05, 0.10]


def combinations() -> Iterator[Row]:
    for apr, reserve, frac, net in product(MIN_APR, RESERVE, EVENT_FRAC, MIN_NET):
        rules = product(RESERVE_APR, RESERVE_DAYS) if reserve else [(1.0, 7.0)]
        for reserve_apr, days in rules:
            yield {"min_apr": apr, "reserve_frac": reserve, "reserve_min_apr": reserve_apr, "reserve_max_days": days,
                   "max_event_frac": frac, "min_net": net}


# ------------------------------------------------------------------ PR 89's database

def unpack(blob: bytes) -> list[tuple[int, float, float, float, float, float]]:
    """PR 89's packed candles: end, bid high, bid close, ask low, ask close, volume."""
    a = array("d", zlib.decompress(blob))
    return [(int(a[i]), a[i + 1], a[i + 2], a[i + 3], a[i + 4], a[i + 5]) for i in range(0, len(a), 6)]


def epoch(value: Any) -> float | None:
    if not value:
        return None
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def stamp(value: str) -> str:
    """An ISO time in UTC, as trial configs write it."""
    at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def candle(end: int, bid: float, ask: float) -> Row:
    """A candle in the API's shape, carrying only what PR 90's source reads: the closing quotes."""
    return {"end_period_ts": end, "yes_bid": {"close_dollars": f"{bid:.4f}" if bid > 0 else None},
            "yes_ask": {"close_dollars": f"{ask:.4f}" if ask < 1 else None}}


def request(start: str, stop: str, events: list[str] | None) -> Row:
    """The request PR 90's `prepare` hashes to find its pinned input."""
    first, last = window(start, stop)
    api = Kalshi(authenticated=False)
    try:
        base = api.base
    finally:
        api.http.close()
    return {"version": 1, "base": base, "start": first, "stop": last,
            "events": sorted(set(events)) if events is not None else None}


def build(db: sqlite3.Connection, start: float, stop: float, events: list[str] | None) -> Row:
    """PR 90's input document, from the download, by PR 90's own membership and lifecycle rules."""
    series = json.loads((db.execute("SELECT value FROM facts WHERE name='series'").fetchone() or ["{}"])[0])
    wanted = set(events) if events is not None else None
    kept, fees, candles, excluded = [], {}, {}, {}
    for name, data in db.execute("SELECT ticker, data FROM events ORDER BY ticker"):
        if wanted is not None and name not in wanted:
            continue
        e = json.loads(data)
        if not e.get("mutually_exclusive"):
            excluded[name] = "not_mutually_exclusive"
            continue
        members = {m["ticker"]: m for m in e.get("markets") or []}
        if len(members) < 2:
            excluded[name] = "incomplete_membership"
            continue
        life = [(epoch(m.get("open_time")), epoch(m.get("close_time"))) for m in members.values()]
        if any(a is None or b is None for a, b in life):
            excluded[name] = "missing_lifecycle"
            continue
        if not any(a < stop and b > start for a, b in life if a is not None and b is not None):
            continue
        rows: dict[str, list[Row]] = {}
        for ticker in members:
            seen: dict[int, Row] = {}
            for blob, in db.execute("SELECT candles FROM minutes WHERE market=? ORDER BY start", (ticker,)):
                for end, _, bid, _, ask, _ in unpack(blob):
                    if start <= end < stop and end % 60 == 0:
                        seen[end] = candle(end, bid, ask)
            rows[ticker] = [seen[t] for t in sorted(seen)]
        if not any(rows.values()):
            continue  # no hour in the window could have held a gap
        s = e["series_ticker"]
        fees.setdefault(s, {"retrieved_at": stop, "changes": [],
                            "current": series.get(s, {"ticker": s, "fee_type": "quadratic", "fee_multiplier": 1})})
        candles.update(rows)
        kept.append({**{k: e.get(k) for k in ("event_ticker", "series_ticker", "title", "category",
                                               "mutually_exclusive")}, "markets": list(members.values())})
    if not kept:
        raise ValueError("no downloaded event in the window has minute candles")
    return {"events": kept, "fees": fees, "candles": candles,
            "coverage": {"events": len(kept), "markets": len(candles), "excluded": excluded,
                         "empty_markets": sorted(t for t, c in candles.items() if not c),
                         "metadata_policy": "retrieved_rules_with_dated_lifecycle",
                         "fee_policy": "dated_changes_else_current_assumed",
                         "assumed_current_fee_series": sorted(fees),
                         "candle_rows": sum(len(c) for c in candles.values()),
                         "source": "param_grid history_fetch (PR 89): minute candles only in hours that could gap"}}


def pin(db_path: Path, runs: Path, start: str, stop: str, events: list[str] | None = None) -> Path:
    """Write the pinned input where PR 90's source looks for it. An existing one is kept."""
    req = request(start, stop, events)
    path = runs.resolve() / "historical-api" / kalshi_historical.digest(req) / "input.json"
    if not path.exists():
        db = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True)
        try:
            data = {**req, **build(db, req["start"], req["stop"], events)}
        finally:
            db.close()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"data": data, "sha256": kalshi_historical.digest(data)},
                                  sort_keys=True, separators=(",", ":"), allow_nan=False))
        tmp.replace(path)
    return path


# ------------------------------------------------------------------ the grid

def config(start: str, stop: str, capital: float, settings: Row, output: str, events: list[str] | None,
           survival: Path | None = None) -> Row:
    market: Row = {"source": "historical_api", "venue": "kalshi", "start": start, "stop": stop,
                   "assumptions": dict(ASSUMPTIONS)}
    if events is not None:
        market["events"] = events
    strategy = {**LIVE, **{k: v for k, v in settings.items() if v is not None}}
    approvals = json.loads((Path(__file__).parent / "approvals.json").read_text(encoding="utf-8"))
    strategy["approvals"] = {k: approvals.get(k, []) for k in ("events", "series")}  # the list live trades by
    if survival is not None:
        strategy.update(survival_table=str(survival.resolve()), miss_loss_frac=0.024)
    return {"market": market, "strategy": strategy,
            "broker": {"mode": "paper", "capital": capital, "output": output, "latency_ms": LIVE_LATENCY_MS}}


def name(capital: float, settings: Row) -> str:
    parts = [f"cap{capital:g}"] + [f"{k}-{'none' if v is None else f'{v:g}'}" for k, v in sorted(settings.items())]
    return "_".join(parts)


def _one(job: tuple[Path, Path]) -> tuple[str, str]:
    import os

    import runner
    path, runs = job
    os.environ["STRATEGY_RUNS_DIR"] = str(runs)
    done = path.with_suffix(".done")
    if done.exists():
        return path.stem, "kept"
    out = path.parent / load_config(path)["broker"]["output"]
    if out.exists():  # stopped part way: start this one again
        import shutil
        shutil.rmtree(out)
    try:
        ledger = runner.run(path)
    except (ValueError, KeyError, RuntimeError, OSError, EOFError) as error:  # one failure must not stop the rest
        return path.stem, f"failed: {type(error).__name__}: {error}"
    done.write_text(str(ledger))
    return path.stem, "done"


def grid(runs: Path, out: Path, start: str, stop: str, capital: float, workers: int,
         events: list[str] | None = None, combos: list[Row] | None = None,
         survival: Path | None = None) -> list[tuple[str, str]]:
    out.mkdir(parents=True, exist_ok=True)
    jobs = []
    for settings in combos if combos is not None else combinations():
        label = name(capital, settings)
        path = out / f"{label}.yaml"
        path.write_text(json.dumps(config(start, stop, capital, settings, label, events, survival), indent=1, sort_keys=True))
        jobs.append((path, runs.resolve()))
    if workers <= 1:
        return [_one(j) for j in jobs]
    with Pool(workers) as pool:
        return list(pool.imap_unordered(_one, jobs))


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["pin", "grid"])
    p.add_argument("--db", type=Path, help="PR 89's history.sqlite3 (pin)")
    p.add_argument("--runs", type=Path, required=True, help="STRATEGY_RUNS_DIR holding the pinned input")
    p.add_argument("--start", required=True)
    p.add_argument("--stop", required=True)
    p.add_argument("--events", nargs="*", help="limit to these event tickers")
    p.add_argument("--out", type=Path, help="trial configs and ledgers (grid)")
    p.add_argument("--capital", type=float, default=100.0)
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--survival", type=Path, help="frozen survival table, as live uses (grid)")
    a = p.parse_args(argv)
    start, stop = stamp(a.start), stamp(a.stop)
    if a.command == "pin":
        if a.db is None:
            sys.exit("pin needs --db")
        print(pin(a.db, a.runs, start, stop, a.events))
        return
    if a.out is None:
        sys.exit("grid needs --out")
    for label, status in grid(a.runs, a.out, start, stop, a.capital, a.workers, a.events,
                                survival=a.survival):
        print(f"{status:>6} {label}", flush=True)


if __name__ == "__main__":
    main()
