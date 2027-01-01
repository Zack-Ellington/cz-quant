"""Build the gap survival table the trader's entry gate reads (czquant.gapgate).

Reads every `opportunity_closed` record of the given pools (gaps we did not trade) and
writes, per series, how many gaps reached --min-age and how many of those were still
open --horizon later, then the same for gaps that reached each older age in `gapgate.AGES`:
the longer a gap has lasted, the better its odds. Also prints the average loss of settled baskets that missed a leg,
as a share of their capital: the trader's --miss-loss-frac.

  STRATEGY_RUNS_DIR=~/sum-unwind/runs python survival_table.py --pool kalshi-sum-check-unwind-v2 \\
      --out ~/sum-unwind/runs/survival.json

Run nightly from a timer; the trader reloads the file when it changes.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics

from czquant import gapgate
from czquant.store import Store


def records(store: Store, pools: list[str]) -> tuple[list[dict], list[dict]]:
    gaps, settled = [], []
    for pool in pools:
        for e in store.events(pool, kinds=("observation",), observations=("opportunity_closed", "basket_settled")):
            d = e["data"]
            (gaps if d.get("kind") == "opportunity_closed" else settled).append(d)
    return gaps, settled


def capital(ctx: dict) -> float:
    """Cash a basket put up: sets times the worst price of each leg (long) or 1 - price (short)."""
    total = 0.0
    for leg in ctx.get("intended_legs") or []:
        prices = [float(p) for p, q in leg.get("levels") or [] if float(q) > 0]
        if not prices:
            continue
        total += max(prices) if ctx.get("side") == "long" else 1 - min(prices)
    return total * float(ctx.get("sets") or 0)


def miss_losses(settled: list[dict]) -> list[float]:
    out = []
    for d in settled:
        if d.get("fill_status") == "complete":
            continue
        cap = capital(d.get("context") or {})
        if cap > 0 and d.get("net_pnl") is not None:
            out.append(-float(d["net_pnl"]) / cap)
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--pool", action="append", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--min-age", type=float, default=0.05)
    p.add_argument("--horizon", type=float, default=0.15)
    a = p.parse_args()
    store = Store(os.environ["STRATEGY_RUNS_DIR"])
    gaps, settled = records(store, a.pool)
    table = gapgate.build_table(gaps, a.min_age, a.horizon)
    losses = miss_losses(settled)
    table["miss_loss_frac"] = {"baskets": len(losses), "mean": round(statistics.fmean(losses), 4) if losses else None}
    out = os.path.expanduser(a.out)
    tmp = out + ".tmp"
    with open(tmp, "w") as f:
        json.dump(table, f, indent=1)
    os.replace(tmp, out)  # the trader never reads a half-written file
    al = table["all"]
    print(f"{al['gaps']} gaps, {al['reached']} reached {a.min_age * 1000:.0f} ms, "
          f"{al['survived']} lasted {a.horizon * 1000:.0f} ms more; {len(table['series'])} series; "
          f"missed baskets {len(losses)}, mean loss {table['miss_loss_frac']['mean']} of capital")


if __name__ == "__main__":
    main()
