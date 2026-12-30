"""The written result: `report.md` for reading and `ranking.json` for other tools."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from param_grid.tape_filter import Tape

Row = dict[str, Any]


def _pct(v: float | None) -> str:
    return "none" if v is None else f"{v:.1%}" if abs(v) < 10 else f"{v:,.0%}"


def describe(s: Row) -> str:
    reserve = "no reserve" if not s["reserve_frac"] else (
        f"{s['reserve_frac']:.0%} reserve for ≥{s['reserve_min_apr']:.0%} APR within {s['reserve_max_days']:.0f} d")
    return f"min APR {_pct(s['min_apr'])}, {reserve}, {s['max_event_frac']:.0%} per event, min net ${s['min_net']:.2f}"


def _ranking(rows: list[Row], live: Row, top: int = 15) -> list[str]:
    out = ["| # | Settings | APR on pool | Without best event | Robust score | Baskets (events) | Losing baskets (halts) | Cash used | Blocked gaps |",
           "|---:|---|---:|---:|---:|---:|---:|---:|---:|"]
    for i, r in enumerate(rows, 1):
        if i > top and r["settings"] != live:
            continue
        name = describe(r["settings"]) + (" **(live now)**" if r["settings"] == live else "")
        out.append(f"| {i} | {name} | {_pct(r['apr'])} | {_pct(r['without_best_event'])} | {_pct(r['robust'])} | "
                   f"{r['baskets']} ({r['events']}) | {r['losers']} ({r['halts']}) | {r['mean_deployed']:.0%} | {r['missed']['gaps']} |")
    return out


def _effects(rows: list[Row]) -> list[str]:
    """Average result at each value of each parameter, over everything else."""
    out = ["| Parameter | Value | Mean APR | Mean without best event | Best APR |", "|---|---:|---:|---:|---:|"]
    for k in rows[0]["settings"]:
        for v in sorted({r["settings"][k] for r in rows}, key=lambda x: -1 if x is None else x):
            at = [r for r in rows if r["settings"][k] == v]
            out.append(f"| {k} | {'none' if v is None else f'{v:g}'} | {_pct(sum(r['apr'] for r in at) / len(at))} | "
                       f"{_pct(sum(r['without_best_event'] for r in at) / len(at))} | {_pct(max(r['apr'] for r in at))} |")
    return out


def _curve(settings: Row, curve: Row, live: Row) -> list[str]:
    out = [f"### {describe(settings)}{' (live now)' if settings == live else ''}", "",
           f"- Highest APR at **${curve['best_apr_at']:,}**.",
           f"- 95% of the profit any tested pool makes is reached at **{'$' + format(curve['enough'], ',') if curve['enough'] else 'no tested size'}**.",
           f"- No opportunity blocked by cash or limits from **{'$' + format(curve['never_blocked'], ',') if curve['never_blocked'] else 'no tested size'}** up.",
           "", "| Pool | APR on pool | Earned in window | Profit once all pay | APR on the added cash | Cash used | Baskets | Blocked gaps | Events missed vs largest pool | Why blocked |",
           "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
    for p in curve["points"]:
        m = p["missed"]
        why = ", ".join(f"{k} {v}" for k, v in sorted(m["reasons"].items(), key=lambda x: -x[1])) or "-"
        out.append(f"| ${p['capital']:,} | {_pct(p['apr'])} | ${p['earned']:.3f} | ${p['profit']:.2f} | "
                   f"{'-' if p['marginal_apr'] is None else _pct(p['marginal_apr'])} | {p['mean_deployed']:.0%} | "
                   f"{p['baskets']} | {m['gaps']} | {p['not_traded']} | {why} |")
    return [*out, ""]


def write(out: Path, tape: Tape, small: list[Row], curves: list[tuple[Row, Row]], large: tuple[float, list[Row]] | None,
          live: Row) -> None:
    def when(t: float) -> str:
        return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d %H:%M")

    days = (tape.end - tape.start) / 86400
    text = ["# Sum-unwind grid search", "",
            (f"Tape {when(tape.start)} to {when(tape.end)} UTC ({days:.1f} days, {tape.note['raw_rows']:,} book updates). "
            f"{len(tape.events)} events ever had a basket worth taking. Written {when(datetime.now(UTC).timestamp())} UTC."), "",
            ("APR is on the whole pool: idle cash earns 0% and each basket earns evenly until it pays. "
            "Paper fills assume nobody else reacts to our orders. Tune here, confirm on later recordings."), "",
            "## Best settings with $100", "", *_ranking(small, live), "", "## What each setting does at $100", "", *_effects(small), "",
            "## How much cash", ""]
    for settings, curve in curves:
        text += _curve(settings, curve, live)
    if large:
        text += [f"## Best settings with ${large[0]:,}", "", *_ranking(large[1], live), "",
                 f"## What each setting does at ${large[0]:,}", "", *_effects(large[1]), ""]
    (out / "report.md").write_text("\n".join(text), encoding="utf-8")
    (out / "ranking.json").write_text(json.dumps({"small": small, "curves": curves, "large": large}, indent=1), encoding="utf-8")
