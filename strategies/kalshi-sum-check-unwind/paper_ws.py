"""WebSocket paper trader for the sum check. Paper only: nothing here can send an order.

Pipeline
  discovery   every --discover minutes over REST: open mutually exclusive events whose
              no-winner class is EXHAUSTIVE or UNKNOWN, top of book within --band of $1,
              plus every event already held. Their legs are subscribed on the feed.
  feed        Kalshi `orderbook_delta` WebSocket (needs an API key), or REST polling.
  first check on every book change, inside the feed: can the best prices alone beat $1?
              Fees and depth only make a basket worse, so this never hides a real gap.
  evaluate    events that pass wake the evaluator at once: both trades (buy YES on every leg / buy NO on every
              leg), walked through the books, Kalshi taker fees per leg, sized to
              maximize profit above the risk-free hurdle.
  allocate    candidates ranked by APR, highest first, each checked against the limits.
  execute     streamed: wait until the feed has applied everything Kalshi published up to
              --confirm seconds after detection (polled: wait --latency and refetch),
              re-check on those books, then submit each leg through the common broker.
  settle      every --settle minutes, held events are checked for results over REST.

Constraints on every trade
  * no-winner class EXHAUSTIVE or UNKNOWN (GAP, NOT_EXHAUSTIVE and RISKY are skipped);
    events without numeric strikes also need mid prices summing to >= 1 - --unknown-mid-gap
  * profit after fees >= --min-net
  * APR inside the band --min-apr .. --max-apr (unset ends are open)
  * beats the risk-free rate over the time to payout:
        net > capital * ((1 + rf) ** (days / 365) - 1)
    i.e. compounded APR to the expected settlement date > rf (default 5%)
  * per-event and total capital caps, max open events, cash on hand, a per-event cooldown
  * reserve (R2): --reserve-frac of equity is kept for priority trades, those settling
    within --reserve-max-days with APR >= --reserve-min-apr. Other trades only use
    cash beyond what the reserve still needs; nothing is sold to refill it
  * each leg uses independent IOC simulation; partial baskets remain open
  * kill switch: a file named KILL in runs/kalshi_sum_check/ws/ halts new trades, and so
    does a fully filled basket that settles at a loss; partial-fill losses are recorded

Usage
  uv run python paper_ws.py                      # websocket if a key is set, else REST polling
  uv run python paper_ws.py --feed rest --duration 1:00
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from classifier import CANDIDATE_REASON, EXHAUSTIVE, UNKNOWN, classify
from czquant import Broker, Store, gapgate
from czquant.accounting import active_events
from czquant.kalshi import Kalshi
from czquant.kalshi_feed import KalshiWSFeed, OrderBookStore, parse_book
from czquant.live import KalshiLive
from czquant.paper import Paper
from feeds import RestPollFeed
from kalshi_client import KalshiClient, load_credentials
from pricing import price_str, taker_fee
from stream_venue import StreamVenue

GIT = shutil.which("git") or "git"  # absolute path when available (ruff S607)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
WS_RUNS = os.path.join(os.environ.get("STRATEGY_RUNS_DIR", os.path.join(REPO_ROOT, "runs")), "diagnostics", os.environ.get("CZQUANT_PORTFOLIO", "sum"))
APPROVALS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "approvals.json")
MIN_DAYS = 1 / 24
APR_CAP = 1e6  # keeps the ledger valid JSON for very short holds
LEG_WORKERS = 64  # one per leg (the largest seen is 54): a queued leg would fill on a later book
log = logging.getLogger("paper_ws")


# --------------------------------------------------------------------------- config

EXCLUDE_SERIES = (r"^KX(ATP|WTA|ITF|DAVIS|UNITEDCUP|CS2|DOTA|LOL|VALORANT|R6|OW|COD|RL)"
                  r"|^KX(EPL|SERIEA|LALIGA|BUNDES|LIGUE|UCL|UEL|UECL|MLS|SOCCER|FACUP|EFL|EREDIV|LIGAMX|BRASIL"
                  r"|SAUDI|COPA|ARGPREM|SCOTPREM|PORT|TURK|NBA|WNBA|NCAAMB|NCAAWB|EUROLEAGUE|NBL|CBA|NFL|NCAAF"
                  r"|NHL|KHL|AHL|SHL|MLB|NPB|KBO).*(GAME|MATCH)$")


def _definitely_rejected(result) -> bool:
    """A leg error the venue answered with a definite refusal: 4xx other than 408/409/429."""
    import httpx
    if not isinstance(result, httpx.HTTPStatusError):
        return False
    code = result.response.status_code
    return 400 <= code < 500 and code not in (408, 409, 429)


@dataclass
class Config:
    feed: str = "auto"
    bankroll: float = 1000.0
    max_event_frac: float = 0.20
    max_total_frac: float = 1.00
    max_open_events: int = 25
    max_sets: int = 500
    risk_free: float = 0.05
    min_net: float = 0.10
    # APR band every trade must fall in (compounded APR to payout; 1.0 = 100%).
    min_apr: float | None = None
    max_apr: float | None = 20.0
    latency: float = 0.30
    cooldown: float = 30.0
    # After a basket misses a leg, leave that event alone this long. On 2026-12-18 the
    # Sweden rate event was retried 3 more times in 35 minutes, missing a leg every time.
    miss_cooldown: float = 1800.0
    band: float = 0.03
    max_days: float | None = None
    stale_seconds: float = 60.0
    discover_minutes: float = 10.0
    settle_minutes: float = 5.0
    heartbeat_seconds: float = 30.0
    classes: tuple = (EXHAUSTIVE, UNKNOWN)
    # Series never traded: live tennis, esports and team-sport game markets. Their gaps
    # mostly close in under 150 ms (live, Dec 16-18: 3-17% lasted that long; a year of
    # one-minute candles: almost none outlived the minute), so baskets miss legs.
    # Season futures in the same sports (e.g. KXNBA) are kept. Empty string = trade all.
    exclude_series: str = EXCLUDE_SERIES
    # Entry gates (czquant.gapgate). A gap must have existed min_gap_age seconds: a new gap
    # lasted another 150 ms 32% of the time, one 50 ms old 83% (Dec 16-18). The feed must be
    # current, and with a survival table the trade must pay after expected miss losses.
    min_gap_age: float = 0.05
    # Live: real Kalshi orders through czquant.live.KalshiLive on a live cash pool (the
    # account monitor books fills). dry_run builds and records each order without sending.
    live: bool = False
    dry_run: bool = False
    max_feed_lag: float = 0.5
    survival_table: str | None = None  # JSON from survival_table.py; reloaded when it changes
    survival_prior: float = 10.0
    min_survival: float = 0.0
    miss_loss_frac: float = 0.01
    # Every event without numeric strikes (UNKNOWN, and catch-all EXHAUSTIVE) must also
    # pass the market-implied check: if the mids sum below 1 - gap, the market itself
    # prices a real chance that no listed outcome wins. Rules text can't catch everything.
    unknown_mid_gap: float = 0.10
    # Paper fills stay netted from the book until their level has been gone this long.
    refill_seconds: float = 300.0
    # UNKNOWN candidate lists (elections, nominations) trade only if listed in approvals.json.
    require_candidate_approval: bool = True
    # R2 reserve: this share of equity is kept for priority trades (settling within
    # reserve_max_days AND at or above reserve_min_apr). General trades can only use
    # cash beyond what the reserve still needs; priority trades can use any cash.
    reserve_frac: float = 0.30
    reserve_max_days: float = 7.0
    reserve_min_apr: float = 1.00
    # Fills: every leg's book must be read within this many seconds of the others.
    # On the REST feed the legs are re-fetched in one call just before filling.
    max_leg_skew: float = 2.0
    duration_minutes: float | None = None
    # Streamed books: a trade that sweeps several legs reaches us one message at a time, so a
    # gap can be half of someone else's sweep. Before ordering, wait for every message Kalshi
    # stamped up to this long after detection; give up if the feed is further behind than that.
    confirm_seconds: float = 0.01
    confirm_timeout: float = 0.15
    min_scan_seconds: float = 0.005  # spacing between evaluation passes while prices move
    watchdog_seconds: float = 0.2  # re-try blocked opportunities when no price changes


def load_approvals(path: str = APPROVALS) -> dict:
    """{"events": [...], "series": [...]} of candidate-list events you've read and approved."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return {"events": set(d.get("events") or []), "series": set(d.get("series") or [])}
    except FileNotFoundError:
        return {"events": set(), "series": set()}


