"""One parameter combination on the reduced tape, with the strategy's own engine and paper broker."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import shutil
import tempfile
import time
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import catalog  # first: puts the strategy's modules on the path
from czquant import Broker, Store, gapgate
from czquant.basket import Book
from czquant.kalshi_universe import KalshiUniverse
from czquant.paper import Paper
from paper_ws import settle_estimate
from runner import Trial
from tape_filter import Tape
from unwind import UnwindConfig

REFRESH = 600.0  # the trader's discovery interval
Row = dict[str, Any]
CATALOG, FRAME, LIFE, READY, BEAT = "catalog", "frame", "lifecycle", "ready", "heartbeat"


def _levels(sides: dict[str, int]) -> list[list[str]]:
    return [[p, f"{q / 100:.2f}"] for p, q in sides.items()]


class Script:
    """The tape as universe rows, built once per process and replayed by every trial."""

    def __init__(self, tape: Tape, start: float | None = None, stop: float | None = None):
        self.tape, self.series = tape, tape.series
        self.start = tape.start if start is None else start
        self.stop = tape.end if stop is None else stop
        self.stale = tape.stale
        self._ends = [a for a, _ in tape.stale]
        self.rows = list(self._build())

    def blocked(self, at: float) -> bool:
        i = bisect_right(self._ends, at) - 1
        return i >= 0 and at < self.stale[i][1]

    def _build(self) -> Iterator[Row]:
        tape = self.tape
        owner = {m["ticker"]: n for n, e in tape.events.items() for m in e["markets"]}
        books: dict[str, dict[str, dict[str, int]]] = {}
        shown: set[str] = set()    # events in the latest catalog
        wanted: set[str] = set()   # tickers a frame may name
        seq = 0

        def frame(at: float, ticker: str, kind: str, payload: Any) -> Row:
            nonlocal seq
            seq += 1
            if kind == "book":
                msg = {"market_ticker": ticker, "yes_dollars_fp": _levels(payload["yes"]),
                       "no_dollars_fp": _levels(payload["no"])}
                body = {"type": "orderbook_snapshot", "sid": 1, "seq": seq, "msg": msg}
            else:
                side, price, change = payload
                body = {"type": "orderbook_delta", "sid": 1, "seq": seq, "msg": {
                    "market_ticker": ticker, "side": side, "price_dollars": price, "delta_fp": f"{change / 100:.2f}"}}
            return {"kind": FRAME, "at": at, "frame": body}

        def quotes(event: Row) -> dict[str, tuple[str, str]]:
            out = {}
            for m in event["markets"]:
                b = books.get(m["ticker"])
                if b is not None:
                    bid, no = max(map(float, b["yes"]), default=0.0), max(map(float, b["no"]), default=0.0)
                    out[m["ticker"]] = (f"{bid:.4f}", f"{1 - no:.4f}")
            return out

        def refresh(at: float, opening: bool = False) -> Iterator[Row]:
            events = []
            for n, e in tape.events.items():
                if n not in shown and tape.entry.get(n, math.inf) > at:
                    continue
                now = catalog.as_of(e, at, quotes(e))
                if now is None:
                    continue
                active = {m["ticker"] for m in now["markets"] if m["status"] == "active"}
                if n not in shown and (not active or not active <= books.keys()):
                    continue
                shown.add(n)
                events.append(now)
            if not events:
                return
            yield {"kind": CATALOG, "at": at, "events": events, "series": tape.series}
            for e in events:
                for m in e["markets"]:
                    t = m["ticker"]
                    if m["status"] == "active" and t not in wanted:
                        wanted.add(t)
                        if t in books:
                            yield frame(at, t, "book", books[t])
            if opening:
                yield {"kind": READY, "at": at}

        def life() -> list[tuple[float, str, Row]]:
            out = []
            for e in tape.events.values():
                for m in e["markets"]:
                    for key, kind in (("open_time", "activated"), ("close_time", "determined"), ("settlement_ts", "settled")):
                        at = catalog.epoch(m.get(key))
                        if at is None or not self.start < at <= self.stop:
                            continue
                        msg = {"market_ticker": m["ticker"], "event_type": kind}
                        if kind == "settled":
                            if m.get("settlement_value_dollars") is None:
                                continue
                            msg.update(settlement_value_dollars=m["settlement_value_dollars"], result=m.get("result"))
                        out.append((at, m["ticker"], msg))
            return sorted(out, key=lambda x: x[:2])

        merged: list[tuple[float, int, Any]] = [(at, 1, (t, k, p)) for at, t, k, p in tape.rows]
        merged += [(at, 0, (t, msg)) for at, t, msg in life()]
        merged += [(b, 2, None) for _, b in tape.stale if self.start < b < self.stop]  # look again when the feed is current
        merged.sort(key=lambda r: r[:2])
        opened, due = False, self.start
        for at, kind, item in merged:
            if at > self.stop:
                break
            while at > due:
                before = len(shown)
                yield from refresh(due, not opened)
                opened = opened or len(shown) > before
                due += REFRESH
            if kind == 1:
                t, k, p = item
                if k == "book":
                    books[t] = {s: dict(v) for s, v in p.items()}
                elif t in books:
                    side, price, change = p
                    left = books[t][side].get(price, 0) + change
                    if left > 0:
                        books[t][side][price] = left
                    else:
                        books[t][side].pop(price, None)
                else:
                    continue
                if t in wanted:
                    yield frame(at, t, k, p)
            elif opened and kind == 0:
                t, msg = item
                if owner[t] in shown:
                    yield {"kind": LIFE, "at": at, "msg": msg}
            elif opened:
                yield {"kind": BEAT, "at": at}
        yield {"kind": BEAT, "at": self.stop}
        yield {"kind": BEAT, "at": self.stop + 1}

    def fresh(self) -> Iterator[Row]:
        """The rows, with catalogs copied: the universe writes statuses into them."""
        for row in self.rows:
            if row["kind"] == CATALOG:
                yield {**row, "events": [{**e, "markets": [{**m} for m in e["markets"]]} for e in row["events"]]}
            else:
                yield row


class Market(KalshiUniverse):
    """The stock universe; feed age comes from the full recording, not from the rows that were kept."""

    def __init__(self, script: Script):
        self.script = script
        info = {"start": script.rows[0]["at"], "end": script.stop + 1, "clock": {}}
        super().__init__(script.fresh(), info, None, None)
        self.stop = script.stop

    def snapshot(self, tickers: list[str]) -> dict[str, Book]:
        """As the stock method, without a round trip through strings."""
        out = {}
        for t in tickers:
            if t in self._received and self._markets[t]["status"] == "active":
                depth = self._depth.books[t]  # pyright: ignore[reportOptionalMemberAccess]
                yes = sorted([(float(p), float(q)) for p, q in depth["yes"].items()], reverse=True)
                asks = sorted([(round(1 - float(p), 6), float(q)) for p, q in depth["no"].items()])
                out[t] = Book(yes, asks, self._received[t])
        return out

    def lag(self) -> float | None:
        return math.inf if self.script.blocked(self.now()) else 0.0


@dataclass
class Gap:
    """One opportunity as this combination saw it, from its first qualifying quote."""
    event: str
    at: float
    net: float      # best quote under the per-event cap, ignoring cash
    capital: float
    apr: float
    days: float
    reasons: Counter = field(default_factory=Counter)


PRICE_REASONS = {"no_edge", "below_min_net", "below_risk_free", "below_min_apr", "above_max_apr", "capital_limit"}


class GridTrial(Trial):
    """The replay trial, keeping scan notes in memory instead of one ledger write each."""

    gaps: list[Gap]
    seen: Counter

    def _log_opp(self, q) -> None:
        if not hasattr(self, "gaps"):
            self.gaps, self.open = [], {}
        gap = Gap(q.event, self._now(), q.net, q.capital, q.apr, q.days)
        self.gaps.append(gap)
        self.open[q.event] = gap

    def _record_scan(self, event: str, reason: str) -> None:
        gap = getattr(self, "open", {}).get(event)
        if gap is None:
            return
        if event not in self.episodes and event not in self.opps:
            self.open.pop(event)
            return
        if reason in PRICE_REASONS:  # the gap still pays with the whole event limit, so it is the free cash
            reason = "too_little_cash"
        gap.reasons[reason] += 1
        q = self.opps.get(event)
        if q is not None and q.net > gap.net:
            gap.net, gap.capital, gap.apr = q.net, q.capital, q.apr


def _trades(events: list[Row], tape: Tape, closing: dict[str, tuple[float, float]]) -> list[Row]:
    """Each basket's own fills and what they pay, using the final result when it is known by now."""
    out: dict[str, Row] = {}
    for e in events:
        d = e["data"]
        if e["type"] != "transaction" or d["reason"] != "fill":
            continue
        c = d["context"]
        t = out.setdefault(c["trade_id"], {"event": c.get("event"), "at": datetime.fromisoformat(e["effective_at"]).timestamp(),
                                           "cash": 0.0, "net": {}, "bought": {}, "repairs": 0})
        if c.get("repair"):
            t["repairs"] += 1
        else:
            t.update({k: c[k] for k in ("side", "sets", "apr", "days", "expected_net", "pool") if k in c})
            t["legs"] = [leg["ticker"] for leg in c["intended_legs"]]
        t["cash"] += float(d["cash_delta"])
        for leg in d["legs"]:
            change = float(leg["quantity_delta"])
            if leg["side"] == "no":  # a NO contract is $1 less one YES
                t["cash"] += change
            t["net"][leg["market"]] = t["net"].get(leg["market"], 0.0) + (change if leg["side"] == "yes" else -change)
            if not c.get("repair"):
                q, paid = t["bought"].get(leg["market"], (0.0, 0.0))
                t["bought"][leg["market"]] = (q + change, paid - float(d["cash_delta"]))
    done = []
    for tid, t in out.items():
        legs, long = t["legs"], t["side"] == "long"
        markets = {m["ticker"]: m for m in tape.events[t["event"]]["markets"]}
        held = [abs(t["net"].get(x, 0.0)) for x in legs]
        sets = min(held)
        final = [markets[x].get("settlement_value_dollars") for x in legs]
        settled = all(v is not None for v in final)
        if settled:
            value = sum(t["net"].get(x, 0.0) * float(v) for x, v in zip(legs, final, strict=True))
            pays = max(catalog.epoch(markets[x].get("settlement_ts")) or t["at"] for x in legs)
        else:
            sign = 1 if long else -1
            value = sign * sets  # exactly one listed outcome pays
            for x in legs:
                rest = t["net"].get(x, 0.0) - sign * sets
                if rest:
                    bid, ask = closing.get(x, (0.0, 1.0))
                    value += rest * (bid if rest > 0 else ask)  # closed at the far side of the book
            pays = t["at"] + t["days"] * 86400
        cost = sum(paid / q * sets for q, paid in (t["bought"].get(x, (0.0, 0.0)) for x in legs) if q)
        gross = sum(paid for _, paid in t["bought"].values())
        profit = t["cash"] + value
        if settled and sets:
            by_set = sum(float(v) for v in final)
            carry = sets * (by_set if long else len(legs) - by_set) - cost
        else:
            carry = sets * (1 if long else len(legs) - 1) - cost if sets else 0.0
        done.append({"id": tid, "event": t["event"], "side": t["side"], "at": t["at"], "pays": max(pays, t["at"] + 1), "settled": settled,
                     "sets": sets, "wanted": t["sets"], "cost": round(cost, 4), "gross": round(gross, 4), "apr": t["apr"], "days": t["days"],
                     "expected": t["expected_net"], "profit": round(profit, 4), "carry": round(carry, 4),
                     "repairs": t["repairs"], "priority": t.get("pool") == "priority"})
    return done


