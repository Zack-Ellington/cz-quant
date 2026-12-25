"""Time every opportunity of one experiment, from the venue's book update to each leg's
result, so a failed execution shows where its time went.

One row per opportunity (a scan that selected a basket):
  kalshi_quiet_ms    how long each venue's book had gone without an update when the
  polymarket_quiet_ms scan read it (our clock)
  polymarket_feed_ms Polymarket US update time on its clock -> our receipt
  polymarket_transport_ms  of which: their clock -> recv() returned the raw message
                     (Polymarket publishing, network, socket queue)
  polymarket_parse_ms      of which: recv() -> book stored (our parse)
  scan_to_leg1_ms    book read -> first order sent (pricing, recheck, ledger write)
  leg1_ms, leg2_ms   order sent -> venue result (paper: the simulated venue latency)
  total_ms           book read -> last leg result
  edge_visible_ms    book read -> first later scan that no longer selected a basket
  outcome            filled_both, leg1_missed, leg2_missed (first leg unwound), or
                     rejected:<reason> when the recheck refused the basket

Read-only on the ledger. --follow appends new opportunities to --csv as they finish.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import statistics
import time
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from czquant.config import load_config

FIELDS = ["detected_at", "trade_id", "outcome", "recheck", "first_leg", "leg1_venue", "leg1_status",
          "leg2_venue", "leg2_status", "expected_net", "kalshi_quiet_ms", "polymarket_quiet_ms", "polymarket_feed_ms",
          "polymarket_transport_ms", "polymarket_parse_ms", "scan_to_leg1_ms", "leg1_ms", "leg1_to_leg2_ms", "leg2_ms", "unwind_ms", "total_ms",
          "edge_visible_ms"]
TERMINAL = {"filled", "canceled", "rejected", "failed", "dry_run"}


def ts(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def ms(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None else round((b - a) * 1000, 1)


def connect(path: str | Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=60)


def read(db: sqlite3.Connection, portfolios: Iterable[str], after: int = 0) -> list[dict[str, Any]]:
    """Orders, scans, rejects and basket results of these pools, in sequence order."""
    pools = list(portfolios)
    rows = db.execute(
        "SELECT sequence, portfolio_id, type, effective_at, data FROM events WHERE sequence > ? AND portfolio_id IN ("  # noqa: S608 -- only ? placeholders
        + ",".join("?" for _ in pools) + ") AND (type = 'order' OR (type = 'observation' AND "
        "json_extract(data, '$.kind') IN ('scan_complete', 'reject', 'basket_execution'))) ORDER BY sequence",
        [after, *pools]).fetchall()
    return [{"sequence": s, "portfolio": p, "type": t, "at": ts(at), "data": json.loads(d)} for s, p, t, at, d in rows]


def opportunities(events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Finished opportunities, and the sequence up to which every event was used. An
    opportunity is finished once a later scan no longer selected a basket."""
    scans = [e for e in events if e["type"] == "observation" and e["data"]["kind"] == "scan_complete"]
    orders: dict[str, dict[str, Any]] = {}
    for e in events:
        if e["type"] == "order":
            d = e["data"]
            if d.get("status") == "intent":
                orders[d["order"]["client_order_id"]] = {"intent": e, "done": None}
            elif d.get("client_order_id") in orders and d.get("status") in TERMINAL:
                orders[d["client_order_id"]]["done"] = e
    rows, used = [], 0
    pending: list[dict[str, Any]] = []  # order intents and rejects since the last selected scan
    for e in events:
        if e["type"] == "order" and e["data"].get("status") == "intent":
            pending.append(e)
            continue
        if e["type"] == "observation" and e["data"]["kind"] == "reject":
            pending.append(e)
            continue
        if not (e["type"] == "observation" and e["data"]["kind"] == "scan_complete" and e["data"].get("candidates")):
            continue
        # The scan record of a selected basket is written after its orders.
        later = [s for s in scans if s["sequence"] > e["sequence"] and not s["data"].get("candidates")]
        if not later:
            break
        rows.append(row(e, later[0], pending, orders))
        pending, used = [], e["sequence"]
    return rows, used


