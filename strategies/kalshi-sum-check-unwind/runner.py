"""Replay one monitored Kalshi event into a fresh, isolated paper allocation."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import subprocess
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path

from czquant import Broker, Store
from czquant.basket import classify
from czquant.config import load_config
from czquant.kalshi_market import KalshiMarket
from czquant.monitor import market_pass
from czquant.paper import Paper
from czquant.store import encode
from feeds import OrderBookStore
from paper_ws import GIT, REPO_ROOT, Quote
from unwind import UnwindConfig, UnwindEngine


class TrialLog:
    def __init__(self, broker: Broker):
        self.broker = broker

    def write(self, event_type: str, **fields):
        self.broker.observe(event_type, fields)


class Trial(UnwindEngine):
    def __init__(self, market: KalshiMarket, broker: Broker, cfg: UnwindConfig, end: float):
        self.end = end
        self.market = market
        self.cfg = cfg
        self.broker = broker
        self.account = broker.store
        self.ledger = TrialLog(broker)
        self.store = OrderBookStore(now=market.now)
        self.approvals = {"events": set(), "series": set()}
        self.samples = 0
        self._init_state(cfg)

    def _now(self) -> float:
        return self.market.now()

    def _poll(self):
        market = self.market
        status = market_pass(self.account, market)
        if status["errors"]:
            raise ValueError(f"incomplete market evidence: {status['errors']}")
        self.samples += 1
        self._resume()
        books = market.snapshot(list(market.tickers))
        for ticker, b in books.items():
            self.store.snapshot(ticker, b.yes_bids, [(round(1-p, 6), n) for p, n in b.yes_asks], received=b.received)
        members = [market.market(t) for t in market.tickers]
        event = {**market.event, "markets": members}
        self.universe, _ = self._select_events([event], {event["series_ticker"]: market.series})
        if any(m["status"] != "active" for m in members):
            self.universe.clear()

    async def _advance(self, seconds: float):
        at = self._now() + seconds
        while (upcoming := self.market.next_at()) is not None and upcoming <= at:
            self.market.advance()
            self._poll()
        self.market.advance_to(at)

    async def _wait(self, seconds: float):
        await self._advance(seconds + self.cfg.latency)

    async def submit_legs(self, orders: list, context: dict) -> list:
        return [self.broker.submit(order, context) for order in orders]

    async def _dispatch(self, r: Quote, timing, detected, trade_id, context, orders):
        orders, refused = self.broker.record_basket(orders, context)
        if refused:
            self.cooldown_until[r.event] = self._now() + self.cfg.cooldown
            return {"trade_id": trade_id, "refused": refused}
        await self._advance(self.cfg.latency)
        results = [self.broker.send_recorded(order) for order in orders]
        results, outcomes, failure = classify(orders, results)
        self.broker.observe("basket_execution", {"context": context, "outcomes": outcomes,
                                               "timing_ms": {"arrival": self.cfg.latency * 1000}})
        if failure is not None:
            raise failure
        if len({Decimal(o["filled"]) for o in outcomes}) > 1:
            await self.repair(r, context, orders, results)
        self._resume()
        missed = any(o["status"] != "filled" for o in outcomes)
        self.cooldown_until[r.event] = self._now() + (self.cfg.miss_cooldown if missed else self.cfg.cooldown)
        return {"trade_id": trade_id, "outcomes": outcomes}

    async def _scan(self) -> float | None:
        event = self.market.event["event_ticker"]
        cfg = self.cfg
        q, why = self.evaluate(event, max_capital=cfg.bankroll * cfg.max_event_frac)
        if not q:
            self.episodes.pop(event, None)
            self.broker.observe("scan_complete", {"event": event, "reason": why})
            return None
        if event not in self.episodes or self.episodes[event]["side"] != q.side:
            self.episodes[event] = {"start": self._now(), "side": q.side}
            self._log_opp(q)
        start = self.episodes[event]["start"]
        age = self._now() - start
        if self._now() >= start + cfg.min_gap_age:
            age = max(age, cfg.min_gap_age)
        reason, wait = self._entry_check(q, age, self.market.lag())
        reason = self.halted or self._risk_block(event) or reason
        if not reason and self.store.skew(self.universe[event]["tickers"]) > cfg.max_leg_skew:
            reason = "legs_out_of_sync"
        if not reason:
            final, why = self.evaluate(event)
            if final is None or final.side != q.side:
                reason = why if final is None else "side_flipped"
            else:
                reason, _ = self._entry_check(final, age, self.market.lag())
                if not reason and self._now() + cfg.latency > self.end:
                    reason = "outside_capture"
                if not reason:
                    result = await self.send_basket(final, {}, self._now())
                    if "refused" in result:
                        reason = result["refused"]["reason"]
        self.broker.observe("scan_complete", {"event": event, "reason": reason or "basket"})
        return wait if reason == "too_young" else None

    async def replay(self):
        self._poll()
        while True:
            wait = await self._scan()
            upcoming = self.market.next_at()
            if upcoming is None:
                break
            if wait and self._now() < self._now() + wait < upcoming:
                await self._advance(wait)
            else:
                self.market.advance()
                self._poll()
        if self._now() != self.end:
            raise ValueError("capture changed during replay")


def _number(value, key: str) -> float:
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{key} must be a finite nonnegative number")
    return float(value)


def run(path: Path) -> Path:
    """Validate a paper trial, replay its frozen dataset and return the new ledger directory."""
    doc = load_config(path)
    if set(doc) != {"market", "broker", "strategy"} or not all(isinstance(v, dict) for v in doc.values()):
        raise ValueError("expected market, broker and strategy mappings")
    market, broker, settings = doc["market"], doc["broker"], doc["strategy"]
    if set(market) != {"source", "dataset"} or market["source"] != "replay":
        raise ValueError("expected market.source replay and market.dataset")
    if set(broker) != {"mode", "capital", "output", "latency_ms"} or broker["mode"] != "paper":
        raise ValueError("expected broker.mode paper with capital, output and latency_ms")
    capital = _number(broker["capital"], "capital")
    latency = _number(broker["latency_ms"], "latency_ms")
    if not capital:
        raise ValueError("capital must be positive")
    allowed = {"max_sets", "max_event_frac", "reserve_frac", "min_gap_age", "min_net", "risk_free",
               "max_apr", "unwind_slippage", "unwind_delay", "unwind_attempts", "cooldown", "miss_cooldown"}
    for key, value in settings.items():
        if key not in allowed:
            raise ValueError(f"unknown trial setting: {key}")
        _number(value, key)
        if key in {"max_sets", "unwind_attempts"} and (type(value) is not int or value < 1):
            raise ValueError(f"{key} requires a positive integer")
        if key in {"max_event_frac", "reserve_frac", "unwind_slippage"} and value > 1:
            raise ValueError(f"{key} exceeds one")
    cfg = UnwindConfig(feed="replay", bankroll=capital, latency=latency / 1000, confirm_seconds=0,
                       reconcile_every=0, **settings)
    if not all(isinstance(p, str) and p.strip() for p in (market["dataset"], broker["output"])):
        raise ValueError("dataset and output must be paths")
    dataset = (path.parent / market["dataset"]).resolve()
    output = (path.parent / broker["output"]).resolve()
    source = KalshiMarket.replay(dataset)
    if not source.advance() or source.next_at() is None:
        raise ValueError("at least two market observations required")
    revision = subprocess.check_output([GIT, "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()
    with dataset.open("rb") as stream:
        hasher = hashlib.sha256()
        last = b""
        for line in stream:
            hasher.update(line)
            last = line
        end = json.loads(last)["at"]
        digest = hasher.hexdigest()
    output.mkdir(parents=True, exist_ok=False)
    account = Store(output, effective_time=source.now)
    try:
        account.create_pool("trial", "kalshi", str(capital))
        paper = Paper(source, latency=0, fee_schedule=lambda _: source.series)
        execution = Broker(account, "trial", paper)
        policy = {k: v for k, v in asdict(cfg).items() if k not in {"bankroll", "latency"}}
        execution.start(Trial.strategy, revision, {"dataset_sha256": digest, "capital": capital, "latency_ms": latency,
                        "event": source.event["event_ticker"], "strategy": policy})
        trial = Trial(source, execution, cfg, end)
        asyncio.run(trial.replay())
        with dataset.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("capture changed during replay")
        execution.observe("trial_complete", {"samples": trial.samples})
    finally:
        account.close()
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    try:
        print(encode({"ledger": run(parser.parse_args().config)}))
    except (ValueError, OSError, EOFError) as exc:
        parser.error(str(exc))
