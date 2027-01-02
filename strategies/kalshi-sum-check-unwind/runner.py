"""Run Kalshi unwind on an existing portfolio or replay into a fresh paper ledger."""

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
from czquant import Broker, Store, gapgate, kalshi_historical
from czquant.basket import classify, one_sided
from czquant.config import load_config
from czquant.kalshi_feed import OrderBookStore
from czquant.kalshi_market import KalshiMarket, window
from czquant.kalshi_tape import tape_info
from czquant.kalshi_universe import KalshiUniverse, history_root
from czquant.monitor import market_pass, record_trial_marks, universe_pass
from czquant.paper import Paper
from czquant.store import encode
from paper_ws import GIT, REPO_ROOT, Quote, run_service
from unwind import UnwindConfig, UnwindEngine


class TrialLog:
    def __init__(self, broker: Broker):
        self.broker = broker

    def write(self, event_type: str, **fields):
        self.broker.observe(event_type, fields)


class Trial(UnwindEngine):
    def __init__(self, market: KalshiMarket | KalshiUniverse, broker: Broker, cfg: UnwindConfig, end: float,
                 venue: ArrivalBooks | None, survival: gapgate.SurvivalTable, approvals: dict[str, list[str]]):
        self.end = end
        self.market = market
        self.cfg = cfg
        self.broker = broker
        self.account = broker.store
        self.ledger = TrialLog(broker)
        self.store = OrderBookStore(now=market.now)
        self.approvals = {key: set(values) for key, values in approvals.items()}
        self.last_reason: dict[str, str] = {}
        if isinstance(market, KalshiUniverse):
            self.store.stream_since = 0.0
        self.samples = 0
        self._init_state(cfg)
        self.execution_books = venue
        self.survival = survival
        self._discover_at = self._now()

    def _now(self) -> float:
        return self.market.now()

    def _resume(self):
        super()._resume()
        self._tracked = set(self.store.consumed)
        self._tracked.update(leg["ticker"] for position in self.positions.values() for leg in position["legs"])

    def _snapshot(self, tickers: list[str]):
        books = self.market.snapshot(tickers)
        for ticker in tickers:
            b = books.get(ticker)
            if b is None:
                self.store.books.pop(ticker, None)
            else:
                self.store.snapshot(ticker, b.yes_bids, [(round(1-p, 6), n) for p, n in b.yes_asks], received=b.received)

    def _discover(self, market: KalshiUniverse):
        refresh = None if self.samples == 1 else market.refresh
        events = market.events if refresh is None else list(refresh.values())
        selected, counts = self._select_events(events, market.series)
        previous = list(self.universe) if refresh is None else list(refresh)
        for ev in previous:
            old = self.universe.pop(ev, None)
            if old is None:
                continue
            for ticker in old["tickers"]:
                self.ticker_event.pop(ticker)
                self.store.books.pop(ticker, None)
            if ev in self.opps:
                self.dirty.add(ev)
                if ev not in selected or not selected[ev]["eligible"] or old["tickers"] != selected[ev]["tickers"]:
                    self.episodes.pop(ev, None)
        self.universe.update(selected)
        members = {t: ev for ev, u in selected.items() for t in u["tickers"]}
        self.ticker_event.update(members)
        self._snapshot(list(members))
        self.dirty.update(ev for ev in selected if self._possible(ev))
        if refresh is None:
            self.ledger.write("universe", events=len(selected), markets=len(members), classes=counts)

    def _universe_poll(self, market: KalshiUniverse):
        if market.info.get("execution_model") == kalshi_historical.MODEL:
            refreshed = [t for t in market.changed if market.book(t) and market.received(t) == market.now()]
            Paper.replenish(self.broker, refreshed)
            self._sync_consumed()
        if self._tracked and (market.discovery or not self._tracked.isdisjoint(market.changed)):
            status = universe_pass(self.account, market)
            if status["errors"]:
                raise ValueError(f"incomplete market evidence: {status['errors']}")
            if status["settled"]:
                self._resume()
        if market.discovery or self.samples == 1:
            self._discover(market)
            if self.samples == 1 or market.refresh is None:
                return
        changed = [t for t in market.changed if t in self.ticker_event]
        if not changed:
            return
        self._snapshot(changed)
        for ev in {self.ticker_event[t] for t in changed}:
            if self._possible(ev):
                self.dirty.add(ev)
            elif ev in self.opps:
                self.episodes.pop(ev, None)
                self.dirty.add(ev)

    def _poll(self):
        market = self.market
        self.samples += 1
        if isinstance(market, KalshiUniverse):
            self._universe_poll(market)
            return
        if self.execution_books is not None:
            self.execution_books.observe()
        status = market_pass(self.account, market)
        if status["errors"]:
            raise ValueError(f"incomplete market evidence: {status['errors']}")
        self._resume()
        self._snapshot(list(market.tickers))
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
        await self._arrive(self._now() + seconds + self.cfg.latency)

    async def _arrive(self, at: float):
        if at >= self.end:
            raise EOFError("order arrival at or after stop")
        await self._advance_to(at)
        if self.execution_books is not None:
            self.execution_books.arrive()

    def _queued(self, i: int) -> float:
        """How long a basket's order waits for the `i` sent before it."""
        return i / self.cfg.order_rps if self.cfg.order_rps else 0.0

    async def submit_legs(self, orders: list, context: dict) -> list:
        return [self.broker.submit(order, context) for order in orders]

    async def _dispatch(self, r: Quote, timing, detected, trade_id, context, orders):
        orders, refused = self.broker.record_basket(orders, context)
        if refused:
            self.cooldown_until[r.event] = self._now() + self.cfg.cooldown
            return {"trade_id": trade_id, "refused": refused}
        self._sent_trades[trade_id] = self._now()
        await self._wait(0)
        first, results = self._now(), []
        for i, order in enumerate(orders):
            if queued := self._queued(i):
                await self._arrive(first + queued)
            results.append(self.broker.send_recorded(order))
        results, outcomes, failure = classify(orders, results)
        self.broker.observe("basket_execution", {"context": context, "outcomes": outcomes,
                                               "timing_ms": {"arrival": self.cfg.latency * 1000,
                                                             "last_arrival": round((self._now() - self._sent_trades[trade_id]) * 1000, 1)}})
        if failure is not None:
            raise failure
        if len({Decimal(o["filled"]) for o in outcomes}) > 1:
            if isinstance(self.market, KalshiUniverse):
                self._resume()
            await self.repair(r, context, orders, results)
        self._resume()
        missed = any(o["status"] != "filled" for o in outcomes)
        if isinstance(self.market, KalshiUniverse):
            self.dirty.add(r.event)
        self.cooldown_until[r.event] = self._now() + (self.cfg.miss_cooldown if missed else self.cfg.cooldown)
        return {"trade_id": trade_id, "outcomes": outcomes}

    def _record_scan(self, event: str, reason: str):
        if isinstance(self.market, KalshiMarket) or self.last_reason.get(event) != reason or reason == "basket":
            self.broker.observe("scan_complete", {"event": event, "reason": reason})
            self.last_reason[event] = reason

    def _refresh(self, event: str):
        cfg = self.cfg
        q, why = self.evaluate(event, max_capital=cfg.bankroll * cfg.max_event_frac)
        if not q:
            self.opps.pop(event, None)
            self.episodes.pop(event, None)
            self._record_scan(event, why)
            return
        self.opps[event] = q
        if event not in self.episodes or self.episodes[event]["side"] != q.side:
            self.episodes[event] = {"start": self._now(), "side": q.side}
            self._log_opp(q)

    async def _consider(self, q: Quote) -> float | None:
        event, cfg = q.event, self.cfg
        start = self.episodes[event]["start"]
        age = self._now() - start
        if self._now() >= start + cfg.min_gap_age:
            age = max(age, cfg.min_gap_age)
        lag = self.execution_books.lag() if self.execution_books is not None else None
        if isinstance(self.market, KalshiUniverse):
            lag = self.market.lag()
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
                arrival = self._now() + cfg.latency + self._queued(len(final.legs) - 1)
                if not reason and arrival >= self.end:
                    reason = "outside_capture"
                if not reason:
                    result = await self.send_basket(final, {}, self._now())
                    if "refused" in result:
                        reason = result["refused"]["reason"]
        self._record_scan(event, reason or "basket")
        return wait if reason == "too_young" else None

    async def _scan(self) -> float | None:
        if isinstance(self.market, KalshiMarket):
            self.dirty.add(self.market.event["event_ticker"])
        for event in sorted(self.dirty):
            self._refresh(event)
        self.dirty.clear()
        wake = None
        for q in self._ranked():
            wait = await self._consider(q)
            if self.dirty:
                return self._now()
            if wait:
                when = self._now() + wait
                wake = when if wake is None else min(wake, when)
        return wake

    async def replay(self):
        self._poll()
        check_at = self._now() + self.cfg.reconcile_every
        while not self.market.stopped():
            if self.cfg.reconcile_every and self._now() >= check_at:
                if self.positions and self._now() + self.cfg.latency < self.end and one_sided(
                    self.broker, self._held_trades()
                ):
                    await self._wait(0)
                    await self.reconcile()
                    self._resume()
                check_at = self._now() + self.cfg.reconcile_every
            scanned = self._now()
            deadline = await self._scan()
            upcoming = self.market.next_at()
            if self._now() >= self.end:
                break
            wake = upcoming if upcoming is not None else self.end
            if deadline is not None:
                wake = min(wake, max(deadline, self._now()))
            if self.cfg.reconcile_every and self.positions:
                wake = min(wake, max(check_at, self._now()))
            if self.episodes and not self.halted:
                for event in self.episodes:
                    until = self.cooldown_until.get(event, 0)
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
    ages = data.get("ages", [])
    if [row["age"] for row in ages] != sorted({_number(row["age"], "survival age") for row in ages}):
        raise ValueError("survival ages must increase")
    for row in (r for a in ages for r in [a["all"], *a["series"].values()]):
        if any(type(row[k]) is not int for k in ("survived", "reached")) or not 0 <= row["survived"] <= row["reached"]:
            raise ValueError("invalid survival counts")
    return gapgate.SurvivalTable(data, cfg.survival_prior), hashlib.sha256(raw).hexdigest()


