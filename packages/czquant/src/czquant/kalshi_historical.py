"""Pinned public Kalshi candles presented as an assumed-depth universe replay."""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import os
from collections.abc import Iterator
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from .kalshi import Kalshi
from .kalshi_market import window
from .kalshi_universe import KalshiUniverse

Row = dict[str, Any]
MODEL = "historical-candles-v1"


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def assumptions(value: Any) -> Row:
    """Validate and normalize the explicit synthetic liquidity assumptions."""
    if not isinstance(value, dict) or set(value) != {"depth_per_side", "quote_max_age_seconds", "replenish"}:
        raise ValueError("historical_api requires depth_per_side, quote_max_age_seconds and replenish assumptions")
    for key in ("depth_per_side", "quote_max_age_seconds"):
        if type(value[key]) not in (int, float) or not math.isfinite(value[key]) or value[key] <= 0:
            raise ValueError(f"{key} must be finite and positive")
    if value["replenish"] != "each_candle":
        raise ValueError("replenish must be each_candle")
    return {**value, "depth_per_side": float(value["depth_per_side"]),
            "quote_max_age_seconds": float(value["quote_max_age_seconds"])}


def epoch(value: str) -> float:
    date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if date.utcoffset() is None:
        raise ValueError("historical timestamp requires UTC offset")
    return date.timestamp()


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat()


def _save(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f".{os.getpid()}.tmp")
    temp.write_text(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False))
    temp.replace(path)


class PublicAPI(Protocol):
    def get(self, path: str, params: Any = None) -> Row: ...


class Download:
    """Cache successful public responses per window and verify them on every reuse."""

    def __init__(self, path: Path, api: PublicAPI):
        self.path, self.api = path, api

    def get(self, route: str, params: Row | None = None) -> Row:
        request = {"route": route, "params": params or {}}
        path = self.path / (digest(request) + ".json")
        if path.exists():
            saved = json.loads(path.read_text())
            if saved["request"] != request or saved["sha256"] != digest(saved["response"]):
                raise ValueError("historical response cache checksum mismatch")
            return saved["response"]
        result = self.api.get(route, params)
        _save(path, {"request": request, "response": result, "sha256": digest(result)})
        return result

    def pages(self, route: str, key: str, **params: Any) -> Iterator[Row]:
        cursors = set()
        while True:
            response = self.get(route, params)
            yield from response[key]
            cursor = response.get("cursor")
            if not cursor:
                break
            if cursor in cursors:
                raise ValueError("repeated historical pagination cursor")
            cursors.add(cursor)
            params["cursor"] = cursor


def prepare(start: Any, stop: Any, model: Any, events: Any = None) -> tuple[Path, KalshiUniverse]:
    """Fetch or reuse a pinned window and return its synthetic market source."""
    first, last = window(start, stop)
    if first is None or last is None or first >= last or last > datetime.now(UTC).timestamp():
        raise ValueError("historical_api requires a completed start/stop window")
    policy = assumptions(model)
    if events is not None and (not isinstance(events, list) or not events or
                              not all(isinstance(e, str) and e.strip() for e in events)):
        raise ValueError("market.events requires a nonempty list of event tickers")
    selection = sorted(set(events)) if events is not None else None
    api = Kalshi(authenticated=False)
    root = Path(os.environ.get("STRATEGY_RUNS_DIR", str(Path.home() / ".czquant" / "runs"))).expanduser()
    request = {"version": 1, "base": api.base, "start": first, "stop": last, "events": selection}
    path = root.resolve() / "historical-api" / digest(request) / "input.json"
    try:
        if not path.exists():
            download = Download(path.parent / "responses", api)
            data = _fetch(download, request)
            _save(path, {"data": data, "sha256": digest(data)})
    finally:
        api.http.close()
    return path, replay(path, policy)