def is_priority(days: float, apr: float, cfg) -> bool:
    """R2: may this trade draw on the reserve?"""
    return days <= cfg.reserve_max_days and apr >= cfg.reserve_min_apr


def reserve_need(equity: float, priority_exposure: float, cfg) -> float:
    """Cash general trades must leave untouched: the reserve minus what priority trades already use.

    The reserve isn't rebalanced. Priority trades may spend it down; it refills as they
    settle, because settled cash tops up the reserve before general trades can use it.
    """
    return max(0.0, cfg.reserve_frac * equity - priority_exposure)


def settle_estimate(legs: list, now: float) -> tuple[float | None, str]:
    """When the event should pay out, as a unix time, and which field it came from.

    Each leg's `expected_expiration_time`, unless that has already passed (a delayed
    or postponed game keeps trading after it). Then the leg's outer deadline,
    `latest_expiration_time`, then `close_time`. If every deadline has passed,
    the payout date is unknown and the event is skipped (None).
    """
    best, source = None, ""
    for m in legs:
        for key in ("expected_expiration_time", "latest_expiration_time", "close_time"):
            raw = m.get(key)
            if not raw:
                continue
            ts = datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
            if ts > now:
                if best is None or ts > best:
                    best, source = ts, key
                break
    if best is None:
        return None, "every deadline has passed"
    return best + max(int(m.get("settlement_timer_seconds") or 0) for m in legs), source


def rebuild_consumed(store, positions: dict):
    """Re-net every open paper trade's fills from the book (R1: no refills after a restart)."""
    for p in positions.values():
        for leg in p.get("legs", []):
            for price, qty in leg.get("levels", []):
                store.consume(leg["ticker"], "ask" if p["side"] == "long" else "bid", price, qty)


# --------------------------------------------------------------------------- pricing

@dataclass
class Quote:
    event: str
    side: str  # "long" = buy YES on every leg, "short" = buy NO on every leg
    sets: int
    cost: float
    fees: float
    capital: float
    payout: float
    net: float
    gross: float
    days: float
    hurdle: float  # risk-free return over the holding period, as a fraction of capital
    excess: float  # net - capital * hurdle
    apr: float
    legs: list = field(default_factory=list)


def _fill(levels, qty):
    """Per-level fills [(price, take)] for qty contracts, or None if depth is short."""
    out, left = [], qty
    for price, avail in levels:
        if left <= 1e-9:
            break
        take = min(avail, left)
        out.append((price, take))
        left -= take
    return out if left <= 1e-9 else None


def quote(event, tickers, books, side, sets, fee_type, fee_mult, days, rf) -> Quote | None:
    n = len(tickers)
    legs, cost, fees = [], 0.0, 0.0
    for t, b in zip(tickers, books, strict=True):
        fills = _fill(b.yes_asks if side == "long" else b.yes_bids, sets)
        if fills is None:
            return None
        fee_base = sum(q * p * (1 - p) for p, q in fills)  # symmetric in YES/NO price
        fee = taker_fee(fee_base, fee_type, fee_mult)
        yes_notional = sum(p * q for p, q in fills)
        leg_cost = yes_notional if side == "long" else sets - yes_notional
        legs.append({"ticker": t, "qty": sets, "contract": "YES" if side == "long" else "NO",
                     "vwap": round(leg_cost / sets, 6), "fee": fee, "levels": [[p, q] for p, q in fills]})
        cost += leg_cost
        fees += fee
    payout = sets if side == "long" else (n - 1) * sets
    capital = cost + fees
    net = payout - capital
    hurdle = (1 + rf) ** (days / 365) - 1
    roi = net / capital if capital > 0 else -1
    try:
        apr = math.expm1(math.log1p(roi) * 365 / days) if roi > -1 else -1.0
    except OverflowError:
        apr = APR_CAP
    apr = min(apr, APR_CAP)
    return Quote(event, side, sets, round(cost, 6), round(fees, 2), round(capital, 6), payout, round(net, 6),
                 round(net + fees, 6), days, hurdle, round(net - capital * hurdle, 6), apr, legs)


def best_quote(event, tickers, books, fee_type, fee_mult, days, rf, max_sets, max_capital, min_net,
               min_apr=None, max_apr=None) -> tuple[Quote | None, str]:
    """Size each side to maximize profit above the hurdle; return the better side."""
    best, why = None, "no_edge"
    for side in ("long", "short"):
        levels = [b.yes_asks if side == "long" else b.yes_bids for b in books]
        depth = min(sum(q for _, q in lv) for lv in levels)
        top = min(math.floor(min(depth, max_sets) + 1e-9), max_sets)
        if top < 1:
            continue
        # Capital rises with size: binary-search the largest size the limits allow.
        lo, hi = 0, top
        while lo < hi:
            mid = (lo + hi + 1) // 2
            q = quote(event, tickers, books, side, mid, fee_type, fee_mult, days, rf)
            if q and q.capital <= max_capital:
                lo = mid
            else:
                hi = mid - 1
        if lo < 1:
            why = "capital_limit"
            continue
        # Edge only changes where some leg moves to its next price level.
        cands = {lo}
        for lv in levels:
            cum = 0.0
            for _, q in lv:
                cum += q
                if cum >= lo:
                    break
                cands.add(math.floor(cum + 1e-9))
        for s in sorted(c for c in cands if 1 <= c <= lo):
            q = quote(event, tickers, books, side, s, fee_type, fee_mult, days, rf)
            if q is None:
                continue
            if q.net < min_net:
                why = why if best else ("below_min_net" if q.gross > 0 else why)
                continue
            if q.excess <= 0:
                why = why if best else "below_risk_free"
                continue
            # APR band: sizes outside it are skipped, so a deeper (lower-APR) size can still fit.
            if min_apr is not None and q.apr < min_apr:
                why = why if best else "below_min_apr"
                continue
            if max_apr is not None and q.apr > max_apr:
                why = why if best else "above_max_apr"
                continue
            if best is None or q.excess > best.excess:
                best = q
    return best, ("ok" if best else why)


def leg_cost(order: dict, result: dict) -> tuple[float, float]:
    """(contracts filled, dollars paid including fee) for one submitted leg.

    A bid buys YES at the YES price; an ask buys NO, which costs 1 - the YES price.
    """
    live = result.get("execution")  # KalshiLive: exact notional and fee for the filled quantity
    if live:
        qty, yes = float(live["quantity"]), float(live["yes_notional"])
        return qty, (yes if order["side"] == "bid" else qty - yes) + float(live["fee"])
    levels = (result.get("evidence") or {}).get("levels") or []
    paid = sum(float(q) * (float(p) if order["side"] == "bid" else 1 - float(p)) for p, q in levels)
    return float(result.get("filled") or 0), paid + float(result.get("fee") or 0)


# --------------------------------------------------------------------------- settlement

FINAL_STATUSES = ("finalized", "settled")


