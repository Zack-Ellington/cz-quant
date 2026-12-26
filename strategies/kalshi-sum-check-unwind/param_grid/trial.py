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
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any

from czquant import Broker, Store, gapgate
from czquant.basket import reconcile_lots
from czquant.kalshi_universe import KalshiUniverse
from czquant.paper import Paper
from feeds import OrderBookStore
from pricing import Book
from runner import Trial
from unwind import UnwindConfig

from param_grid import catalog
from param_grid.tape_filter import Tape

log = logging.getLogger("param_grid")
REFRESH = 600.0  # the trader's discovery interval
Row = dict[str, Any]
CATALOG, FRAME, LIFE, READY, BEAT = "catalog", "frame", "lifecycle", "ready", "heartbeat"


@cache
def _price(text: str) -> tuple[Decimal, float]:
    return Decimal(text), float(text)


@cache
def _size(hundredths: int) -> tuple[Decimal, float]:
    return Decimal(f"{hundredths / 100:.2f}"), float(f"{hundredths / 100:.2f}")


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
        books: dict[str, dict[str, dict[str, int]]] = {}
        shown: set[str] = set()    # events in the latest catalog
        listed: set[str] = set()   # and their markets: one created since is unknown until the next refresh
        wanted: set[str] = set()   # tickers a frame may name

        def frame(at: float, ticker: str, kind: str, payload: Any) -> Row:
            # Whole hundredths of a contract, as (side, price, size now) after this update.
            if kind == "book":
                return {"kind": FRAME, "at": at, "ticker": ticker, "book": payload}
            side, price, _ = payload
            return {"kind": FRAME, "at": at, "ticker": ticker, "level": (side, price, books[ticker][side].get(price, 0))}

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
                listed.update(m["ticker"] for m in now["markets"])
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
                            yield frame(at, t, "book", {s: dict(v) for s, v in books[t].items()})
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
                if t in listed:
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
        self.plain: dict[str, dict[str, dict[float, float]]] = {}  # the same depth in floats
        info = {"start": script.rows[0]["at"], "end": script.stop + 1, "clock": {}}
        super().__init__(script.fresh(), info, None, None)
        self.stop = script.stop

    def _apply(self, row: Row) -> None:
        """Book updates come parsed; everything else takes the stock path."""
        if row["kind"] != FRAME:
            super()._apply(row)
            return
        if self._depth is None:
            raise ValueError("missing catalog")
        t, exact = row["ticker"], self._depth.books
        if "book" in row:
            sides = row["book"]
            exact[t] = {s: {_price(p)[0]: _size(q)[0] for p, q in v.items()} for s, v in sides.items()}
            self.plain[t] = {s: {_price(p)[1]: _size(q)[1] for p, q in v.items()} for s, v in sides.items()}
        else:
            side, price, size = row["level"]
            (p, fp), levels, plain = _price(price), exact[t][side], self.plain[t][side]
            if size:
                levels[p], plain[fp] = _size(size)
            else:
                levels.pop(p, None)
                plain.pop(fp, None)
        self._received[t] = row["at"]
        self.changed.add(t)
        if t in self._unseen:
            self._unseen.remove(t)
            if not self._unseen:
                self.discovery = True
                self.refresh = None

    def depth(self, ticker: str) -> dict[str, dict[Decimal, Decimal]]:
        """What `book` would show, unformatted."""
        if self._depth is None or not self.tradable(ticker):
            return {"yes": {}, "no": {}}
        return self._depth.books[ticker]

    def tradable(self, ticker: str) -> bool:
        return ticker in self._received and self._markets[ticker]["status"] == "active"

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


class CachedStore(OrderBookStore):
    """Parses a book once per change; depth our own fills used always takes the stock path."""

    def __init__(self, stock: OrderBookStore):
        super().__init__(stock.on_update, stock.refill_seconds, now=stock.now)
        self.__dict__.update(stock.__dict__)
        self.parsed: dict[str, Book] = {}

    def book(self, ticker: str) -> Book | None:
        if self.consumed.get(ticker):
            return super().book(ticker)
        if ticker not in self.parsed or ticker not in self.books:
            found = super().book(ticker)
            if found is None:
                return None
            self.parsed[ticker] = found
        return self.parsed[ticker]

    def share(self, ticker: str, live: dict[str, dict[float, float]] | None, received: float) -> None:
        """The stock snapshot, on the market's live levels: nothing here writes to them, and
        nothing reads them between the market's advance and this call."""
        self.parsed.pop(ticker, None)
        if live is None:
            self.books.pop(ticker, None)
            return
        book = self.books[ticker]
        book.yes, book.no = live["yes"], live["no"]
        book.top_yes, book.top_no = max(book.yes, default=0.0), max(book.no, default=0.0)
        book.moved = True
        book.updated = book.snapshot_at = received
        self._changed(ticker)


