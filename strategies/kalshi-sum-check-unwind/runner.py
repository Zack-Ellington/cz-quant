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

from arrival import ArrivalBooks
from czquant import Broker, Store, gapgate
from czquant.basket import classify, stranded
from czquant.config import load_config
from czquant.kalshi_market import KalshiMarket
from czquant.kalshi_tape import tape_info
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
    def __init__(self, market: KalshiMarket, broker: Broker, cfg: UnwindConfig, end: float,
                 venue: ArrivalBooks | None, survival: gapgate.SurvivalTable):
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
        self.execution_books = venue
        self.survival = survival
        self._discover_at = self._now()

    def _now(self) -> float:
        return self.market.now()

    def _poll(self):
        market = self.market
        if self.execution_books is not None:
            self.execution_books.observe()
        status = market_pass(self.account, market)
        if status["errors"]:
            raise ValueError(f"incomplete market evidence: {status['errors']}")
        self.samples += 1
        self._resume()
        books = market.snapshot(list(market.tickers))
        for ticker, b in books.items():
            self.store.snapshot(ticker, b.yes_bids, [(round(1-p, 6), n) for p, n in b.yes_asks], received=b.received)
        members = [market.market(t) for t in market.tickers]
        if self.execution_books is None or self._now() >= self._discover_at:
            event = {**market.event, "markets": members}
            self.universe, _ = self._select_events([event], {event["series_ticker"]: market.series})
            self._discover_at = self._now() + self.cfg.discover_minutes * 60
        if any(m["status"] != "active" for m in members):
            self.universe.clear()

    async def _advance_to(self, at: float):
        while (upcoming := self.market.next_at()) is not None and upcoming <= at:
            self.market.advance()
            self._poll()
        self.market.advance_to(at)

    async def _wait(self, seconds: float):
        at = self._now() + seconds + self.cfg.latency
        if self.market.stopped(at):
            raise EOFError("repair arrival at or after stop")
        await self._advance_to(at)
        if self.execution_books is not None:
            self.execution_books.arrive()

    async def submit_legs(self, orders: list, context: dict) -> list:
        return [self.broker.submit(order, context) for order in orders]

    async def _dispatch(self, r: Quote, timing, detected, trade_id, context, orders):
        orders, refused = self.broker.record_basket(orders, context)
        if refused:
            self.cooldown_until[r.event] = self._now() + self.cfg.cooldown
            return {"trade_id": trade_id, "refused": refused}
        self._sent_trades[trade_id] = self._now()
        await self._wait(0)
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
        lag = self.execution_books.lag() if self.execution_books is not None else None
        reason, wait = self._entry_check(q, age, lag)
        reason = self.halted or self._risk_block(event) or reason
        if not reason and self.store.skew(self.universe[event]["tickers"]) > cfg.max_leg_skew:
            reason = "legs_out_of_sync"
        if not reason:
            final, why = self.evaluate(event)
            if final is None or final.side != q.side:
                reason = why if final is None else "side_flipped"
            else:
                reason, _ = self._entry_check(final, age, lag)
                arrival = self._now() + cfg.latency
                if not reason and (arrival > self.end or self.market.stopped(arrival)):
                    reason = "outside_capture"
                if not reason:
                    result = await self.send_basket(final, {}, self._now())
                    if "refused" in result:
                        reason = result["refused"]["reason"]
        self.broker.observe("scan_complete", {"event": event, "reason": reason or "basket"})
        return wait if reason == "too_young" else None

    async def replay(self):
        self._poll()
        check_at = self._now() + self.cfg.reconcile_every
        while not self.market.stopped():
            if self.cfg.reconcile_every and self._now() >= check_at:
                if self.positions and self._now() + self.cfg.latency < self.end and stranded(
                    self.broker.state().lots, self._held_trades()
                ):
                    await self._wait(0)
                    await self.reconcile()
                    self._resume()
                check_at = self._now() + self.cfg.reconcile_every
            scanned = self._now()
            wait = await self._scan()
            upcoming = self.market.next_at()
            if self._now() >= self.end:
                break
            wake = upcoming if upcoming is not None else self.end
            if wait and self._now() + wait > self._now():
                wake = min(wake, self._now() + wait)
            if self.cfg.reconcile_every and self.positions:
                wake = min(wake, max(check_at, self._now()))
            if self.episodes and not self.halted:
                until = self.cooldown_until.get(self.market.event["event_ticker"], 0)
                if until > self._now():
                    wake = min(wake, until)
            await self._advance_to(min(self.end, max(wake, scanned + self.cfg.min_scan_seconds)))
        if self._now() != self.end:
            raise ValueError("capture changed during replay")
        if self.execution_books is not None:
            self.execution_books.validate_remaining()


def _number(value, key: str) -> float:
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{key} must be a finite nonnegative number")
    return float(value)