def row(scan: dict[str, Any], gone: dict[str, Any], pending: list[dict[str, Any]],
        orders: dict[str, dict[str, Any]]) -> dict[str, Any]:
    quote = scan["data"].get("quote") or {}
    read_at = ts(quote["kalshi_read_at"]) if quote.get("kalshi_read_at") else scan["at"]
    gone_quote = gone["data"].get("quote") or {}
    gone_at = ts(gone_quote["kalshi_read_at"]) if gone_quote.get("kalshi_read_at") else gone["at"]
    out: dict[str, Any] = dict.fromkeys(FIELDS)
    out.update(detected_at=datetime.fromtimestamp(read_at).astimezone().isoformat(timespec="milliseconds"),
               edge_visible_ms=ms(read_at, gone_at), expected_net=(scan["data"].get("basket") or {}).get("net"))
    books = quote.get("books") or {}
    kalshi = [b.get("execution_quote", {}).get("receive_age_seconds") for b in (books.get("kalshi") or {}).values()]
    us = (books.get("polymarket") or {}).get("execution_quote") or {}
    if kalshi and None not in kalshi:
        out["kalshi_quiet_ms"] = round(max(kalshi) * 1000, 1)
    if us.get("receive_age_seconds") is not None:
        out["polymarket_quiet_ms"] = round(us["receive_age_seconds"] * 1000, 1)
        if us.get("exchange_age_seconds") is not None:
            out["polymarket_feed_ms"] = round((us["exchange_age_seconds"] - us["receive_age_seconds"]) * 1000, 1)
    for key, field in (("transport_seconds", "polymarket_transport_ms"), ("parse_seconds", "polymarket_parse_ms")):
        if us.get(key) is not None:
            out[field] = round(us[key] * 1000, 1)
    rejects = [p for p in pending if p["type"] == "observation"]
    intents = [p for p in pending if p["type"] == "order" and not p["data"]["context"].get("repair")]
    unwinds = [p for p in pending if p["type"] == "order" and p["data"]["context"].get("repair")]
    if not intents:
        if rejects:
            data = rejects[-1]["data"]
            out["outcome"] = "rejected:" + ":".join(str(x) for x in (data.get("reason"), data.get("why")) if x)
            out["recheck"] = data.get("recheck")
            out["total_ms"] = ms(read_at, rejects[-1]["at"])
        else:
            out["outcome"] = "rejected:unrecorded"  # throttled, before every recheck refusal was recorded
        return out
    context = intents[0]["data"]["context"]
    out.update(trade_id=context.get("trade_id"), recheck=context.get("recheck"), first_leg=context.get("first_leg"),
               scan_to_leg1_ms=ms(read_at, intents[0]["at"]))
    last = intents[0]["at"]
    for n, intent in enumerate(intents[:2], 1):
        done = orders[intent["data"]["order"]["client_order_id"]]["done"]
        venue = "kalshi" if intent["data"]["order"]["ticker"].startswith("KX") else "polymarket_us"
        out[f"leg{n}_venue"], out[f"leg{n}_status"] = venue, done["data"]["status"] if done else "pending"
        out[f"leg{n}_ms"] = ms(intent["at"], done["at"]) if done else None
        if n == 2:
            out["leg1_to_leg2_ms"] = ms(last, intent["at"])
        last = done["at"] if done else intent["at"]
    if unwinds:
        done = orders[unwinds[-1]["data"]["order"]["client_order_id"]]["done"]
        out["unwind_ms"] = ms(unwinds[0]["at"], done["at"]) if done else None
    out["total_ms"] = ms(read_at, last)
    if out["leg1_status"] != "filled":
        out["outcome"] = "leg1_missed"
    elif out["leg2_status"] != "filled":
        out["outcome"] = "leg2_missed"
    else:
        out["outcome"] = "filled_both"
    return out


def summary(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "No finished opportunities yet."
    lines = [f"{len(rows)} opportunities: " + ", ".join(
        f"{k} {sum(r['outcome'] == k for r in rows)}" for k in sorted({r["outcome"] for r in rows}))]
    for field in ("kalshi_quiet_ms", "polymarket_quiet_ms", "polymarket_feed_ms", "polymarket_transport_ms", "polymarket_parse_ms", "scan_to_leg1_ms", "leg1_ms", "leg1_to_leg2_ms", "leg2_ms", "total_ms",
                  "edge_visible_ms"):
        for outcome in sorted({r["outcome"] for r in rows}):
            values = [r[field] for r in rows if r["outcome"] == outcome and r[field] is not None]
            if values:
                lines.append(f"  {field:<17} {outcome:<28} n={len(values):<3} median {statistics.median(values):8.1f}"
                             f"  max {max(values):8.1f}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", required=True, help="experiment config with portfolio ID or archived pool mapping")
    p.add_argument("--csv", help="append one row per finished opportunity here")
    p.add_argument("--since", default="", help="only opportunities recorded after this ISO time")
    p.add_argument("--follow", type=float, help="keep running, checking every N seconds")
    a = p.parse_args(argv)
    portfolio = load_config(a.config)["portfolio"]
    db = connect(Path(os.environ["STRATEGY_RUNS_DIR"]) / "accounting.sqlite3")
    if isinstance(portfolio, dict):
        pools = list(portfolio.values())
    else:
        group = db.execute("SELECT pools FROM reporting_portfolios WHERE id=?", (portfolio,)).fetchone()
        if group is None:
            p.error(f"unknown portfolio {portfolio}")
        pools = json.loads(group[0])
    after = 0
    if a.since:
        found = db.execute("SELECT min(sequence) FROM events WHERE recorded_at >= ?", [a.since]).fetchone()[0]
        after = (found or 1) - 1
    seen: list[dict[str, Any]] = []
    while True:
        rows, used = opportunities(read(db, pools, after))
        if rows and a.csv:
            new = not Path(a.csv).exists()
            with open(a.csv, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, FIELDS)
                if new:
                    w.writeheader()
                w.writerows(rows)
        seen += rows
        after = max(after, used)
        if a.follow is None:
            print(summary(seen))
            return
        time.sleep(a.follow)


if __name__ == "__main__":
    main()