def settle_trade(position: dict, by_ticker: dict) -> dict | None:
    """Payout for a paper trade, cross-checked against Kalshi. None until it's final.

    Waits for every traded leg to reach a final status (a `determined` market can
    still change) and for any market added after the trade to resolve. The payout
    uses Kalshi's own `settlement_value_dollars` per leg: a YES contract pays the
    value, a NO contract pays 1 - value. It's then compared with the payout the
    yes/no `result` implies, and every disagreement is listed in `mismatches`.
    """
    traded = [l["ticker"] for l in position["legs"]]
    extra = [t for t in by_ticker if t not in traded]
    for t in traded:
        m = by_ticker.get(t)
        if m is None or m.get("status") not in FINAL_STATUSES:
            return None
    if any(by_ticker[t].get("result") not in ("yes", "no") and by_ticker[t].get("status") not in FINAL_STATUSES
           for t in extra):
        return None

    sets, long = position["sets"], position["side"] == "long"
    results, values, mismatches = {}, {}, []
    payout_value = payout_result = 0.0
    for t in traded:
        m = by_ticker[t]
        res = m.get("result")
        raw = m.get("settlement_value_dollars")
        results[t] = res
        by_result = {"yes": 1.0, "no": 0.0}.get(res)
        if raw in (None, ""):
            mismatches.append({"ticker": t, "issue": "no_settlement_value", "result": res})
            value = by_result
        else:
            value = float(raw)
            if by_result is not None and abs(value - by_result) > 1e-6:
                mismatches.append({"ticker": t, "issue": "value_vs_result", "result": res, "value": value})
        if value is None:
            mismatches.append({"ticker": t, "issue": "unpriceable", "result": res})
            value = 0.0
        values[t] = value
        payout_value += sets * (value if long else 1 - value)
        payout_result += sets * ((by_result or 0.0) if long else 1 - (by_result or 0.0))
    added_winners = [t for t in extra if by_ticker[t].get("result") == "yes"]
    if added_winners:
        mismatches.append({"issue": "added_market_won", "tickers": added_winners})
    if abs(payout_value - payout_result) > 0.005:
        mismatches.append({"issue": "payout_differs", "by_value": round(payout_value, 4), "by_result": round(payout_result, 4)})
    payout = round(payout_value, 4)
    return {"payout": payout, "payout_by_result": round(payout_result, 4), "pnl": round(payout - position["capital"], 6),
            "results": results, "values": values, "mismatches": mismatches,
            "settled_ts": max((by_ticker[t].get("settlement_ts") or "" for t in traded), default=None)}


def trade_pnls(events: list) -> dict[str, Decimal]:
    """Final P&L per trade, from its own fills. Trades still waiting on a market are left out.

    Lots close first-in first-out across the whole pool. When two baskets hold the same
    contract, one basket's sell-back can close the other's lot, so the trade named on a
    settlement row may not be the one that held the contracts (2026-12-17: a +$0.34 basket
    read as -$3.66 and halted the trader). The pool total is right either way.
    """
    cash, net, value = {}, {}, {}
    for event in events:
        d = event["data"]
        if event["type"] != "transaction":
            continue
        tid = d.get("context", {}).get("trade_id")
        for leg in d.get("legs", []):
            # Signed YES contracts: a NO contract is $1 minus a YES one.
            sign = 1 if leg["side"] == "yes" else -1
            price, delta = Decimal(leg["price"]), Decimal(leg["quantity_delta"])
            if d["reason"] == "settlement":
                value[leg["market"]] = price if sign == 1 else 1 - price
            elif d["reason"] == "fill" and tid:
                held = net.setdefault(tid, {})
                held[leg["market"]] = held.get(leg["market"], Decimal(0)) + sign * delta
                if sign == -1:  # each NO contract carries a fixed $1
                    cash[tid] = cash.get(tid, Decimal(0)) + delta
        if d["reason"] == "fill" and tid:
            cash[tid] = cash.get(tid, Decimal(0)) + Decimal(d["cash_delta"])
    return {tid: total + sum(q * value[m] for m, q in net[tid].items() if q)
            for tid, total in cash.items()
            if all(m in value for m, q in net[tid].items() if q)}


class TimedPaper(Paper):
    """The paper venue, where a basket leg can say when its order arrives.

    A leg is sent while its basket is still being written to the ledger, so the venue's
    fixed delay would start too late. The leg sets `arrive_at` (its send time plus the
    latency) and the venue waits only for what is left of it. Other orders keep the
    fixed delay.
    """

    _local = threading.local()

    @property
    def latency(self) -> float:
        arrive_at = getattr(self._local, "arrive_at", None)
        if arrive_at is None:
            return self._latency
        self._local.arrive_at = None
        return max(0.0, arrive_at - time.time())

    @latency.setter
    def latency(self, value: float) -> None:
        self._latency = value


# --------------------------------------------------------------------------- engine

class Diagnostics:
    """Thread-local connections for diagnostics; one economic store for all strategies."""
    def __init__(self, broker):
        self.root, self.portfolio, self.run = broker.store.root, broker.portfolio, broker.run_id
        self._local = threading.local()

    def write(self, event_type, **fields):
        # One connection per thread, kept open: opening one per record re-ran the schema
        # script and WAL setup on every heartbeat, opportunity and reject.
        store = getattr(self._local, "store", None)
        if store is None:
            store = self._local.store = Store(self.root)
        record = {"kind": event_type, **fields}
        store.append("observation", record, self.portfolio, self.run)
        return record

    def close(self):
        store = getattr(self._local, "store", None)
        if store is not None:
            store.close()
            self._local.store = None


