"""A year of Kalshi sum-check gaps by market group, from public one-minute candles.

Kalshi keeps no order-book history, so gap lifetimes in milliseconds can't be rebuilt.
Its one-minute candlesticks (yes bid/ask at each minute's close) go back over a year.
This asks, per group: how often does an event's outcomes cost less than $1 together
(or sell for more than $1) after taker fees, and does that gap survive to the next
minute? A gap that a fill 150 ms later can still take should mostly survive a minute;
one that dies before the next close was probably a flicker.

Events: settled in the past year with exactly one outcome resolved YES (so the outcomes
were mutually exclusive and covered every result). Up to --per-series events per series,
spread over the year. Window: the 24 hours before the event's last close; events that
traded for over a week also get one earlier 24-hour window at random.

A minute counts only if every leg quoted in that minute or the 5 before (quotes are
carried), and the gap needs at least one leg to have quoted in that exact minute.

  python sum_history.py fetch   --out DIR
  python sum_history.py analyze --out DIR
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import random
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cross-market-polymarket"))
from history_study import KALSHI, dollars, get, kalshi_markets, ts  # noqa: E402

SINCE = datetime(2025, 12, 18, tzinfo=timezone.utc)
UNTIL = datetime(2026, 12, 18, tzinfo=timezone.utc)
GROUPS = {
    "Tennis": ["KXATPMATCH", "KXWTAMATCH", "KXATPCHALLENGERMATCH", "KXITFMATCH", "KXITFWMATCH"],
    "Esports": ["KXCS2MAP", "KXCS2GAME", "KXDOTA2MAP", "KXLOLGAME", "KXVALORANTGAME"],
    "Soccer": ["KXEPLGAME", "KXSERIEAGAME", "KXLALIGAGAME", "KXUCLGAME", "KXBUNDESLIGAGAME"],
    "Basketball": ["KXNBAGAME", "KXNCAAMBGAME", "KXWNBAGAME"],
    "Football": ["KXNFLGAME", "KXNCAAFGAME"],
    "Hockey": ["KXNHLGAME"],
    "Baseball": ["KXMLBGAME"],
    "Cricket": ["KXTESTMATCH", "KXT20MATCH", "KXODIMATCH"],
    "Weather": ["KXHIGHNY", "KXHIGHLAX", "KXHIGHCHI", "KXHIGHMIA", "KXHIGHDEN"],
    "Crypto ranges": ["KXBTCMAXMON", "KXBTCMINMON", "KXETHMAXM", "KXETHMINMON", "KXBTCMAXQ"],
    "Index ranges": ["KXINX", "KXNASDAQ100"],
    "Rates/econ": ["KXFEDDECISION", "KXCPI", "KXECONSTATCPIYOY", "KXECONSTATCORECPIYOY", "KXPAYROLLS", "KXCBDSWEDEN"],
    "Awards/culture": ["KXOSCARPIC", "KXOSCARSONG", "KXOSCARPROD", "KXOSCARSCORE", "KXOSCAREDIT", "KXEMMYDSERIES", "KXEMMYCSERIES", "KXLLM1", "KXCRITICSCOM"],
}
CARRY = 5  # minutes a quote is carried forward
WINDOW = timedelta(hours=24)


def fee(price: float, multiplier: float) -> float:
    return 0.07 * multiplier * price * (1 - price)


def events_for(out: Path, series: str, per_series: int, rng: random.Random) -> list[dict]:
    by_event: dict[str, list[dict]] = defaultdict(list)
    for m in kalshi_markets(out, series):
        by_event[m["event_ticker"]].append(m)
    picked = []
    for event, markets in by_event.items():
        close = max((t for m in markets if (t := ts(m.get("close_time"))) is not None), default=None)
        if close is None or not SINCE <= close <= UNTIL or len(markets) < 2:
            continue
        if sum(m.get("result") == "yes" for m in markets) != 1:
            continue
        opened = min((t for m in markets if (t := ts(m.get("open_time"))) is not None), default=close - WINDOW)
        picked.append({"event": event, "series": series, "close": close.timestamp(), "open": opened.timestamp(),
                       "markets": [{"ticker": m["ticker"], "historical": m.get("_historical", False)} for m in markets]})
    picked.sort(key=lambda e: e["close"])
    if len(picked) > per_series:  # spread over the year
        step = len(picked) / per_series
        picked = [picked[int(i * step)] for i in range(per_series)]
    for e in picked:
        ends = [e["close"]]
        if e["close"] - e["open"] > 7 * 86400:
            ends.append(rng.uniform(e["open"] + WINDOW.total_seconds(), e["close"] - 2 * WINDOW.total_seconds()))
        e["windows"] = [(end - WINDOW.total_seconds(), end) for end in ends]
    return picked


def candles(series: str, market: dict, start: float, end: float) -> list[list]:
    path = (f"/historical/markets/{market['ticker']}/candlesticks" if market["historical"]
            else f"/series/{series}/markets/{market['ticker']}/candlesticks")
    rows = get(KALSHI, path, {"start_ts": int(start), "end_ts": int(end), "period_interval": 1}).get("candlesticks") or []
    return [[int(c["end_period_ts"]), dollars(c.get("yes_bid"), "close"), dollars(c.get("yes_ask"), "close")] for c in rows]


def fetch_event(out: Path, e: dict) -> str:
    path = out / "events" / f"{e['event']}.json"
    if path.exists():
        return "cached"
    data = {**e, "candles": {}}
    try:
        for i, (start, end) in enumerate(e["windows"]):
            for m in e["markets"]:
                data["candles"][f"{i}:{m['ticker']}"] = candles(e["series"], m, start, end)
    except RuntimeError as exc:  # Kalshi kept failing on one market: skip the event, keep going
        print(f"  skipped {e['event']}: {exc}", flush=True)
        return "skipped"
    path.write_text(json.dumps(data))
    return "fetched"


def fetch(out: Path, per_series: int, workers: int) -> None:
    rng = random.Random(7)
    (out / "events").mkdir(parents=True, exist_ok=True)
    multipliers = {}
    jobs = []
    for group, series_list in GROUPS.items():
        for s in series_list:
            evs = events_for(out, s, per_series, rng)
            multipliers[s] = float((get(KALSHI, f"/series/{s}").get("series") or {}).get("fee_multiplier") or 1)
            print(f"{group:16} {s:22} {len(evs)} events", flush=True)
            jobs += [(group, e) for e in evs]
    (out / "multipliers.json").write_text(json.dumps(multipliers))
    (out / "jobs.json").write_text(json.dumps([[g, e["event"]] for g, e in jobs]))
    with cf.ThreadPoolExecutor(workers) as pool:
        for n, result in enumerate(pool.map(lambda j: fetch_event(out, j[1]), jobs), 1):
            if n % 50 == 0:
                print(f"  {n}/{len(jobs)}", flush=True)


def minute_states(data: dict, window: int, multiplier: float):
    """Per minute: (gap_long, gap_short, any_fresh) once every leg has a recent quote."""
    legs = [m["ticker"] for m in data["markets"]]
    series = {t: {row[0]: row for row in data["candles"].get(f"{window}:{t}", [])} for t in legs}
    start, end = data["windows"][window]
    last: dict[str, list] = {}
    out = []
    for minute in range(int(start) // 60 * 60 + 60, int(end) + 1, 60):
        fresh = False
        for t in legs:
            row = series[t].get(minute)
            if row:
                last[t], fresh = row, True
        quotes = [last.get(t) for t in legs]
        if any(q is None or minute - q[0] > CARRY * 60 for q in quotes):
            out.append(None)
            continue
        asks = [q[2] for q in quotes if q is not None]
        bids = [q[1] for q in quotes if q is not None]
        long_gap = short_gap = False
        if all(a is not None and 0 < a < 1 for a in asks):
            long_gap = sum(asks) + sum(fee(a, multiplier) for a in asks) < 1 - 1e-9
        if all(b is not None and 0 < b < 1 for b in bids):
            short_gap = sum(bids) - sum(fee(b, multiplier) for b in bids) > 1 + 1e-9
        out.append((long_gap, short_gap, fresh))
    return out


def analyze(out: Path) -> None:
    multipliers = json.loads((out / "multipliers.json").read_text())
    jobs = json.loads((out / "jobs.json").read_text())
    stats = defaultdict(lambda: {"events": set(), "minutes": 0, "gap_minutes": 0, "episodes": [], "series": set()})
    for group, event in jobs:
        path = out / "events" / f"{event}.json"
        if not path.exists():
            continue
        data = json.loads(path.read_text())
        s = stats[group]
        for w in range(len(data["windows"])):
            run, side = 0, None
            states = minute_states(data, w, multipliers.get(data["series"], 1.0))
            if any(states):
                s["events"].add(event)
                s["series"].add(data["series"])
            for st in states + [None]:
                gap = st is not None and (st[0] or st[1])
                if st is not None:
                    s["minutes"] += 1
                if gap and run == 0 and st is not None and not st[2]:
                    gap = False  # a gap must start on a fresh quote, not a carried one
                if gap:
                    run += 1
                    s["gap_minutes"] += 1
                elif run:
                    s["episodes"].append(run)
                    run = 0
    print(f"{'group':16} {'events':>6} {'days':>6} {'gap min':>8} {'episodes':>8} {'per day':>8} {'last 2+ min':>11} {'5+ min':>7} {'median':>6}")
    rows = {}
    for group in GROUPS:
        s = stats[group]
        eps, days = s["episodes"], s["minutes"] / 1440
        two = sum(e >= 2 for e in eps)
        five = sum(e >= 5 for e in eps)
        rows[group] = {"events": len(s["events"]), "days": round(days, 1), "gap_minutes": s["gap_minutes"],
                       "episodes": len(eps), "two_plus": two, "five_plus": five, "series": sorted(s["series"])}
        print(f"{group:16} {len(s['events']):6} {days:6.0f} {s['gap_minutes']:8} {len(eps):8} "
              f"{len(eps) / days if days else 0:8.2f} {100 * two / len(eps) if eps else float('nan'):10.0f}% "
              f"{100 * five / len(eps) if eps else float('nan'):6.0f}% {statistics.median(eps) if eps else float('nan'):6}")
    (out / "summary.json").write_text(json.dumps(rows, indent=1))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["fetch", "analyze"])
    p.add_argument("--out", required=True)
    p.add_argument("--per-series", type=int, default=40)
    p.add_argument("--workers", type=int, default=6)
    a = p.parse_args()
    out = Path(a.out).expanduser()
    if a.command == "fetch":
        fetch(out, a.per_series, a.workers)
    else:
        analyze(out)


if __name__ == "__main__":
    main()