def run(script: Script, capital: float, settings: Row, *, latency_ms: float = 76, survival: Row | None = None,
        scratch: Path | None = None) -> Row:
    """Replay one combination from a flat pool. Returns its baskets, gaps and block reasons."""
    logging.getLogger("czquant").setLevel(logging.ERROR)
    logging.getLogger("paper_ws").setLevel(logging.ERROR)
    began = time.perf_counter()
    root = Path(tempfile.mkdtemp(prefix="grid-", dir=scratch))
    market = Market(script)
    cfg = UnwindConfig(feed="replay", bankroll=capital, latency=latency_ms / 1000, confirm_seconds=0,
                       **{"miss_loss_frac": 0.024, **settings})
    market.advance()
    account = Store(root, effective_time=market.now)
    try:
        account.db.execute("PRAGMA synchronous=OFF")  # a throwaway ledger
        account.create_pool("trial", "kalshi", str(capital))
        broker = Broker(account, "trial", Paper(market, latency=0, fee_schedule=lambda m: market.series[m["series_ticker"]]))
        broker.start(Trial.strategy, "grid", {"capital": capital, "settings": settings})
        table = gapgate.SurvivalTable(survival, cfg.survival_prior) if survival else gapgate.SurvivalTable()
        cfg.start, cfg.stop = None, script.stop
        trial = GridTrial(market, broker, cfg, script.stop, None, table, {"events": [], "series": []})
        trial.gaps, trial.open = [], {}
        truncated = False
        try:
            asyncio.run(trial.replay())
        except EOFError:
            truncated = True
        closing = {}
        for lot in broker.state().lots.values():
            b = market.snapshot([lot["market"]]).get(lot["market"])
            if b is not None:
                closing[lot["market"]] = (b.yes_bids[0][0] if b.yes_bids else 0.0, b.yes_asks[0][0] if b.yes_asks else 1.0)
        trades = _trades(account.events("trial", kinds=("transaction",)), script.tape, closing)
        gaps = [{"event": g.event, "at": g.at, "net": g.net, "capital": g.capital, "apr": g.apr, "days": g.days,
                 "reasons": dict(g.reasons)} for g in trial.gaps]
    finally:
        account.close()
        shutil.rmtree(root, ignore_errors=True)
    return {"capital": capital, "settings": settings, "start": script.start, "stop": script.stop, "trades": trades,
            "gaps": gaps, "truncated": truncated, "halted": trial.halted, "seconds": round(time.perf_counter() - began, 2)}


def load_survival(path: Path) -> Row:
    return json.loads(path.read_text())


__all__ = ["Script", "run", "settle_estimate"]