def _fetch(api: Download, request: Row) -> Row:
    first, last = request["start"], request["stop"]
    cutoff = epoch(api.get("/historical/cutoff")["market_settled_ts"])
    if request["events"] is None:
        candidates = api.pages("/events", "events", limit=200, min_close_ts=int(first))
    else:
        candidates = (api.get(f"/events/{quote(t, safe='')}")["event"] for t in request["events"])
    events, fees, candles = [], {}, {}
    excluded = {}
    for event in candidates:
        key = event["event_ticker"]
        if not event.get("mutually_exclusive"):
            excluded[key] = "not_mutually_exclusive"
            continue
        members = {}
        for route in ("/historical/markets", "/markets"):
            for market in api.pages(route, "markets", event_ticker=key, limit=1000):
                members[market["ticker"]] = market
        if len(members) < 2:
            excluded[key] = "incomplete_membership"
            continue
        try:
            overlaps = any(epoch(m["open_time"]) < last and epoch(m["close_time"]) > first for m in members.values())
            for m in members.values():
                epoch(m["open_time"])
                epoch(m["close_time"])
        except (KeyError, ValueError, TypeError):
            excluded[key] = "missing_lifecycle"
            continue
        if not overlaps:
            continue
        series = event["series_ticker"]
        if series not in fees:
            fees[series] = {"retrieved_at": datetime.now(UTC).timestamp(), "current": api.get(f"/series/{quote(series, safe='')}")["series"],
                            "changes": api.get("/series/fee_changes", {"series_ticker": series,
                                                                      "show_historical": "true"})["series_fee_change_arr"]}
        for ticker, m in members.items():
            settled = epoch(m["settlement_ts"]) if m.get("settlement_ts") else math.inf
            route = (f"/historical/markets/{quote(ticker, safe='')}/candlesticks" if settled < cutoff else
                     f"/series/{quote(series, safe='')}/markets/{quote(ticker, safe='')}/candlesticks")
            rows = {}
            begin = max(int(first) // 60 * 60, int(epoch(m["open_time"])))
            end = min(math.ceil(last), math.ceil(epoch(m["close_time"])))
            for chunk in range(begin, end, 4999 * 60):
                response = api.get(route, {"start_ts": chunk, "end_ts": min(end, chunk + 4999 * 60), "period_interval": 1})
                for row in response["candlesticks"]:
                    at = row["end_period_ts"]
                    if at in rows and rows[at] != row:
                        raise ValueError("conflicting historical candles")
                    if begin <= at < last:
                        rows[at] = row
            candles[ticker] = [rows[t] for t in sorted(rows)]
        events.append({**event, "markets": list(members.values())})
    if not events:
        raise ValueError("no historical events with complete lifecycle metadata in window")
    return {**request, "events": events, "fees": fees, "candles": candles,
            "coverage": {"events": len(events), "markets": len(candles), "excluded": excluded,
                         "empty_markets": sorted(t for t, c in candles.items() if not c),
                         "metadata_policy": "retrieved_rules_with_dated_lifecycle",
                         "fee_policy": "dated_changes_else_current_assumed",
                         "assumed_current_fee_series": sorted(s for s, f in fees.items() if not any(epoch(c["scheduled_ts"]) <= f["retrieved_at"] for c in f["changes"])),
                         "candle_rows": sum(len(rows) for rows in candles.values())}}


class HistoricalUniverse(KalshiUniverse):
    """A synthetic universe whose quotes also expire at arbitrary arrival and cutoff times."""

    def book(self, ticker: str) -> Row:
        raw = super().book(ticker)
        if raw and self.now() - self.received(ticker) >= self.info["assumptions"]["quote_max_age_seconds"]:
            return {}
        return raw


def replay(path: Path, model: Any) -> KalshiUniverse:
    """Verify pinned inputs and reconstruct synthetic observations without network access."""
    policy = assumptions(model)
    saved = json.loads(path.read_text())
    data = saved["data"]
    if saved["sha256"] != digest(data):
        raise ValueError("historical input checksum mismatch")
    first, last = data["start"], data["stop"]
    info = {"start": first, "end": last, "complete": True, "sha256": saved["sha256"],
            "manifest_sha256": digest({"data": saved["sha256"], "assumptions": policy, "model": MODEL}),
            "environment": data["base"], "clock": {}, "interval_ms": 60000,
            "execution_model": MODEL, "assumptions": policy, "coverage": data["coverage"]}
    return HistoricalUniverse(observations(data, policy), info, stamp(first), stamp(last))


def _fee(schedule: Row, at: float) -> Row:
    changes = sorted((c for c in schedule["changes"] if epoch(c["scheduled_ts"]) <= schedule.get("retrieved_at", math.inf)),
                     key=lambda c: epoch(c["scheduled_ts"]))
    applicable = [c for c in changes if epoch(c["scheduled_ts"]) <= at]
    if applicable:
        return applicable[-1]
    if changes and epoch(changes[0]["scheduled_ts"]) > at:
        raise ValueError("fee history does not establish the schedule before its first change")
    return schedule["current"]


def _market(raw: Row, at: float, candle: Row | None) -> Row:
    fields = ("ticker", "event_ticker", "market_type", "title", "yes_sub_title", "no_sub_title", "open_time",
              "created_time", "expected_expiration_time", "latest_expiration_time", "settlement_timer_seconds",
              "notional_value_dollars", "settlement_bounds_type", "rules_primary", "rules_secondary", "strike_type",
              "floor_strike", "cap_strike", "custom_strike", "price_ranges", "price_level_structure")
    market = {k: raw[k] for k in fields if k in raw}
    opened, closed = epoch(raw["open_time"]), epoch(raw["close_time"])
    market["status"] = "active" if opened <= at < closed else "inactive"
    if closed <= at:
        market["close_time"] = raw["close_time"]
    if raw.get("settlement_ts") and epoch(raw["settlement_ts"]) <= at:
        if raw.get("settlement_value_dollars") is not None:
            market.update(status="settled", settlement_ts=raw["settlement_ts"],
                          settlement_value_dollars=raw["settlement_value_dollars"], result=raw.get("result"))
    for side in ("bid", "ask"):
        values = (candle or {}).get(f"yes_{side}") or {}
        value = values.get("close_dollars", values.get("close"))
        market[f"yes_{side}_dollars"] = value
    return market


def observations(data: Row, policy: Row) -> Iterator[Row]:
    """Emit complete catalogs and synthetic snapshots in candle-close order, with explicit expiries."""
    first, last = data["start"], data["stop"]
    age, depth = policy["quote_max_age_seconds"], str(policy["depth_per_side"])
    updates: list[tuple[float, str, Row | None]] = []
    lifecycle = {first, last}
    for event in data["events"]:
        for m in event["markets"]:
            for field in ("open_time", "close_time", "settlement_ts"):
                if m.get(field) and first < epoch(m[field]) < last:
                    lifecycle.add(epoch(m[field]))
    for schedule in data["fees"].values():
        lifecycle.update(epoch(c["scheduled_ts"]) for c in schedule["changes"] if first < epoch(c["scheduled_ts"]) < last)
    for ticker, candles in data["candles"].items():
        for c in candles:
            at = c["end_period_ts"]
            if type(at) is not int or at % 60:
                raise ValueError("invalid candle end timestamp")
            if at < first or at >= last:
                continue
            updates.append((at, ticker, c))
            if at + age < last:
                lifecycle.add(at + age)
    heapq.heapify(updates)
    moments = iter(sorted(lifecycle))
    deadline = next(moments, None)
    quotes: dict[str, Row] = {}
    previous: dict[str, Row] = {}
    seq = 0
    ready = False
    while updates or deadline is not None:
        at = min(updates[0][0] if updates else math.inf, deadline if deadline is not None else math.inf)
        if deadline == at:
            deadline = next(moments, None)
        refreshed = set()
        while updates and updates[0][0] == at:
            _, ticker, candle = heapq.heappop(updates)
            if candle is not None:
                quotes[ticker] = candle
                refreshed.add(ticker)
        current = {t: c for t, c in quotes.items() if at - c["end_period_ts"] < age}
        events = []
        for raw in data["events"]:
            event = {k: raw[k] for k in ("event_ticker", "series_ticker", "title", "category", "mutually_exclusive") if k in raw}
            event["markets"] = [_market(m, at, current.get(m["ticker"])) for m in raw["markets"]
                                if epoch(m.get("created_time", m["open_time"])) <= at]
            if event["markets"]:
                events.append(event)
        fees = {s: _fee(f, at) for s, f in data["fees"].items()}
        yield {"kind": "catalog", "at": at, "events": deepcopy(events), "series": fees}
        for event in events:
            for market in event["markets"]:
                ticker = market["ticker"]
                if market["status"] != "active" and ticker not in previous:
                    continue
                book: Row = {}
                for side in ("bid", "ask"):
                    price = market[f"yes_{side}_dollars"]
                    if price is not None:
                        p = float(price)
                        if not math.isfinite(p) or not 0 <= p <= 1:
                            raise ValueError("invalid historical quote price")
                        if 0 < p < 1 and market["status"] == "active":
                            book["yes_dollars_fp" if side == "bid" else "no_dollars_fp"] = [[str(p if side == "bid" else round(1-p, 6)), depth]]
                bid, ask = market["yes_bid_dollars"], market["yes_ask_dollars"]
                if bid is not None and ask is not None and float(bid) > float(ask):
                    book = {}
                if ticker not in previous or previous[ticker] != book or ticker in refreshed:
                    seq += 1
                    yield {"kind": "frame", "at": at, "frame": {"type": "orderbook_snapshot", "sid": 1, "seq": seq,
                           "msg": {"market_ticker": ticker, **book}}}
                    previous[ticker] = book
        if not ready:
            yield {"kind": "ready", "at": at}
            ready = True
        yield {"kind": "heartbeat", "at": at}