def _approvals(value) -> dict[str, list[str]]:
    if not isinstance(value, dict) or value.keys() - {"events", "series"}:
        raise ValueError("approvals must map events or series to ticker lists")
    result = {}
    for key in ("events", "series"):
        entries = value.get(key, [])
        if not isinstance(entries, list) or not all(isinstance(t, str) and t.strip() for t in entries):
            raise ValueError(f"approvals.{key} requires a list of tickers")
        result[key] = sorted(set(entries))
    return result


def _service(path: Path, market: dict, broker: dict, settings: dict) -> Path:
    if market.get("venue") != "kalshi" or market.keys() - {"source", "venue", "feed", "start", "stop"}:
        raise ValueError("market.source live requires venue kalshi and optional feed, start or stop")
    mode = broker.get("mode")
    if mode not in ("paper", "live") or "portfolio" not in broker:
        raise ValueError("expected broker.mode paper or live and broker.portfolio")
    allowed = {"mode", "portfolio", "latency_ms" if mode == "paper" else "dry_run"}
    if broker.keys() - allowed:
        raise ValueError(f"unexpected {mode} broker field for a persistent run")
    managed = {"bankroll", "feed", "start", "stop", "live", "dry_run", "latency", "duration_minutes", "classes"}
    unknown = settings.keys() - (UnwindConfig.__dataclass_fields__.keys() - managed) - {"approvals"}
    if unknown:
        raise ValueError(f"unknown service settings: {sorted(unknown)}")
    approvals = _approvals(settings.pop("approvals")) if "approvals" in settings else None
    holds = settings.get("hold_trades", [])
    if not isinstance(holds, list) or not all(isinstance(t, str) and t.strip() for t in holds):
        raise ValueError("hold_trades requires a list of trade IDs")
    if "survival_table" not in settings and {"min_survival", "miss_loss_frac", "survival_prior"} & settings.keys():
        raise ValueError("survival settings require a survival_table")
    if "survival_table" in settings:
        table = settings["survival_table"]
        if not isinstance(table, str) or not table.strip() or not (path.parent / table).is_file():
            raise ValueError("survival_table requires an existing file")
        settings["survival_table"] = str((path.parent / table).resolve())
    start, stop = window(market.get("start"), market.get("stop"))
    cfg = UnwindConfig(feed=market.get("feed", "auto"), start=start, stop=stop, live=mode == "live",
                       dry_run=broker.get("dry_run", False), **settings)
    if "latency_ms" in broker:
        cfg.latency = _number(broker["latency_ms"], "latency_ms") / 1000
    return run_service(UnwindEngine, cfg, broker["portfolio"], approvals)


