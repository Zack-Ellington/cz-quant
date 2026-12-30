"""Score combinations by APR on the whole cash pool.

Idle cash earns nothing. A basket's profit is earned evenly from entry to payout, so a
47-day basket opened on the last day adds one day of it, and capital tied up in slow baskets
costs the trades it blocked. Losses from selling back a partial basket count at once.

With few independent events a single lucky basket can decide a ranking, so the order is by
`robust`: the APR with the best event removed, averaged with the one-step neighbours on the
grid. A lone spike surrounded by poor combinations scores low.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any

Row = dict[str, Any]
# Refusals more cash would lift. `insufficient_cash` is the broker's: it also holds a fee allowance.
CAPITAL_KEYS = ("no_cash", "too_little_cash", "insufficient_cash", "reserve_held", "total_limit", "event_limit", "max_open_events")


def earned(t: Row, stop: float) -> float:
    """Profit of one basket attributable to the window."""
    share = min(1.0, max(0.0, (stop - t["at"]) / (t["pays"] - t["at"])))
    return t["profit"] - t["carry"] + t["carry"] * share


def missed(run: Row) -> Row:
    """Opportunities old enough to trade that the pool's cash or limits kept out, by event."""
    traded = {t["event"] for t in run["trades"]}
    reasons: Counter = Counter()
    events: dict[str, float] = {}
    for g in run["gaps"]:
        blocks = [r for r in g["reasons"] if r in CAPITAL_KEYS]
        if blocks and "basket" not in g["reasons"]:
            for r in blocks:
                reasons[r] += 1
            events[g["event"]] = max(events.get(g["event"], 0.0), g["net"])
    return {"gaps": sum(1 for g in run["gaps"] if "basket" not in g["reasons"]
                        and any(r in CAPITAL_KEYS for r in g["reasons"])),
            "events": len(events), "never_traded": len(events.keys() - traded), "reasons": dict(reasons)}


def score(run: Row) -> Row:
    capital, stop = run["capital"], run["stop"]
    days = (stop - run["start"]) / 86400
    annual = 365 / days / capital
    by_event: dict[str, float] = defaultdict(float)
    by_day: dict[str, float] = defaultdict(float)
    used = 0.0
    for t in run["trades"]:
        value = earned(t, stop)
        by_event[t["event"]] += value
        by_day[datetime.fromtimestamp(t["at"], UTC).strftime("%m-%d")] += value
        used += t["cost"] * (min(t["pays"], stop) - t["at"]) / 86400
    total = sum(by_event.values())
    return {"apr": total * annual, "earned": total, "profit": sum(t["profit"] for t in run["trades"]),
            "without_best_event": (total - max([0.0, *by_event.values()])) * annual,
            "without_best_day": (total - max([0.0, *by_day.values()])) * annual,
            "deployed_apr": total / used * 365 if used else 0.0, "mean_deployed": used / days / capital,
            "halts": run.get("halts", 0), "baskets": len(run["trades"]), "events": len(by_event), "losers": sum(t["profit"] < 0 for t in run["trades"]),
            "repairs": sum(t["repairs"] > 0 for t in run["trades"]), "missed": missed(run)}


def neighbours(a: Row, b: Row, axes: dict[str, list]) -> bool:
    """Same combination, or one parameter one step away."""
    steps = 0
    for key, values in axes.items():
        if a.get(key) == b.get(key):
            continue
        if a.get(key) not in values or b.get(key) not in values:
            return False
        steps += abs(values.index(a.get(key)) - values.index(b.get(key)))
        if steps > 1:
            return False
    return True


def table(runs: list[Row], axes: dict[str, list]) -> list[Row]:
    rows = [{"settings": r["settings"], "capital": r["capital"], **score(r)} for r in runs]
    for row in rows:
        near = [o["without_best_event"] for o in rows if neighbours(row["settings"], o["settings"], axes)]
        row["robust"] = sum(near) / len(near)
        row["neighbours"] = len(near) - 1
    return sorted(rows, key=lambda r: (-r["robust"], -r["apr"]))


def pool_curve(runs: list[Row], reach: float = 0.95) -> Row:
    """Where more cash stops buying more trades, for one set of parameters.

    `enough` is judged on what the baskets pay in the end: a short tape has accrued almost
    nothing of a basket opened on its last day, but the cash was needed all the same.
    """
    runs = sorted(runs, key=lambda r: r["capital"])
    wanted = {t["event"] for t in runs[-1]["trades"]}  # what the largest pool traded
    points = [{"capital": r["capital"], **score(r), "not_traded": len(wanted - {t["event"] for t in r["trades"]})} for r in runs]
    top = max(p["profit"] for p in points)
    enough = next((p["capital"] for p in points if top > 0 and p["profit"] >= reach * top), None)
    free = next((p["capital"] for i, p in enumerate(points) if all(q["missed"]["gaps"] == 0 for q in points[i:])), None)
    for a, b in zip([None, *points], points, strict=False):
        b["marginal_apr"] = None if a is None else (
            (b["apr"] * b["capital"] - a["apr"] * a["capital"]) / (b["capital"] - a["capital"]))
    return {"points": points, "best_apr_at": max(points, key=lambda p: p["apr"])["capital"],
            "enough": enough, "never_blocked": free}
