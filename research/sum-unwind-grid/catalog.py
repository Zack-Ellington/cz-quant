"""Market details the old tape lacks: membership, rules, dates, fees and results.

The tape recorder of PR 57 stored books only. Kalshi's public API still serves every event
that was open during the tape, including those settled since. `as_of` turns today's record
into what was known at a past time: a result, a payout or a market created later is hidden
until it happened.

Two fields can only be read as they are now: `expected_expiration_time` and the rules text.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import strategy_path  # noqa: F401  (before the strategy's modules)
from classifier import CANDIDATE_REASON, EXHAUSTIVE, UNKNOWN, classify
from paper_ws import EXCLUDE_SERIES

BASE = "https://external-api.kalshi.com/trade-api/v2"
KEEP = ("ticker", "event_ticker", "open_time", "close_time", "created_time", "expected_expiration_time",
        "latest_expiration_time", "settlement_timer_seconds", "settlement_ts", "settlement_value_dollars", "result",
        "status", "strike_type", "floor_strike", "cap_strike", "yes_sub_title", "title", "rules_primary",
        "rules_secondary", "notional_value_dollars", "market_type")
Row = dict[str, Any]


def epoch(value: str | None) -> float | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else None


def tradable(event: Row) -> bool:
    """Could the trader ever enter this event? Results are blanked: they were unknown then."""
    if not event.get("mutually_exclusive") or len(event.get("markets") or []) < 2:
        return False
    if re.search(EXCLUDE_SERIES, event.get("series_ticker") or ""):
        return False
    start = min((m.get("open_time") or m.get("created_time") or "9" for m in event["markets"]))
    blank = {**event, "markets": [{**m, "result": ""} for m in event["markets"]]}
    cls, why = classify(blank, datetime.fromisoformat(start.replace("Z", "+00:00")) if start != "9" else None)
    return cls in (EXHAUSTIVE, UNKNOWN) and why != CANDIDATE_REASON


def slim(event: Row) -> Row:
    return {**{k: event.get(k) for k in ("event_ticker", "series_ticker", "title", "category", "mutually_exclusive")},
            "markets": [{k: m[k] for k in KEEP if k in m} for m in event["markets"]]}


def fetch(since: float, pause: float = 0.4) -> Row:
    """Every tradable event with a market closing after `since`, plus series fees. Public reads only."""
    events: dict[str, Row] = {}
    with httpx.Client(base_url=BASE, timeout=60) as http:
        def get(path: str, **params) -> Row:
            for attempt in range(8):
                try:
                    r = http.get(path, params=params)
                    if r.status_code == 200:
                        return r.json()
                    if r.status_code not in (429, 500, 502, 503, 504):
                        r.raise_for_status()
                except httpx.TransportError:
                    if attempt == 7:
                        raise
                time.sleep(2 ** attempt)
            raise RuntimeError(f"Kalshi kept refusing {path}")

        for status in ("open", "closed", "settled"):
            cursor, pages, seen = None, 0, 0
            while True:
                extra = {"cursor": cursor} if cursor else {}
                if status != "open":
                    extra["min_close_ts"] = int(since)
                data = get("/events", status=status, with_nested_markets="true", limit=200, **extra)
                for e in data["events"]:
                    seen += 1
                    if tradable(e):
                        events[e["event_ticker"]] = slim(e)
                pages, cursor = pages + 1, data.get("cursor")
                if not cursor:
                    break
                time.sleep(pause)
            print(f"{status}: {seen} events in {pages} pages, {len(events)} tradable so far", flush=True)
        series = {s["ticker"]: {k: s[k] for k in ("ticker", "fee_multiplier", "fee_type") if k in s}
                  for s in get("/series")["series"]}
    used = {e["series_ticker"] for e in events.values()}
    return {"fetched_at": time.time(), "since": since, "events": events,
            "series": {k: v for k, v in series.items() if k in used}}


def status_at(m: Row, at: float) -> str | None:
    """The market's status at `at`, or None if it did not exist yet."""
    created = epoch(m.get("created_time")) or epoch(m.get("open_time")) or 0.0
    if created > at:
        return None
    if (epoch(m.get("open_time")) or 0.0) > at:
        return "initialized"
    settled = epoch(m.get("settlement_ts"))
    if settled is not None and settled <= at and m.get("settlement_value_dollars") is not None:
        return "finalized"
    closes = epoch(m.get("close_time"))
    return "determined" if closes is not None and closes <= at else "active"


def changes(m: Row) -> list[float]:
    """Times at which `status_at` can change."""
    return [t for t in (epoch(m.get(k)) for k in ("created_time", "open_time", "close_time", "settlement_ts")) if t]


def as_of(event: Row, at: float, quotes: dict[str, tuple[str, str]] | None = None) -> Row | None:
    """The event as the API would have shown it at `at`; quotes maps ticker to (yes bid, yes ask) in dollars."""
    members = []
    for m in event["markets"]:
        status = status_at(m, at)
        if status is None:
            continue
        row = {**m, "status": status, "series_ticker": event["series_ticker"]}
        if status != "finalized":
            row.update(result="", settlement_value_dollars=None)
        if quotes is not None and m["ticker"] in quotes:
            row["yes_bid_dollars"], row["yes_ask_dollars"] = quotes[m["ticker"]]
        members.append(row)
    return {**event, "markets": members} if members else None


def load(path: Path) -> Row:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--since", required=True, help="UTC start of the tape, ISO")
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    data = fetch(datetime.fromisoformat(a.since).replace(tzinfo=UTC).timestamp())
    tmp = a.out.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(data, f)
    tmp.replace(a.out)
    print(f"{len(data['events'])} events, {sum(len(e['markets']) for e in data['events'].values())} markets, "
          f"{len(data['series'])} series -> {a.out}")


if __name__ == "__main__":
    main()