def run(path: Path) -> Path:
    """Validate and run the selected service or isolated paper trial. Return its ledger directory."""
    doc = load_config(path)
    if set(doc) != {"market", "broker", "strategy"} or not all(isinstance(v, dict) for v in doc.values()):
        raise ValueError("expected market, broker and strategy mappings")
    market, broker, settings = doc["market"], doc["broker"], doc["strategy"]
    if market.get("source") == "live":
        return _service(path, market, broker, settings)
    historical = market.get("source") == "historical_api"
    fields = {"source", "venue", "start", "stop"} | ({"assumptions", "events"} if historical else {"dataset"})
    if set(market) - fields or market.get("source") not in ("replay", "historical_api"):
        raise ValueError("expected market.source replay or historical_api")
    if market.get("venue", "kalshi" if "dataset" in market else None) != "kalshi":
        raise ValueError("expected market.venue kalshi")
    if set(broker) != {"mode", "capital", "output", "latency_ms"} or broker["mode"] != "paper":
        raise ValueError("expected broker.mode paper with capital, output and latency_ms")
    capital = _number(broker["capital"], "capital")
    latency = _number(broker["latency_ms"], "latency_ms")
    if not capital:
        raise ValueError("capital must be positive")
    allowed = {"reconcile_retry_max", "max_sets", "max_event_frac", "reserve_frac", "min_gap_age", "min_net", "risk_free",
               "max_total_frac", "max_open_events", "reserve_min_apr", "reserve_max_days", "min_apr", "max_days",
               "min_survival", "miss_loss_frac", "survival_prior", "max_feed_lag", "reconcile_every", "reconcile_after",
               "max_apr", "unwind_slippage", "unwind_delay", "unwind_attempts", "cooldown", "miss_cooldown", "order_rps"}
    approvals = _approvals(settings.pop("approvals", {}))
    table = settings.pop("survival_table", None)
    if table is None and {"min_survival", "miss_loss_frac", "survival_prior"} & settings.keys():
        raise ValueError("survival settings require a frozen survival_table")
    for key, value in settings.items():
        if key not in allowed:
            raise ValueError(f"unknown trial setting: {key}")
        _number(value, key)
        if key in {"max_sets", "unwind_attempts", "max_open_events"} and (type(value) is not int or value < 1):
            raise ValueError(f"{key} requires a positive integer")
        if key in {"max_event_frac", "max_total_frac", "reserve_frac", "unwind_slippage", "min_survival", "miss_loss_frac"} and value > 1:
            raise ValueError(f"{key} exceeds one")
    settings.setdefault("miss_loss_frac", 0.024)
    cfg = UnwindConfig(feed="replay", bankroll=capital, latency=latency / 1000, confirm_seconds=0, **settings)
    if not all(isinstance(p, str) and p.strip() for p in (market.get("dataset", "."), broker["output"])):
        raise ValueError("dataset and output must be paths")
    output = (path.parent / broker["output"]).resolve()
    if output.exists():
        raise FileExistsError(output)
    if historical:
        dataset, source = kalshi_historical.prepare(market.get("start"), market.get("stop"),
                                                     market.get("assumptions"), market.get("events"))
        info = source.info
    else:
        dataset = (path.parent / market["dataset"]).resolve() if "dataset" in market else history_root()
        if "dataset" not in market or (dataset.is_dir() and not (dataset / "manifest.json").is_file()
                                       and {"start", "stop"} <= market.keys()):
            source = KalshiUniverse.replay_range(dataset, start=market.get("start"), stop=market.get("stop"))
            info = source.info
        elif (dataset / "universe.json").is_file():
            source = KalshiUniverse.replay(dataset, start=market.get("start"), stop=market.get("stop"))
            info = source.info
            if not info["complete"] and source.stop is None:
                raise ValueError("incomplete universe archive requires an explicit market.stop")
        else:
            info = tape_info(dataset)
            source = KalshiMarket.replay(dataset, start=market.get("start"), stop=market.get("stop"))
    if source.stop is not None and source.stop > info["end"]:
        raise ValueError("stop exceeds recording coverage")
    if not source.advance() or source.next_at() is None:
        raise ValueError("at least two market observations required")
    venue = None
    if isinstance(source, KalshiMarket) and info["policy"] == "websocket":
        venue = ArrivalBooks(source, dataset, info["clock"])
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
        policy = {k: v for k, v in asdict(cfg).items() if k not in {"bankroll", "latency"}}
        model: dict[str, object]
        if isinstance(source, KalshiUniverse):
            event = "__universe__"
            model = {"execution_model": info.get("execution_model", "sampled-websocket-v1"),
                     "interval_ms": info["interval_ms"]}
            if historical:
                model.update(assumptions=info["assumptions"], coverage=info["coverage"])
            paper = Paper(source, latency=0, fee_schedule=lambda m: source.series[m["series_ticker"]])
        else:
            event = source.event["event_ticker"]
            model = {"execution_model": "exchange-arrival-v1" if venue else "sampled-rest-v1"}
            paper = Paper(venue or source, latency=0, fee_schedule=lambda _: source.series)
        execution = Broker(account, "trial", paper)
        if any(approvals.values()):
            policy["approvals"] = approvals
        policy["survival_table"] = table_digest
        model.update(clock=info.get("clock"), environment=info["environment"], manifest_sha256=info["manifest_sha256"])
        config = {"dataset_sha256": info["sha256"], "capital": capital, "latency_ms": latency, "strategy": policy}
        if historical:
            config.update(universe="__universe__", historical_input=str(dataset), execution=model)
        elif isinstance(source, KalshiUniverse) and "range_start" in info:
            model.update(history_session=info["session"], history_version=1)
            config.update(universe=event, history_root=str(dataset), execution=model)
        else:
            config["event"] = event
            policy.update(model)
        execution.start(Trial.strategy, revision, config)
        trial = Trial(source, execution, cfg, end, venue, survival, approvals)
        asyncio.run(trial.replay())
        if isinstance(source, KalshiMarket) and tape_info(dataset) != info:
            raise ValueError("capture changed during replay")
        record_trial_marks(execution, source)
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