class GridTrial(Trial):
    """The replay trial, keeping scan notes in memory instead of one ledger write each."""

    gaps: list[Gap]

    def __init__(self, *args: Any, **kw: Any):
        super().__init__(*args, **kw)
        self.gaps, self.open = [], {}
        self.halts: list[str] = []
        self.store: CachedStore = CachedStore(self.store)
        self.used: tuple[int, dict[str, list[tuple[str, Decimal, float | None]]]] = (-1, {})

    def _snapshot(self, tickers: list[str]) -> None:
        market = self.market
        if not isinstance(market, Market):
            raise TypeError("the grid replays its own market")
        for t in tickers:
            live = market.tradable(t)
            self.store.share(t, market.plain[t] if live else None, market.received(t) if live else 0.0)

    def _universe_poll(self, market: KalshiUniverse) -> None:
        """The stock step without its ledger pass when that would change nothing."""
        if not isinstance(market, Market) or market.discovery or self._depth_due(market):
            super()._universe_poll(market)
            return
        tracked, self._tracked = self._tracked, set()
        try:
            super()._universe_poll(market)
        finally:
            self._tracked = tracked

    async def reconcile(self) -> list[Row]:
        """The stock step, leaving out legs nobody bids for. It would book a dead order for each of
        them every minute, and each order check rereads them all: hours for a long replay."""
        return await reconcile_lots(self.broker.state().lots, self._held_trades(), slippage=self.cfg.unwind_slippage,
                                    held=lambda o: self._held(o) if self._buyer(o) else Decimal(0),
                                    submit=self.submit_legs, observe=self.broker.observe, logger=log)

    def _buyer(self, order: Row) -> bool:
        market, limit = self.market, Decimal(order["price"])
        if not isinstance(market, Market):
            return True
        side = "no" if order["side"] == "bid" else "yes"
        used: dict[Decimal, Decimal] = {}
        if self.account.db.execute("SELECT 1 FROM sqlite_master WHERE name='consumed'").fetchone():
            used = {Decimal(p): Decimal(q) for p, q in self.account.db.execute(
                "SELECT price, quantity FROM consumed WHERE market=? AND side=?", (order["ticker"], side))}
        return any(size > used.get(price, 0) and (1 - price <= limit if side == "no" else price >= limit)
                   for price, size in market.depth(order["ticker"])[side].items())

    def _depth_due(self, market: Market) -> bool:
        """Has a price whose depth our fills used left the book, returned, or been gone 5 minutes?"""
        db = self.account.db
        if self.used[0] != db.total_changes:
            rows: dict[str, list[tuple[str, Decimal, float | None]]] = {}
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='consumed'").fetchone():
                for name, side, price, absent in db.execute("SELECT market, side, price, absent_since FROM consumed"):
                    rows.setdefault(name, []).append((side, Decimal(price), absent))
            self.used = (db.total_changes, rows)
        for t in self.used[1].keys() & market.changed:
            depth = market.depth(t)
            for side, price, absent in self.used[1][t]:
                if (absent is not None) if price in depth[side] else (absent is None or market.now() - absent >= 300):
                    return True
        return False

    def halt(self, reason: str) -> None:
        """Counted, not obeyed: live, a person reviews and clears it, and a grid cell that
        stopped at its first loss would say nothing about the rest of the tape."""
        self.halts.append(reason)

    def _log_opp(self, q) -> None:
        gap = Gap(q.event, self._now(), q.net, q.capital, q.apr, q.days)
        self.gaps.append(gap)
        self.open[q.event] = gap

    def _record_scan(self, event: str, reason: str) -> None:
        gap = self.open.get(event)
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
    log.setLevel(logging.ERROR)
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
            "gaps": gaps, "truncated": truncated, "halts": len(trial.halts), "seconds": round(time.perf_counter() - began, 2)}


def load_survival(path: Path) -> Row:
    return json.loads(path.read_text())


