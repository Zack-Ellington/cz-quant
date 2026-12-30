"""Point-in-time event discovery for public Kalshi universe collection."""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import quote

from .kalshi import Kalshi

log = logging.getLogger(__name__)
Row = dict[str, Any]


def active_tickers(events: list[Row]) -> set[str]:
    return {m["ticker"] for e in events for m in e["markets"] if m["status"] == "active"}


def discover(api: Kalshi, previous: list[Row], stop: float | None = None) -> Row:
    """Collect mutually exclusive events before trading filters. Track admitted events through settlement."""
    tracked = {e["event_ticker"]: e for e in previous}
    events: dict[str, Row] = {}
    for event in api.pages("/events", "events", status="open", with_nested_markets="true", limit=200):
        if stop is not None and time.time() >= stop:
            raise TimeoutError("stop during discovery")
        ticker = event["event_ticker"]
        markets = event.get("markets") or []
        if ticker in tracked or (event.get("mutually_exclusive") and sum(m["status"] == "active" for m in markets) >= 2):
            events[ticker] = event
    for ticker in tracked.keys() - events.keys():
        if stop is not None and time.time() >= stop:
            raise TimeoutError("stop during settlement refresh")
        if all(m["status"] in {"settled", "finalized"} for m in tracked[ticker]["markets"]):
            events[ticker] = tracked[ticker]
        else:
            events[ticker] = api.get(f"/events/{quote(ticker, safe='')}", {"with_nested_markets": "true"})["event"]
    series = {s["ticker"]: {k: s[k] for k in ("ticker", "fee_multiplier", "fee_type") if k in s}
              for s in api.pages("/series", "series")}
    if not events or not series:
        raise ValueError("empty Kalshi catalog")
    symbols: set[str] = set()
    fees = {}
    for ticker, event in events.items():
        if event["event_ticker"] != ticker or not event["markets"]:
            raise ValueError("inconsistent Kalshi event")
        key = event["series_ticker"]
        if key not in series:
            series[key] = api.get(f"/series/{quote(key, safe='')}")["series"]
        fees[key] = series[key]
        for market in event["markets"]:
            if market["event_ticker"] != ticker or market["ticker"] in symbols:
                raise ValueError("duplicate or mismatched Kalshi market")
            symbols.add(market["ticker"])
            market["series_ticker"] = key
    members = list(events.values())
    log.info("discovery events=%d markets=%d active=%d series=%d", len(events), len(symbols),
             len(active_tickers(members)), len(fees))
    return {"kind": "catalog", "events": members, "series": fees}