def _survival(path: Path, start: float, cfg: UnwindConfig) -> tuple[gapgate.SurvivalTable, str]:
    raw = path.read_bytes()
    data = json.loads(raw)
    if _number(data["built_at"], "survival table cutoff") >= start or data["min_age"] != cfg.min_gap_age:
        raise ValueError("survival table must predate the trial and match min_gap_age")
    if not data["all"]["reached"] or not cfg.survival_prior:
        raise ValueError("empty survival table or zero prior")
    for row in [data["all"], *data["series"].values()]:
        if (any(type(row[k]) is not int for k in ("survived", "reached", "gaps"))
                or not 0 <= row["survived"] <= row["reached"] <= row["gaps"]):
            raise ValueError("invalid survival counts")
    return gapgate.SurvivalTable(data, cfg.survival_prior), hashlib.sha256(raw).hexdigest()


def run(path: Path) -> Path:
    """Validate a paper trial, replay its frozen dataset and return the new ledger directory."""
    doc = load_config(path)
    if set(doc) != {"market", "broker", "strategy"} or not all(isinstance(v, dict) for v in doc.values()):
        raise ValueError("expected market, broker and strategy mappings")
    market, broker, settings = doc["market"], doc["broker"], doc["strategy"]
    if set(market) - {"source", "dataset", "start", "stop"} or market.get("source") != "replay" or "dataset" not in market:
        raise ValueError("expected market.source replay and market.dataset")
    if set(broker) != {"mode", "capital", "output", "latency_ms"} or broker["mode"] != "paper":
        raise ValueError("expected broker.mode paper with capital, output and latency_ms")
    capital = _number(broker["capital"], "capital")
    latency = _number(broker["latency_ms"], "latency_ms")
    if not capital:
        raise ValueError("capital must be positive")
    allowed = {"max_sets", "max_event_frac", "reserve_frac", "min_gap_age", "min_net", "risk_free",
               "min_survival", "miss_loss_frac", "survival_prior", "max_feed_lag", "reconcile_every", "reconcile_after",
               "max_apr", "unwind_slippage", "unwind_delay", "unwind_attempts", "cooldown", "miss_cooldown"}
    table = settings.pop("survival_table", None)
    if table is None and {"min_survival", "miss_loss_frac", "survival_prior"} & settings.keys():
        raise ValueError("survival settings require a frozen survival_table")
    for key, value in settings.items():
        if key not in allowed:
            raise ValueError(f"unknown trial setting: {key}")
        _number(value, key)
        if key in {"max_sets", "unwind_attempts"} and (type(value) is not int or value < 1):
            raise ValueError(f"{key} requires a positive integer")
        if key in {"max_event_frac", "reserve_frac", "unwind_slippage", "min_survival", "miss_loss_frac"} and value > 1:
            raise ValueError(f"{key} exceeds one")
    settings.setdefault("miss_loss_frac", 0.024)
    cfg = UnwindConfig(feed="replay", bankroll=capital, latency=latency / 1000, confirm_seconds=0, **settings)
    if not all(isinstance(p, str) and p.strip() for p in (market["dataset"], broker["output"])):
        raise ValueError("dataset and output must be paths")
    dataset = (path.parent / market["dataset"]).resolve()
    output = (path.parent / broker["output"]).resolve()
    info = tape_info(dataset)
    source = KalshiMarket.replay(dataset, start=market.get("start"), stop=market.get("stop"))
    if source.stop is not None and source.stop > info["end"]:
        raise ValueError("stop exceeds recording coverage")
    if not source.advance() or source.next_at() is None:
        raise ValueError("at least two market observations required")
    venue = ArrivalBooks(source, dataset, info["clock"]) if info["policy"] == "websocket" else None
    end = source.stop if source.stop is not None else info["end"]
    cfg.start, cfg.stop = source.start, source.stop
    survival, table_digest = gapgate.SurvivalTable(), None
    if table is not None:
        if not isinstance(table, str) or not table.strip():
            raise ValueError("survival_table requires a path")
        survival, table_digest = _survival(path.parent / table, source.now(), cfg)
    revision = subprocess.check_output([GIT, "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()
    output.mkdir(parents=True, exist_ok=False)
    account = Store(output, effective_time=source.now)
    try:
        account.create_pool("trial", "kalshi", str(capital))
        paper = Paper(venue or source, latency=0, fee_schedule=lambda _: source.series)
        execution = Broker(account, "trial", paper)
        policy = {k: v for k, v in asdict(cfg).items() if k not in {"bankroll", "latency"}}
        policy.update(execution_model="exchange-arrival-v1" if venue else "sampled-rest-v1",
                      clock=info["clock"], environment=info["environment"], manifest_sha256=info["manifest_sha256"],
                      survival_table=table_digest)
        execution.start(Trial.strategy, revision, {"dataset_sha256": info["sha256"], "capital": capital, "latency_ms": latency,
                        "event": source.event["event_ticker"], "strategy": policy})
        trial = Trial(source, execution, cfg, end, venue, survival)
        asyncio.run(trial.replay())
        if tape_info(dataset) != info:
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
    except (ValueError, OSError, EOFError, TypeError, KeyError) as exc:
        parser.error(str(exc))
