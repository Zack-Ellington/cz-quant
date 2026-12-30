"""How long cross-venue gaps last, and whether the trader's refused baskets were real.

Reads the scan records an experiment writes (scan_complete observations). Every recorded
scan carries both venues' best asks per leg; a basket the quote filters refused also
carries its legs and limits (quote.filtered). Scans repeating the last prices are not
recorded, so the prices at any instant are those of the last record before it.

  gap        1 - the cheaper cross-venue pair of best asks (before fees)
  episode    consecutive scans of one pair with a candidate basket (traded or filtered);
             duration runs from the first such scan to the first later scan without one
  fillable   filtered: at detection + each venue's order round trip, every leg's best ask
             was still at or under its limit (top of book only, size not checked);
             traded: the Polymarket order filled (the trader does not scan while ordering,
             so a traded episode's duration is only a lower bound)

  python gap_study.py --config CFG [--since ISO] [--csv OUT] [--poly-rtt 0.11] [--kalshi-rtt 0.05]
"""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

FILTERS = ("polymarket_quote_behind", "kalshi_just_moved")
GAP_LEVELS = (0.01, 0.02, 0.03, 0.05)


def ts(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def gap(legs: list[dict]) -> float | None:
    if len(legs) != 2:
        return None
    try:
        k0, p0, k1, p1 = (float(legs[i][v]) for i in (0, 1) for v in ("kalshi_ask", "polymarket_ask"))
    except (TypeError, KeyError, ValueError):
        return None
    return 1 - min(k0 + p1, p0 + k1)


def load(db: Path, experiment: str, since: str) -> dict[str, list[dict]]:
    """Scan records per pair, in time order."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    pairs: dict[str, list[dict]] = defaultdict(list)
    for (raw,) in con.execute(
            "SELECT data FROM events WHERE recorded_at >= ? AND data LIKE '%\"scan_complete\"%' "
            "AND data LIKE ? ORDER BY sequence", (since, f'%{experiment}%')):
        scan = json.loads(raw)
        quote = scan.get("quote") or {}
        if quote.get("experiment_id") != experiment or not quote.get("started_at"):
            continue
        pairs[scan.get("pair")].append({
            "t": ts(quote["started_at"]), "reason": scan.get("reason"), "legs": quote.get("legs") or [],
            "candidate": bool(scan.get("candidates")) or bool(quote.get("filtered")),
            "basket": scan.get("basket") or (quote.get("filtered") or {}).get("basket"),
            "filtered": (quote.get("filtered") or {}).get("reason"),
            "skew": quote.get("quote_skew_seconds"), "move": quote.get("kalshi_move")})
    return pairs


def load_orders(db: Path, since: str) -> list[tuple[float, bool]]:
    """(intent time, filled) for each Polymarket order. A traded basket's first scan is
    followed by its orders, during which the trader does not scan, so whether it was
    fillable comes from the order itself, not from later scans."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    intents, final = {}, {}
    for at, raw in con.execute("SELECT recorded_at, data FROM events WHERE type = 'order' AND recorded_at >= ? "
                               "ORDER BY sequence", (since,)):
        d = json.loads(raw)
        order = d.get("order") or {}
        if d.get("status") == "intent" and str(order.get("ticker", "")).startswith("PM") and not order.get("reduce_only"):
            intents[order["client_order_id"]] = ts(at)
        elif d.get("client_order_id") in intents and d.get("status") in ("filled", "partially_filled", "canceled", "rejected"):
            final.setdefault(d["client_order_id"], d["status"] in ("filled", "partially_filled"))
    return sorted((t, final[i]) for i, t in intents.items() if i in final)


def asks_at(scans: list[dict], times: list[float], t: float) -> list[dict] | None:
    """Best asks in force at time t: the last record with legs at or before t."""
    i = bisect.bisect_right(times, t) - 1
    while i >= 0 and not scans[i]["legs"]:
        i -= 1
    return scans[i]["legs"] if i >= 0 else None


def fillable(scans, times, t0: float, basket: dict, rtt: dict[str, float]) -> bool | None:
    verdict = True
    for leg in basket.get("legs") or []:
        venue = "kalshi" if leg["venue"] == "kalshi" else "polymarket"
        legs = asks_at(scans, times, t0 + rtt[venue])
        if legs is None or int(leg["role"]) >= len(legs):
            return None
        ask = legs[int(leg["role"])].get(f"{venue}_ask")
        if ask is None or float(ask) > float(leg["limit"]) + 1e-9:
            verdict = False
    return verdict


def order_filled(orders: list[tuple[float, bool]], t0: float) -> bool | None:
    i = bisect.bisect_left(orders, (t0, False))
    return orders[i][1] if i < len(orders) and orders[i][0] - t0 < 2 else None


def episodes(pairs: dict[str, list[dict]], rtt: dict[str, float],
             orders: list[tuple[float, bool]] | None = None) -> list[dict]:
    out = []
    for pair, scans in pairs.items():
        times = [s["t"] for s in scans]
        i = 0
        while i < len(scans):
            if not scans[i]["candidate"]:
                i += 1
                continue
            j = i
            while j + 1 < len(scans) and scans[j + 1]["candidate"]:
                j += 1
            first = scans[i]
            end = scans[j + 1]["t"] if j + 1 < len(scans) else scans[j]["t"]
            basket = first["basket"] or {}
            kinds = Counter(s["filtered"] or "traded" for s in scans[i:j + 1])
            out.append({
                "pair": pair, "start": datetime.fromtimestamp(first["t"], tz=UTC).isoformat(timespec="milliseconds"),
                "duration_ms": round((end - first["t"]) * 1000, 1), "scans": j - i + 1,
                "first": first["filtered"] or "traded", "kinds": dict(kinds),
                "gap": round(gap(first["legs"]) or 0, 4), "net": basket.get("net"), "sets": basket.get("sets"),
                "skew_ms": None if first["skew"] is None else round(first["skew"] * 1000, 1),
                "kalshi_move": first["move"],
                "fillable": order_filled(orders or [], first["t"]) if first["filtered"] is None
                            else fillable(scans, times, first["t"], basket, rtt)})
            i = j + 1
    return sorted(out, key=lambda e: e["start"])


def gap_runs(pairs: dict[str, list[dict]], level: float) -> list[float]:
    """Durations (ms) of runs where the gross gap stayed at or above level."""
    runs = []
    for scans in pairs.values():
        start = None
        for s in scans:
            g = gap(s["legs"])
            if g is None:
                continue
            if g >= level and start is None:
                start = s["t"]
            elif g < level and start is not None:
                runs.append(round((s["t"] - start) * 1000, 1))
                start = None
    return runs


def pct(values: list[float]) -> str:
    if not values:
        return "n=0"
    v = sorted(values)
    def q(p):
        return v[min(len(v) - 1, int(p * len(v)))]
    return f"n={len(v)} p50={q(.5):.0f} p90={q(.9):.0f} max={v[-1]:.0f} ms"


def report(pairs, eps, hours: float) -> str:
    lines = [f"== {sum(len(s) for s in pairs.values())} scan records, {len(pairs)} windows, {hours:.2f} h"]
    lines.append("Gross gap runs (before fees), by size:")
    for level in GAP_LEVELS:
        runs = gap_runs(pairs, level)
        lines.append(f"  >= {level:.2f}: {pct(runs)}; lasting >=0.5s {sum(r >= 500 for r in runs)}, "
                     f">=1s {sum(r >= 1000 for r in runs)}, >=5s {sum(r >= 5000 for r in runs)}")
    lines.append(f"Opportunity episodes (a basket above fees and min_edge): {len(eps)} ({len(eps) / max(hours, 1e-9):.1f}/h)")
    for kind in ("traded", *FILTERS):
        group = [e for e in eps if e["first"] == kind]
        if not group:
            continue
        unknown = "no order (recheck refused)" if kind == "traded" else "unknown"
        verdicts = Counter({True: "fillable", False: "gone", None: unknown}[e["fillable"]] for e in group)
        lines.append(f"  {kind:24s} {len(group):4d}  duration {pct([e['duration_ms'] for e in group])}  "
                     f"| at order arrival: {dict(verdicts)}")
    real = [e for e in eps if e["fillable"]]
    lines.append(f"Fillable at order arrival: {len(real)} ({len(real) / max(hours, 1e-9):.2f}/h), "
                 f"of which filtered {sum(e['first'] != 'traded' for e in real)} (legitimate gaps the filters cost us)")
    noise = [e for e in eps if e["fillable"] is False and e["first"] == "traded"]
    lines.append(f"Traded but gone at arrival: {len(noise)} (noise the filters let through)")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", required=True)
    parser.add_argument("--since", default="1970-01-01")
    parser.add_argument("--csv")
    parser.add_argument("--db")
    parser.add_argument("--poly-rtt", type=float, default=0.11)
    parser.add_argument("--kalshi-rtt", type=float, default=0.05)
    args = parser.parse_args()
    import os
    spec = json.loads(Path(args.config).read_text())
    db = Path(args.db or Path(os.environ.get("STRATEGY_RUNS_DIR", ".")) / "accounting.sqlite3")
    pairs = load(db, spec["id"], args.since)
    eps = episodes(pairs, {"polymarket": args.poly_rtt, "kalshi": args.kalshi_rtt}, load_orders(db, args.since))
    times = [s["t"] for scans in pairs.values() for s in scans]
    hours = (max(times) - min(times)) / 3600 if times else 0
    print(report(pairs, eps, hours))
    if args.csv:
        with open(args.csv, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(eps[0]) if eps else ["pair"])
            writer.writeheader()
            writer.writerows(eps)


if __name__ == "__main__":
    main()