class Engine:
    strategy = "kalshi_sum_check"
    config_cls = Config

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        self.run_dir = os.path.join(WS_RUNS, self.run_id)
        os.makedirs(self.run_dir, exist_ok=True)
        self.account = Store()
        portfolio = os.environ.get("CZQUANT_PORTFOLIO")
        if not portfolio:
            raise ValueError("Set CZQUANT_PORTFOLIO to an explicitly created cash pool")
        if cfg.dry_run and not cfg.live:
            raise ValueError("dry_run requires live mode")
        self.venue = StreamVenue(Kalshi(authenticated=False))
        if cfg.live:
            # Real taker IOC orders; fills are booked by `czquant monitor account`.
            adapter = KalshiLive(Kalshi(authenticated=True), dry_run=cfg.dry_run)
        else:
            # Orders fill against the streamed books (REST when there is no stream).
            adapter = TimedPaper(self.venue, latency=cfg.latency)
        self.broker = Broker(self.account, portfolio, adapter, self.run_id)
        if self.broker.mode != ("live" if cfg.live else "paper"):
            raise ValueError(f"pool {portfolio} is a {self.broker.mode} pool; "
                             f"{'--live needs a live pool' if cfg.live else 'paper runs need a paper pool'}")
        self.ledger = Diagnostics(self.broker)
        # Basket legs are submitted concurrently, each thread with its own store
        # connection (SQLite connections can't cross threads); writes still serialize
        # through the store's BEGIN IMMEDIATE transactions.
        self._leg_pool = ThreadPoolExecutor(max_workers=LEG_WORKERS, thread_name_prefix="leg")
        self._leg_local = threading.local()
        # Records each basket from one thread, whose view of the holdings is kept current
        # between baskets, so a trade never waits to replay earlier ones.
        self._recorder = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recorder")
        self._status_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="status")
        revision = subprocess.check_output([GIT, "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()
        self.broker.start(self.strategy, revision, asdict(cfg))
        self.store = self.venue.store = OrderBookStore(on_update=self._on_book, refill_seconds=cfg.refill_seconds)
        self.approvals = load_approvals()
        self.discover_client = KalshiClient(max_rps=5)
        self.settle_client = KalshiClient(max_rps=2)
        self.fill_client = KalshiClient(max_rps=5)
        self.universe: dict[str, dict] = {}
        self.ticker_event: dict[str, str] = {}
        self.dirty: set[str] = set()
        self.wake = asyncio.Event()  # set by the feed when a possible gap changes
        self.near: set[str] = set()  # events whose best prices alone beat $1
        self.woke: dict[str, tuple] = {}  # event -> (received, Kalshi's stamp) of the first unevaluated change
        self.detected: dict[str, tuple] = {}  # event -> (received, Kalshi's stamp, evaluated) for open opportunities
        self._unlogged: list[Quote] = []
        self.opps: dict[str, Quote] = {}
        self.episodes: dict[str, dict] = {}  # event -> open gap being timed
        self.survival = gapgate.SurvivalTable.load(cfg.survival_table, cfg.survival_prior)
        self._age_wakes: set[str] = set()
        self._sent_trades: dict[str, float] = {}
        self.last_trade: dict[str, float] = {}  # event -> monotonic time of its last filled basket
        self.positions: dict[str, dict] = {}  # trade_id -> trade record
        self.cooldown_until: dict[str, float] = {}
        self.cash = cfg.bankroll
        self.realized = 0.0
        self.halted: str | None = None
        self.counters = {"evaluations": 0, "opportunities": 0, "trades": 0, "rejects": 0, "recheck_failed": 0,
                         "feed_behind": 0}
        self._last_logged: dict[tuple, float] = {}
        self._warned_new_leg: set[str] = set()
        self._warned_reclass: set[str] = set()
        self.feed = None
        self._resume()

    # -- state ---------------------------------------------------------------

    def _resume(self):
        """Recover actual holdings; accounting and settlement belong to the monitors."""
        state = self.broker.state()
        self.cash, self.realized = float(self.broker.available), float(state.realized)
        self.cfg.bankroll = float(state.contributed)
        self.positions = {}
        for lot in state.lots.values():
            context = lot["context"]
            tid = context["trade_id"]
            position = self.positions.setdefault(tid, {**context, "capital": 0.0, "legs": []})
            position["capital"] += float(lot["cost"])
            position["legs"].append({"ticker": lot["market"], "quantity": float(lot["quantity"])})
        # Only the observation kinds read below: heartbeats and other diagnostics grow
        # without bound and used to be reloaded on every heartbeat and every basket.
        events = active_events(self.account.events(self.broker.portfolio, kinds=("transaction", "observation", "correction"),
                                                   observations=("halt", "halt_cleared", "basket_settled")))
        cleared = {e["data"]["halt_id"] for e in events
                   if e["type"] == "observation" and e["data"].get("kind") == "halt_cleared"}
        reported = {e["data"]["trade_id"] for e in events
                    if e["type"] == "observation" and e["data"].get("kind") == "basket_settled"}
        contexts, quantities = {}, {}
        for event in events:
            d = event["data"]
            if event["type"] == "observation" and d.get("kind") == "halt" and event["record_id"] not in cleared:
                self.halted = d["reason"]
            context = d.get("context", {})
            tid = context.get("trade_id")
            if event["type"] == "transaction" and tid:
                # The basket's own context (legs, side), not a later sell-back's: manual and
                # reconcile sell-backs carry only the trade ID.
                if "intended_legs" in context or tid not in contexts:
                    contexts[tid] = context
                for leg in d.get("legs", []):
                    if d["reason"] == "fill" and Decimal(leg["quantity_delta"]) > 0:
                        key = (leg["market"], leg["side"])
                        filled = quantities.setdefault(tid, {})
                        filled[key] = filled.get(key, Decimal(0)) + Decimal(leg["quantity_delta"])
        for tid, pnl in trade_pnls(events).items():
            context = contexts[tid]
            intended = {(leg["ticker"], leg["contract"].lower()): Decimal(str(leg["qty"]))
                        for leg in context.get("intended_legs", [])}
            status = ("complete" if quantities.get(tid) == intended else "partial") if intended else "unknown"
            if tid not in reported:
                self.broker.observe("basket_settled", {"trade_id": tid, "net_pnl": str(pnl),
                    "fill_status": status, "context": context,
                    "filled_legs": [{"ticker": ticker, "side": side, "quantity": str(qty)}
                                    for (ticker, side), qty in quantities.get(tid, {}).items()]})
            # A partial basket has directional exposure. Its loss is a measured
            # execution outcome, not evidence against the full basket's payoff.
            # Judged once, when first reported: a reviewed and cleared halt must not return
            # on every restart.
            if tid not in reported and pnl < Decimal("-0.005") and status != "partial":
                self.halt(f"settled trade {tid} lost ${-pnl:.2f}")
        self._sync_consumed()

    def _sync_consumed(self):
        """Price against the same netted depth the paper venue will fill against."""
        store = getattr(self, "store", None)
        if store is None:
            return
        db = self.account.db
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='consumed'").fetchone():
            store.load_consumed([])
            return
        store.load_consumed(db.execute(
            "SELECT market, side, price, quantity, absent_since FROM consumed WHERE portfolio=?",
            (self.broker.pool_id,)).fetchall())

    def exposure(self, event=None):
        return sum(p["capital"] for p in self.positions.values() if event is None or p["event"] == event)

    def pool(self, p) -> str:
        if p.get("pool"):
            return p["pool"]
        return "priority" if is_priority(p.get("days", 1e9), p.get("apr", 0), self.cfg) else "general"

    def priority_exposure(self):
        return sum(p["capital"] for p in self.positions.values() if self.pool(p) == "priority")

    def equity(self):
        return self.cfg.bankroll + self.realized

    def reserved_cash(self):
        return min(self.cash, reserve_need(self.equity(), self.priority_exposure(), self.cfg))

    def open_events(self):
        return {p["event"] for p in self.positions.values()}

    def _throttled(self, key, every=300.0):
        now = time.monotonic()
        if now - self._last_logged.get(key, -1e9) < every:
            return True
        self._last_logged[key] = now
        return False

    def _on_book(self, ticker):
        """Runs inside the feed on every message, so it must stay cheap."""
        ev = self.ticker_event.get(ticker)
        if not ev:
            return
        book = self.store.books[ticker]
        if book.moved:
            book.moved = False
            self._check(ev)
        if ev in self.near or ev in self.episodes:
            self.dirty.add(ev)
            if ev not in self.woke:
                self.woke[ev] = (time.time(), self.store.message_ts)
            self.wake.set()

    def _possible(self, event) -> bool:
        """Could either basket cost less than it pays at the best prices, ignoring fees and depth?"""
        yes = no = 0.0
        all_yes = all_no = True
        tickers = self.universe[event]["tickers"]
        for t in tickers:
            b = self.store.books.get(t)
            if b is None or not b.updated:
                return False
            yes += b.top_yes
            no += b.top_no
            all_yes = all_yes and b.top_yes > 0
            all_no = all_no and b.top_no > 0
        # Short: YES bids above $1. Long: YES asks (1 - NO bid) below $1.
        return (all_yes and yes > 1 + 1e-9) or (all_no and no > len(tickers) - 1 + 1e-9)

    def _check(self, event):
        ep = self.episodes.get(event)
        if self._possible(event):
            self.near.add(event)
            if ep:
                ep.pop("gone", None)
        else:
            self.near.discard(event)
            if ep:  # timed here, not when the evaluator next runs: it may be busy placing an order
                ep.setdefault("gone", time.monotonic())

    def halt(self, reason):
        if not self.halted:
            self.halted = reason
            self.ledger.write("halt", reason=reason)
            log.error("HALT: %s", reason)

    # -- discovery -------------------------------------------------------------

    def _discover_sync(self):
        series = self.venue.series = self.discover_client.all_series()
        held = self.open_events()
        uni, counts = {}, {}
        for ev in self.discover_client.iter_open_events():
            if not ev.get("mutually_exclusive"):
                continue
            legs = [m for m in ev.get("markets") or [] if m.get("status") == "active"]
            if len(legs) < 2:
                continue
            cls, why = classify(ev)
            counts[cls] = counts.get(cls, 0) + 1
            tk = ev["event_ticker"]
            approved = tk in self.approvals["events"] or ev.get("series_ticker") in self.approvals["series"]
            needs_approval = cls == UNKNOWN and why == CANDIDATE_REASON and self.cfg.require_candidate_approval
            excluded = bool(self.cfg.exclude_series) and re.search(self.cfg.exclude_series, ev.get("series_ticker") or "")
            eligible = cls in self.cfg.classes and (approved or not needs_approval) and not excluded
            if tk in held and not eligible and tk not in self._warned_reclass:
                self._warned_reclass.add(tk)
                self.ledger.write("warning", event=tk, kind="held_event_ineligible", cls=cls,
                                  detail=f"Held position is no longer eligible: {cls} ({why}). It is kept to settlement.")
            if tk not in held:
                if not eligible:
                    continue
                asks = [float(m["yes_ask_dollars"]) if m.get("yes_ask_dollars") else None for m in legs]
                bids = [float(m.get("yes_bid_dollars") or 0) for m in legs]
                sum_ask = sum(a for a in asks if a is not None) if all(a is not None and a > 0 for a in asks) else math.inf
                if not (sum_ask <= 1 + self.cfg.band or sum(bids) >= 1 - self.cfg.band):
                    continue
            settle_ts, settle_source = settle_estimate(legs, time.time())
            if settle_ts is None:
                if tk not in held:
                    continue  # payout date unknown: can't hold it to a hurdle
                settle_ts = time.time() + 86400  # held: keep tracking, assume a day
            days = (settle_ts - time.time()) / 86400
            if self.cfg.max_days and days > self.cfg.max_days and tk not in held:
                continue
            s = series.get(ev.get("series_ticker"), {})
            uni[tk] = {"title": ev.get("title"), "series": ev.get("series_ticker"), "category": ev.get("category"),
                       "class": cls, "class_reason": why, "settle_ts": settle_ts, "settle_source": settle_source,
                       "numeric": why.startswith("numeric"),
                       "fee_type": s.get("fee_type", "quadratic"), "fee_mult": float(s.get("fee_multiplier", 1)),
                       "tickers": [m["ticker"] for m in legs],
                       "outcomes": {m["ticker"]: m.get("yes_sub_title") or m.get("title") for m in legs}}
        return uni, counts

    async def discover_loop(self):
        while True:
            try:
                uni, counts = await asyncio.to_thread(self._discover_sync)
                if self.survival.reload():
                    a = self.survival.data["all"]
                    log.info("survival table loaded: %d series, %d aged gaps", len(self.survival.data["series"]), a["reached"])
                self.universe = uni
                self.ticker_event = {t: ev for ev, u in uni.items() for t in u["tickers"]}
                if self.feed is None:
                    raise RuntimeError("self.feed not set")
                self.feed.set_tickers(list(self.ticker_event))
                self.near = {ev for ev in uni if self._possible(ev)}
                self.dirty.update(self.near, self.episodes)
                self.wake.set()
                self.ledger.write("universe", events=len(uni), markets=len(self.ticker_event), classes=counts)
                log.info("universe: %d events, %d markets", len(uni), len(self.ticker_event))
            except Exception as e:
                log.exception("discovery failed")
                self.ledger.write("error", where="discovery", error=str(e)[:300])
            await asyncio.sleep(self.cfg.discover_minutes * 60)

    # -- evaluation and allocation ---------------------------------------------

    def limits(self, event, priority=True):
        c = self.cfg
        cap = min(self.cash,
                  c.bankroll * c.max_total_frac - self.exposure(),
                  c.bankroll * c.max_event_frac - self.exposure(event))
        if not priority:
            cap = min(cap, self.cash - self.reserved_cash())
        return cap

    def evaluate(self, event, max_capital=None) -> tuple[Quote | None, str]:
        u = self.universe.get(event)
        if not u:
            return None, "not_in_universe"
        books = [self.store.book(t) for t in u["tickers"]]
        if any(b is None for b in books):
            return None, "no_book"
        books = [b for b in books if b is not None]
        if max(self.store.age(t) for t in u["tickers"]) > self.cfg.stale_seconds:
            return None, "stale_book"
        if u["class"] == UNKNOWN or not u["numeric"]:
            mid = sum(((b.best_bid or 0.0) + (b.best_ask if b.best_ask is not None else 1.0)) / 2 for b in books)
            if mid < 1 - self.cfg.unknown_mid_gap:
                return None, "likely_non_exhaustive"
        if u["settle_ts"] <= time.time():
            # Passed since the last discovery: wait for the next one to re-estimate.
            return None, "settle_time_passed"
        days = max((u["settle_ts"] - time.time()) / 86400, MIN_DAYS)
        self.counters["evaluations"] += 1

        def run(cap):
            return best_quote(event, u["tickers"], books, u["fee_type"], u["fee_mult"], days,
                              self.cfg.risk_free, self.cfg.max_sets, max(cap, 0.0), self.cfg.min_net,
                              self.cfg.min_apr, self.cfg.max_apr)

        if max_capital is not None:  # opportunity scan: same cap for everyone
            return run(max_capital)
        q, why = run(self.limits(event, priority=days <= self.cfg.reserve_max_days))
        if q is None or is_priority(q.days, q.apr, self.cfg):
            return q, why
        # Not a priority trade: it may only use cash outside the reserve.
        q2, why2 = run(self.limits(event, priority=False))
        return (q2, why2) if q2 else (None, "reserve_held")

    async def allocate_loop(self):
        checked_kill = 0.0
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), self.cfg.watchdog_seconds)
            self.wake.clear()
            started = time.monotonic()
            if started - checked_kill >= self.cfg.watchdog_seconds:
                checked_kill = started
                if await asyncio.to_thread(os.path.exists, os.path.join(WS_RUNS, "KILL")):
                    self.halt("kill switch file present")
            await self._allocate()
            await asyncio.sleep(max(0.0, self.cfg.min_scan_seconds - (time.monotonic() - started)))

    async def _allocate(self):
        """Evaluate every changed event, then trade what is allowed, best APR first."""
        dirty, self.dirty = self.dirty, set()
        woke, self.woke = self.woke, {}
        for ev in dirty:
            # Evaluate against the full bankroll so blocked opportunities are still seen.
            q, why = self.evaluate(ev, max_capital=self.cfg.bankroll * self.cfg.max_event_frac)
            if q:
                prev = self.opps.get(ev)
                if prev is None:
                    self.counters["opportunities"] += 1
                    self.detected[ev] = (*woke.get(ev, (None, None)), time.time())
                self.opps[ev] = q
                self._opp_seen(q)
                if prev is None or abs(q.apr - prev.apr) > 0.1 * max(abs(prev.apr), 0.05):
                    if not self._throttled(("opp", ev), 60):
                        self._unlogged.append(q)  # written after any order: the write waits on the disk
            else:
                self.opps.pop(ev, None)
                self.detected.pop(ev, None)
                self._opp_gone(ev, why)
            await asyncio.sleep(0)  # let the feed apply waiting messages between evaluations
        if not self.halted:
            for q in sorted(self.opps.values(), key=lambda q: q.apr, reverse=True):  # highest APR first
                block = self._risk_block(q.event) or self._gate(q)
                if block == "too_young":
                    continue  # woken when it is old enough; not a reject
                if block:
                    self._reject(q.event, block, apr=q.apr)
                    continue
                await self.execute(q)
        unlogged, self._unlogged = self._unlogged, []
        for q in unlogged:
            self._log_opp(q)

    def _gate(self, q: Quote) -> str | None:
        """Age, freshness and survival checks shared with other strategies (czquant.gapgate)."""
        c = self.cfg
        ep = self.episodes.get(q.event)
        age = time.monotonic() - ep["start"] if ep else 0.0
        streamed = self.feed is not None and self.feed.mode != "rest_poll"
        lag = time.time() - self.store.exchange_ts if streamed else None
        p, n = self.survival.p(gapgate.series_of(q.event))
        why, wait = gapgate.check(gapgate.GateConfig(c.min_gap_age, c.max_feed_lag, c.min_survival, c.miss_loss_frac),
                                  age, lag, q.net, q.capital, p)
        if why == "too_young" and q.event not in self._age_wakes:
            self._age_wakes.add(q.event)
            asyncio.get_running_loop().call_later(wait + 0.001, self._age_reached, q.event)
        if why is None and ep is not None:
            ep["gate"] = {"age_ms": round(age * 1000, 1), "p": None if p is None else round(p, 3), "n": n}
        return why

    def _age_reached(self, event):
        self._age_wakes.discard(event)
        if event in self.opps:
            self.wake.set()

    def _log_opp(self, q: Quote):
        u = self.universe.get(q.event) or {}
        self.ledger.write("opportunity", event=q.event, title=u.get("title"), cls=u.get("class"), side=q.side, sets=q.sets,
                          net=q.net, gross=q.gross, fees=q.fees, capital=q.capital, apr=q.apr,
                          hurdle_apr=self.cfg.risk_free, excess=q.excess, days=q.days)

    def _opp_seen(self, q: Quote):
        """Track one gap from the first book that shows it to the first that doesn't."""
        ep = self.episodes.get(q.event)
        if ep is None:
            self.episodes[q.event] = {"start": time.monotonic(), "first_at": datetime.now(UTC).isoformat(),
                                      "side": q.side, "best_net": q.net, "best_apr": q.apr, "sets": q.sets, "evals": 1}
        else:
            ep["evals"] += 1
            if q.net > ep["best_net"]:
                ep.update(best_net=q.net, best_apr=q.apr, sets=q.sets)

    def _opp_gone(self, event, why):
        ep = self.episodes.pop(event, None)
        if ep is None:
            return
        # Lifetime at book-update resolution: the measurement behind "how long do gaps last".
        self.ledger.write("opportunity_closed", event=event, side=ep["side"], first_at=ep["first_at"],
                          seconds=round(max(0.0, ep.get("gone", time.monotonic()) - ep["start"]), 3), evals=ep["evals"],
                          best_net=ep["best_net"], best_apr=min(ep["best_apr"], APR_CAP), sets=ep["sets"],
                          ended_by=why, traded=event in self.traded_during(ep["start"]),
                          feed=self.feed.mode if self.feed else None)

    def traded_during(self, start: float) -> set:
        return {ev for ev, t in self.last_trade.items() if t >= start}

    def _risk_block(self, event):
        c = self.cfg
        if time.time() < self.cooldown_until.get(event, 0):
            return "cooldown"
        if event not in self.open_events() and len(self.open_events()) >= c.max_open_events:
            return "max_open_events"
        u = self.universe.get(event) or {}
        could_be_priority = (u.get("settle_ts", 0) - time.time()) / 86400 <= c.reserve_max_days
        if self.limits(event, priority=could_be_priority) < 1.0:
            if self.cash < 1.0:
                return "no_cash"
            if not could_be_priority and self.limits(event, priority=True) >= 1.0:
                return "reserve_held"
            if self.exposure() >= c.bankroll * c.max_total_frac - 1.0:
                return "total_limit"
            return "event_limit"
        return None

    def _reject(self, event, reason, **extra):
        # Blocked candidates are re-checked every tick, so count and log each reason
        # at most once per event every 5 minutes.
        if not self._throttled(("rej", event, reason)):
            self.counters["rejects"] += 1
            u = self.universe.get(event, {})
            self.ledger.write("reject", event=event, title=u.get("title"), reason=reason, **extra)

    async def _caught_up(self, since: float) -> bool:
        """Wait until the feed has applied everything Kalshi stamped up to `since` (our clock)."""
        deadline = time.monotonic() + self.cfg.confirm_timeout
        while self.store.exchange_ts < since:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.001)
        return True

    async def execute(self, q: Quote):
        if self.feed is None:
            raise RuntimeError("self.feed not set")
        streamed = self.feed.mode != "rest_poll"
        received, stamped, detected = self.detected.get(q.event) or (None, None, time.time())
        # Milliseconds from the evaluation that found the gap; negative is before it.
        timing = {name: round((at - detected) * 1000, 1)
                  for name, at in (("exchange", stamped), ("received", received)) if at}
        if streamed and self.cfg.confirm_seconds > 0:
            started = time.time()
            if not await self._caught_up(started + self.cfg.confirm_seconds):
                self.counters["feed_behind"] += 1
                self._reject(q.event, "feed_behind", apr=q.apr)
                return  # still an opportunity: tried again on the next pass
            timing["confirmed"] = round((time.time() - detected) * 1000, 1)
        if self.feed.mode == "rest_poll":
            # Polled books are a sweep old: wait, refetch and re-check below. Streamed books
            # are already current, and the paper venue adds `latency` to every order itself,
            # so waiting here as well would charge the delay twice.
            await asyncio.sleep(self.cfg.latency)
        tickers = self.universe[q.event]["tickers"]
        if self.feed.mode == "rest_poll":
            # The sweep's books can be ~10 s old and read at different moments; fetch
            # every leg again in one call so the fill uses one current cross-section.
            try:
                fresh = await asyncio.to_thread(self.fill_client.orderbooks, tickers)
            except Exception as e:
                log.warning("recheck refetch failed", exc_info=True)
                self._reject(q.event, "recheck_failed", apr=q.apr, why=f"refetch failed: {str(e)[:80]}")
                return
            for t in tickers:
                b = parse_book(fresh.get(t, {}))
                self.store.snapshot(t, list(b.yes_bids), [(round(1 - p, 6), q_) for p, q_ in b.yes_asks])
        skew = self.store.skew(tickers)
        if skew > self.cfg.max_leg_skew:
            self.opps.pop(q.event, None)
            self._reject(q.event, "legs_out_of_sync", apr=q.apr, skew_s=round(skew, 2))
            return
        # Re-check on the newest books, within the current limits.
        r, why = self.evaluate(q.event)
        self.opps.pop(q.event, None)
        if r is None or r.side != q.side:
            self.counters["recheck_failed"] += 1
            self._reject(q.event, "recheck_failed", apr=q.apr, why=why if r is None else "side_flipped", timing_ms=timing)
            # Streamed and the gap is gone: a new one may be real, so do not sit it out. If only our
            # limits refuse it, wait, or every price change would stop here again.
            if not streamed or self.evaluate(q.event, max_capital=self.cfg.bankroll * self.cfg.max_event_frac)[0]:
                self.cooldown_until[q.event] = time.time() + self.cfg.cooldown
            return
        u = self.universe[q.event]
        trade_id = uuid.uuid4().hex[:12]
        context = {"trade_id": trade_id, "event": r.event, "title": u["title"],
                   "category": u["category"], "cls": u["class"], "side": r.side,
                   "sets": r.sets, "intended_legs": r.legs, "expected_net": r.net,
                   "apr": r.apr, "days": r.days, "settle_source": u.get("settle_source"),
                   "pool": "priority" if is_priority(r.days, r.apr, self.cfg) else "general",
                   "gate": (self.episodes.get(q.event) or {}).get("gate")}
        orders = []
        for leg in r.legs:  # IDs set here, so legs can be sent before the basket is recorded

            prices = [price for price, qty in leg["levels"] if qty > 0]
            limit = max(prices) if r.side == "long" else min(prices)
            orders.append({"client_order_id": str(uuid.uuid4()), "ticker": leg["ticker"], "side": "bid" if r.side == "long" else "ask",
                "count": str(r.sets), "price": price_str(limit),
                "time_in_force": "immediate_or_cancel", "self_trade_prevention_type": "taker_at_cross"})
        # All legs at once, off the event loop: each leg's book is read at nearly the same
        # moment (sequential legs drifted ~0.4 s apart each) and the feed keeps running.
        loop = asyncio.get_running_loop()
        legs_at: dict[str, list] = {}
        timing["send"] = round((time.time() - detected) * 1000, 1)
        # The market status read, the ledger write and the legs all start now. One write
        # covers the basket; a leg refused by the pool refuses them all, and no leg reaches
        # the venue before the write is done. Each leg's order still arrives `latency` after
        # its own start, so the write costs time only if it takes longer than that.
        status = (loop.run_in_executor(self._status_pool, self.venue.prefetch, [o["ticker"] for o in orders])
                  if not self.cfg.live else None)  # paper fills check market status; live orders hit the venue
        if self.cfg.live:
            # Live pools record each order's intent as it is submitted (Broker.submit);
            # recording a whole basket at once is a paper-ledger feature.
            recorded: Future = Future()
            recorded.set_result((orders, None))
        else:
            recorded = self._recorder.submit(self._record_legs, orders, context)
        recorded.add_done_callback(lambda _: timing.__setitem__("recorded", round((time.time() - detected) * 1000, 1)))
        self._sent_trades[trade_id] = time.time()  # left to its own repair for a while
        results = await asyncio.gather(*(loop.run_in_executor(self._leg_pool, self._send_leg, order, legs_at, recorded, context)
                                         for order in orders), return_exceptions=True)
        if status is not None:
            await status
        orders, refused = recorded.result()
        if refused:
            self._reject(r.event, "leg_refused", apr=r.apr, why=refused["reason"], timing_ms=timing)
            self.cooldown_until[r.event] = time.time() + self.cfg.cooldown
            return
        timing["legs"] = {t: [round((at - detected) * 1000, 1) for at in ats] for t, ats in legs_at.items()}
        outcomes, failure = [], None
        results = list(results)
        for i, (order, result) in enumerate(zip(orders, results, strict=True)):
            if _definitely_rejected(result):
                # The venue refused this leg outright (a 4xx the broker marked rejected), so it
                # filled nothing: sell back the legs that did fill rather than stop with them open.
                results[i] = result = {  # noqa: PLW2901 -- the refused leg becomes a zero fill
                    "client_order_id": order["client_order_id"], "status": "rejected", "filled": "0",
                                       "error": f"{type(result).__name__}: {result}"[:200]}
            if isinstance(result, BaseException):
                failure = failure or result
                outcomes.append({"ticker": order["ticker"], "filled": "0", "status": "error",
                                 "error": f"{type(result).__name__}: {result}"[:200]})
            elif result is None:  # not sent: the basket was refused
                outcomes.append({"ticker": order["ticker"], "filled": "0", "status": "not_sent"})
            else:
                outcomes.append({"ticker": order["ticker"], "filled": result.get("filled", "0"), "status": result["status"],
                                 **({"error": result["error"]} if "error" in result else {})})
        self.broker.observe("basket_execution", {"context": context, "outcomes": outcomes, "timing_ms": timing})
        if failure is not None:
            self._resume()
            raise failure
        if len({Decimal(o["filled"]) for o in outcomes}) > 1:
            await self.repair(r, context, orders, results)
        self._resume()
        self._recorder.submit(self._refresh_recorder)
        if any(float(result["filled"]) > 0 for result in outcomes):
            self.counters["trades"] += 1
            self.last_trade[r.event] = time.monotonic()
        missed = any(o["status"] != "filled" for o in outcomes)
        self.cooldown_until[r.event] = time.time() + (self.cfg.miss_cooldown if missed else self.cfg.cooldown)
        self.dirty.add(r.event)
        log.info("BASKET %s %s intended %s sets; actual %s", r.event, r.side, r.sets, outcomes)

    async def repair(self, q: Quote, context: dict, orders: list, results: list):
        """Called when the legs filled unequal quantities. The base strategy holds them as they are."""

    def _extra_tasks(self) -> list:
        """Further loops a strategy runs beside the feed, discovery and allocation."""
        return []

    async def submit_legs(self, orders: list, context: dict) -> list:
        """Submit orders concurrently on the leg pool; results come back in order."""
        loop = asyncio.get_running_loop()
        return await asyncio.gather(*(loop.run_in_executor(self._leg_pool, self._submit_leg, order, context)
                                      for order in orders))

    def _leg_broker(self) -> Broker:
        broker = getattr(self._leg_local, "broker", None)
        if broker is None:
            broker = Broker(Store(self.account.root), self.broker.portfolio, self.broker.adapter, self.run_id)
            self._leg_local.broker = broker
        return broker

    def _submit_leg(self, order, context):
        """Submit one leg on a pool thread, through that thread's own broker."""
        return self._leg_broker().submit(order, context)

    def _refresh_recorder(self):
        try:
            self._leg_broker().state()
        except Exception:  # only a warm-up: recording reads the ledger again
            log.exception("could not refresh the recorder's holdings")

    def _record_legs(self, orders, context):
        return self._leg_broker().record_basket(orders, context)

    def _send_leg(self, order, legs_at: dict, recorded: Future | None = None, context: dict | None = None):
        """Send one leg once its basket is recorded. Its order arrives `latency` after this
        thread started. `legs_at` gets when the thread started and its result was in."""
        started = time.time()
        try:
            if recorded is not None:
                recorded_orders, refused = recorded.result()
                if refused:
                    return None
                order = next(o for o in recorded_orders if o["client_order_id"] == order["client_order_id"])
            if isinstance(self.broker.adapter, TimedPaper):
                TimedPaper._local.arrive_at = started + self.broker.adapter._latency
            try:
                if self.cfg.live:
                    return self._leg_broker().submit(order, context)
                return self._leg_broker().send_recorded(order)
            finally:
                TimedPaper._local.arrive_at = None
        finally:
            legs_at[order["ticker"]] = [started, time.time()]

    def _warm_legs(self):
        """Open every leg thread's ledger connection and replay its holdings before trading,
        so the first basket does not wait for it."""
        ready = threading.Barrier(LEG_WORKERS)

        def warm():
            try:
                self._leg_broker().state()
            finally:
                ready.wait(60)  # hold this thread so the next task starts another
        for task in [self._leg_pool.submit(warm) for _ in range(LEG_WORKERS)]:
            task.result()
        self._recorder.submit(self._refresh_recorder).result()

    # -- settlement ------------------------------------------------------------

    async def settle_loop(self):
        while True:
            await asyncio.sleep(self.cfg.settle_minutes * 60)
            self._resume()

    async def heartbeat_loop(self):
        if self.feed is None:
            raise RuntimeError("self.feed not set")
        last_msgs, last_t = 0, time.monotonic()
        while True:
            await asyncio.sleep(self.cfg.heartbeat_seconds)
            self._resume()
            self._recorder.submit(self._refresh_recorder)
            now = time.monotonic()
            rate = (self.store.messages - last_msgs) / (now - last_t)
            last_msgs, last_t = self.store.messages, now
            best = max(self.opps.values(), key=lambda q: q.apr, default=None)
            ready = sum(1 for t in self.ticker_event if self.store.age(t) <= self.cfg.stale_seconds)
            self.ledger.write("heartbeat", cash=round(self.cash, 2), exposure=round(self.exposure(), 2),
                              realized=round(self.realized, 2), open_trades=len(self.positions),
                              priority_exposure=round(self.priority_exposure(), 2),
                              general_exposure=round(self.exposure() - self.priority_exposure(), 2),
                              reserve_target=round(self.cfg.reserve_frac * self.equity(), 2),
                              reserve_free=round(self.reserved_cash(), 2),
                              open_events=len(self.open_events()), universe=len(self.universe),
                              markets=len(self.ticker_event), books_fresh=ready, msgs_per_s=round(rate, 1),
                              opps_now=len(self.opps), best_apr_now=best.apr if best else None,
                              best_event_now=best.event if best else None, halted=self.halted,
                              feed=self.feed.status(), counters=dict(self.counters), fill_books=dict(self.venue.reads))

    # -- run -------------------------------------------------------------------

    async def run(self):
        c = self.cfg
        use_ws = c.feed == "ws" or (c.feed == "auto" and load_credentials()[1] is not None)
        self.feed = KalshiWSFeed(self.store, load_credentials()) if use_ws else RestPollFeed(self.store, KalshiClient(max_rps=8))
        with open(os.path.join(self.run_dir, "run.json"), "w", encoding="utf-8") as f:  # noqa: ASYNC230 -- once, at startup
            json.dump({"run_id": self.run_id, "started": datetime.now(UTC).isoformat(),
                       "feed": self.feed.mode, "config": asdict(c), "paper": True}, f, indent=2)
        self.ledger.write("run_start", feed=self.feed.mode, config=asdict(c), cash=self.cash,
                          resumed_positions=len(self.positions), realized=self.realized)
        self._resume()
        await asyncio.to_thread(self._warm_legs)
        tasks = [asyncio.create_task(t) for t in (self.feed.run(), self.discover_loop(), self.allocate_loop(),
                                                    self.settle_loop(), self.heartbeat_loop(), *self._extra_tasks())]
        try:
            if c.duration_minutes:
                done, _ = await asyncio.wait(tasks, timeout=c.duration_minutes * 60, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                    raise RuntimeError("strategy task stopped unexpectedly")
            else:
                await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.ledger.write("run_stop", cash=round(self.cash, 2), exposure=round(self.exposure(), 2),
                              realized=round(self.realized, 2), counters=dict(self.counters))
            self.ledger.close()
            self._leg_pool.shutdown(wait=True)
            self._recorder.shutdown(wait=True)


def _duration(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def main(argv=None, engine_cls=None, add_arguments=None):
    """Parse flags and run. Variants pass their Engine subclass and a hook for their own flags."""
    engine_cls = engine_cls or Engine
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--preset", choices=["low", "high"], default="low")
    preset, _ = pre.parse_known_args(argv)
    with open(os.path.join(os.path.dirname(__file__), "presets", preset.preset + ".json")) as f:
        d = engine_cls.config_cls(**json.load(f))
    p.add_argument("--preset", choices=["low", "high"], default=preset.preset)
    p.add_argument("--feed", choices=["auto", "ws", "rest"], default=d.feed)
    p.add_argument("--bankroll", type=float, default=d.bankroll, help="paper capital in dollars (default 1000)")
    p.add_argument("--max-event-frac", type=float, default=d.max_event_frac, help="cap per event, share of bankroll (0.20)")
    p.add_argument("--max-total-frac", type=float, default=d.max_total_frac, help="cap on all open trades (1.0)")
    p.add_argument("--max-open-events", type=int, default=d.max_open_events)
    p.add_argument("--max-sets", type=int, default=d.max_sets, help="contract sets per trade (500)")
    p.add_argument("--risk-free", type=float, default=d.risk_free, help="hurdle APR, compounded to payout (0.05)")
    p.add_argument("--min-apr", type=lambda v: None if v == "none" else float(v), default=d.min_apr,
                   help=f"lowest APR a trade may have, e.g. 20.0001 = 2000.01%% (default {d.min_apr}; 'none' to unset)")
    p.add_argument("--max-apr", type=lambda v: None if v == "none" else float(v), default=d.max_apr,
                   help=f"highest APR a trade may have, e.g. 20 = 2000%% (default {d.max_apr}; 'none' to unset)")
    p.add_argument("--min-net", type=float, default=d.min_net, help="minimum profit after fees per trade, $ (0.10)")
    p.add_argument("--latency", type=float, default=d.latency, help="seconds between decision and re-check (0.3)")
    p.add_argument("--confirm", type=float, default=d.confirm_seconds,
                   help="streamed books: re-check on everything Kalshi published up to X seconds after detection (0.01)")
    p.add_argument("--cooldown", type=float, default=d.cooldown, help="seconds before trading an event again (30)")
    p.add_argument("--live", action="store_true", help="real Kalshi orders on a live cash pool")
    p.add_argument("--dry-run", action="store_true", help="with --live: build and record orders, send nothing")
    p.add_argument("--min-gap-age", type=float, default=d.min_gap_age,
                   help="seconds a gap must exist before ordering (0.05; 0 = off)")
    p.add_argument("--max-feed-lag", type=float, default=d.max_feed_lag,
                   help="refuse to order when the stream's newest message is older than this (0.5 s)")
    p.add_argument("--survival-table", default=d.survival_table,
                   help="survival table JSON from survival_table.py (default: none, no survival check)")
    p.add_argument("--min-survival", type=float, default=d.min_survival, help="floor on the survival rate (0)")
    p.add_argument("--miss-loss-frac", type=float, default=d.miss_loss_frac,
                   help="expected loss on a missed basket as a share of its capital (0.01)")
    p.add_argument("--exclude-series", default=d.exclude_series,
                   help="regex of series tickers never traded (default: live tennis, esports, team-sport games; '' = none)")
    p.add_argument("--miss-cooldown", type=float, default=d.miss_cooldown,
                   help="seconds before trading an event again after a basket missed a leg (1800)")
    p.add_argument("--band", type=float, default=d.band, help="discovery prescreen: top-of-book sums within X of $1 (0.03)")
    p.add_argument("--unknown-mid-gap", type=float, default=d.unknown_mid_gap,
                   help="UNKNOWN events need mid prices summing to >= 1 - X (0.10)")
    p.add_argument("--refill-seconds", type=float, default=d.refill_seconds,
                   help="seconds a filled level must be gone before its liquidity counts as new (300)")
    p.add_argument("--allow-unapproved-candidates", action="store_true",
                   help="trade UNKNOWN candidate lists without listing them in approvals.json")
    p.add_argument("--reserve-frac", type=float, default=d.reserve_frac,
                   help="share of equity held for priority trades (0.30)")
    p.add_argument("--reserve-max-days", type=float, default=d.reserve_max_days,
                   help="priority trades settle within this many days (7)")
    p.add_argument("--reserve-min-apr", type=float, default=d.reserve_min_apr,
                   help="priority trades have at least this APR (1.00 = 100%%)")
    p.add_argument("--max-leg-skew", type=float, default=d.max_leg_skew,
                   help="max seconds between legs' book reads at fill time (2)")
    p.add_argument("--max-days", type=float, default=None, help="skip events settling later than this")
    p.add_argument("--stale-seconds", type=float, default=d.stale_seconds)
    p.add_argument("--discover", type=float, default=d.discover_minutes, help="minutes between universe refreshes (10)")
    p.add_argument("--settle", type=float, default=d.settle_minutes, help="minutes between settlement checks (5)")
    p.add_argument("--duration", type=_duration, default=None, help="run for H:MM, then stop")
    if add_arguments:
        add_arguments(p, d)
    a = p.parse_args(argv)
    extra = {f: getattr(a, f) for f in engine_cls.config_cls.__dataclass_fields__
             if f not in Config.__dataclass_fields__ and hasattr(a, f)}
    cfg = engine_cls.config_cls(feed=a.feed, bankroll=a.bankroll, max_event_frac=a.max_event_frac, max_total_frac=a.max_total_frac,
                 max_open_events=a.max_open_events, max_sets=a.max_sets, risk_free=a.risk_free, min_net=a.min_net,
                 min_apr=a.min_apr, max_apr=a.max_apr,
                 latency=a.latency, cooldown=a.cooldown, miss_cooldown=a.miss_cooldown, exclude_series=a.exclude_series, live=a.live, dry_run=a.dry_run, min_gap_age=a.min_gap_age, max_feed_lag=a.max_feed_lag, survival_table=a.survival_table, min_survival=a.min_survival, miss_loss_frac=a.miss_loss_frac, band=a.band, max_days=a.max_days, unknown_mid_gap=a.unknown_mid_gap,
                 refill_seconds=a.refill_seconds, reserve_frac=a.reserve_frac, max_leg_skew=a.max_leg_skew,
                 reserve_max_days=a.reserve_max_days, reserve_min_apr=a.reserve_min_apr, require_candidate_approval=not a.allow_unapproved_candidates,
                 stale_seconds=a.stale_seconds, discover_minutes=a.discover, settle_minutes=a.settle,
                 duration_minutes=a.duration, confirm_seconds=a.confirm, **extra)
    eng = engine_cls(cfg)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(os.path.join(eng.run_dir, "run.log"))])
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(eng.run())


if __name__ == "__main__":
    main()
