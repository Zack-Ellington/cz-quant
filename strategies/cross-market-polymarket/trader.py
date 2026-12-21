"""Independent cross-market sum check using one broker per venue.

Select one experiment with runner.py --config FILE; its mode selects paper or live.
The strategy reads one prepared pair and owns
sizing, sequential IOC execution, partial-fill repairs, and monitor-health gates.
Brokers retain execution evidence in the shared economic log. See README.md for
configuration, collectors, recovery, and the supported venue modes.
"""

from __future__ import annotations

import json
import logging
import math
import os
import subprocess
import threading
import time
import uuid
from collections import deque
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from types import SimpleNamespace

import httpx

from czquant import Broker, Store
from czquant.accounting import active_events, combine_states, venue_of
from czquant.book import levels as book_levels
from czquant.kalshi import Kalshi
from czquant.live import KalshiLive
from czquant.paper import Paper
from czquant.polymarket import Polymarket, PolymarketPaper, kalshi_layout, normalize_market
from czquant.polymarket_us import DEFAULT_THETA, PolymarketUS, PolymarketUSLive, PolymarketUSPaper
from czquant.store import decimal

from experiments import Experiment
from kalshi_stream import KalshiStreamBook
from scan_capture import measure, top_gap
from stream_book import StreamBook, QuoteUnavailable, rest_snapshot
from metadata import Metadata
from czquant.polymarket_us import normalize_market as normalize_us_market
from slippage import split_limits, second_limit, cost, limit_for
import hedge as hedging
from sum_check import Basket, best, kalshi_offer, polymarket_offer, polymarket_us_offer

STRATEGY = "cross-market-polymarket"
HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
FEE_TYPES = ("quadratic", "quadratic_with_maker_fees", "quadratic_with_combo_maker_fees")
TERMINAL = {"filled", "canceled", "rejected", "failed", "dry_run"}
# An unchanged scan is still recorded this often, inside the dashboard's 15 s sampling-gap rule.
SCAN_RECORD_KEEPALIVE = 10.0
# Send the leg on the venue whose book went quiet first when the books' last updates
# differ by more than this; otherwise the thinnest book goes first.
LAGGING_LEG_SECONDS = 0.05
log = logging.getLogger("cross_market_polymarket")


class QuoteUpdates(threading.Event):
    """Consume a wakeup atomically so an update cannot race with clearing it."""
    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()

    def set(self) -> None:
        with self.lock:
            super().set()

    def consume(self) -> bool:
        with self.lock:
            changed = self.is_set()
            super().clear()
            return changed


class ConnectionWarmer:
    """Keeps the order clients' pooled connections open between orders, so an order
    never waits on a new TCP and TLS handshake (40-80 ms from a home connection)."""

    def __init__(self, clients: list[Any], every: float):
        self.clients, self.every = clients, every
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="order-connection-warmer", daemon=True)

    def _run(self) -> None:
        while not self.stop.wait(self.every):
            for client in self.clients:
                try:
                    client.warm()
                except Exception as exc:  # never affects trading; the next order reconnects
                    log.debug("Connection warm-up failed (%s: %s)", type(exc).__name__, exc)

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2)


@dataclass
class Config:
    experiment: Experiment
    interval_seconds: float = 0.1  # REST polling / streaming recovery watchdog
    # Streaming: least time from one scan's start to the next. Book updates arriving in
    # between are priced together instead of one scan each (the Kalshi BTC book changes
    # every few ms), leaving CPU for the feeds and the order path.
    min_scan_seconds: float = 0.02
    profit_slippage: bool = False
    execution_websocket: bool = False
    quote_max_age: float = 2.0
    # Streaming: most seconds the Polymarket book's exchange time may trail the newest
    # Kalshi book's. Polymarket publishes about every 100 ms, so right after a move Kalshi
    # is current and Polymarket is not, and the gap is often already gone. None: no check.
    max_quote_skew: float | None = None
    # Streaming: skip a basket when any Kalshi best bid moved more than kalshi_move_max
    # (dollars) within the last kalshi_move_seconds. Such gaps are Polymarket's quoters
    # not yet repriced after a Bitcoin move, and are gone before an order lands. None: no check.
    kalshi_move_seconds: float | None = None
    kalshi_move_max: float = 0.01
    # "take": buy both legs of a basket at once, IOC on each venue, when the asks lock
    # min_edge. "hedge": also keep one post-only bid resting on Kalshi, priced to lock
    # min_edge against Polymarket US's ask, and buy the other outcome on Polymarket US
    # the moment it fills (hedge.py). Paper only: live resting orders need Kalshi fill
    # notifications, which are not built.
    execution: str = "take"
    # Hedge: per set, how far below break-even the hedge may be bought after a fill.
    # A hedge that cannot fill within this leaves Kalshi contracts that automatic
    # recovery sells back at Kalshi's bid.
    hedge_max_loss: float = 0.02
    # Hedge: least seconds a resting bid stays before it is moved to a new price.
    maker_reprice_seconds: float = 0.5
    max_capital_frac: float = 0.10
    max_sets: int = 20
    risk_free: float = 0.05
    min_net: float = 0.0  # no separate basket-profit floor unless explicitly configured
    min_edge: float = 0.01  # per $1 set: margin for rule and settlement risk between venues
    max_apr: float | None = None
    require_cross: bool = True  # baskets need a leg on each venue
    kalshi_latency: float = 0.30
    polymarket_latency: float = 0.50
    duration_minutes: float | None = None
    dry_run: bool = False  # live, but build and sign orders without sending them
    pmus_theta: float | None = None  # Polymarket US taker coefficient; None: each market's own
    max_basket_dollars: float | None = 25.0  # hard cap on one basket's capital
    max_total_dollars: float | None = 100.0  # hard cap on capital at risk across open trades
    monitor_max_age: float = 300.0  # live: seconds a monitor's last health check stays valid
    # Live: seconds between warm-up reads on the order connections (venues close idle
    # connections after 60-120 s); null disables.
    warm_seconds: float | None = 30.0
    # Rolling series: earlier, already closed windows whose lots may still await payout.
    settling_markets: tuple[str, ...] = ()

    once: bool = False
    portfolio_id: str | None = None  # operator selection retained in run provenance

    def __post_init__(self) -> None:
        self.experiment.validate()
        if not isinstance(self.once, bool):
            raise ValueError("once must be true or false")
        if (not 0 < self.max_capital_frac <= 1 or self.max_sets < 1
                or not math.isfinite(self.interval_seconds) or self.interval_seconds <= 0):
            raise ValueError("capital fraction, basket size and scan interval must be positive")
        if not math.isfinite(self.min_scan_seconds) or self.min_scan_seconds < 0:
            raise ValueError("min_scan_seconds must be finite and not negative")
        if not math.isfinite(self.quote_max_age) or self.quote_max_age <= 0:
            raise ValueError("quote_max_age must be finite and positive")
        if self.max_quote_skew is not None and (not math.isfinite(self.max_quote_skew) or self.max_quote_skew < 0):
            raise ValueError("max_quote_skew must be finite and not negative")
        if self.kalshi_move_seconds is not None and (not math.isfinite(self.kalshi_move_seconds)
                                                     or self.kalshi_move_seconds <= 0):
            raise ValueError("kalshi_move_seconds must be finite and positive")
        if not math.isfinite(self.kalshi_move_max) or self.kalshi_move_max < 0:
            raise ValueError("kalshi_move_max must be finite and not negative")
        if self.dry_run and self.experiment.mode != "live":
            raise ValueError("dry_run requires live mode")
        if self.execution not in ("take", "hedge"):
            raise ValueError("execution must be take or hedge")
        if not math.isfinite(self.hedge_max_loss) or not 0 <= self.hedge_max_loss < 1:
            raise ValueError("hedge_max_loss must be at least 0 and below 1")
        if not math.isfinite(self.maker_reprice_seconds) or self.maker_reprice_seconds < 0:
            raise ValueError("maker_reprice_seconds must be finite and not negative")
        if self.execution == "hedge":
            if self.experiment.mode != "paper":
                raise ValueError("hedge execution is paper only: live Kalshi resting orders need "
                                 "fill notifications, which are not built")
            if self.experiment.pair.venue != "polymarket_us":
                raise ValueError("hedge execution hedges on Polymarket US")


class Engine:
    def __init__(self, cfg: Config, kalshi: Any = None, poly: Polymarket | None = None,
                 revision: str | None = None, us: PolymarketUS | None = None, kalshi_live: Any = None):
        self.cfg, self.experiment = cfg, cfg.experiment
        self.pair = self.experiment.pair
        self.live = self.experiment.mode == "live"
        self.us = self.pair.venue == "polymarket_us"
        self.theta_override = None if cfg.pmus_theta is None else Decimal(str(cfg.pmus_theta))
        kalshi_pool = self.experiment.portfolio["kalshi"]
        poly_pool = self.experiment.portfolio[self.pair.venue]
        self.run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        self.store = Store()
        self.diagnostics = os.path.join(str(self.store.root), "diagnostics", STRATEGY, kalshi_pool, poly_pool)
        self.kalshi = kalshi or Kalshi(authenticated=False)
        if self.us:
            self.poly: Any = us or PolymarketUS.from_env(
                authenticated=self.live or cfg.execution_websocket, dry_run=cfg.dry_run)
            poly_adapter: Any = (PolymarketUSLive(self.poly) if self.live else
                                 PolymarketUSPaper(self.poly, latency=cfg.polymarket_latency,
                                                   theta=self.theta_override))
        else:
            self.poly = poly or Polymarket.from_env()
            poly_adapter = PolymarketPaper(self.poly, latency=cfg.polymarket_latency)
        kalshi_adapter = (KalshiLive(kalshi_live or Kalshi(authenticated=True), dry_run=cfg.dry_run)
                          if self.live else Paper(self.kalshi, latency=cfg.kalshi_latency,
                              fee_schedule=(lambda market: self.references()[1]) if self.us else None))
        self.kalshi_broker = Broker(self.store, kalshi_pool, kalshi_adapter, self.run_id)
        self.poly_broker = Broker(self.store, poly_pool, poly_adapter, self.run_id)
        self.brokers = {broker.venue: broker for broker in (self.kalshi_broker, self.poly_broker)}
        expected_mode = "live" if self.live else "paper"
        if any(b.mode != expected_mode for b in self.brokers.values()):
            raise ValueError(f"both cash pools must be {expected_mode}")
        if self.live and not self.poly.authenticated:
            raise ValueError("live trading needs POLYMARKET_US_KEY_ID and POLYMARKET_US_SECRET_KEY_PATH")
        self.validate_inventory()
        revision = revision or subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()
        for broker in self.brokers.values():
            broker.start(STRATEGY, revision, asdict(cfg))
        # Hedged execution: the one resting Kalshi bid, while it is live.
        self.maker: dict[str, Any] | None = None
        if cfg.execution == "hedge":
            # A paper bid from an earlier run died with that run's adapter.
            for order in self.kalshi_broker.orders(("pending", "acknowledged")):
                if order["context"].get("maker"):
                    self.kalshi_broker.finish(order["client_order_id"], "canceled")
        self.changed = QuoteUpdates()
        self.metadata: Metadata | None = None
        self._pending_scan: dict[str, Any] | None = None
        self._pending_offers: dict[str, list] = {}
        self._last_recorded: tuple[Any, float] | None = None
        self._pause_reason: str | None = None
        self._kalshi_tops: deque = deque()
        self._kalshi_move: float | None = None
        self._entry_waiting = True
        self.halted: str | None = None
        self._halts: dict[str, dict[str, Any]] = {}
        self.repairs: list[tuple[dict[str, Any], Decimal, dict[str, Any]]] = []
        self.positions: dict[str, dict[str, Any]] = {}
        self.counters = {"scans": 0, "baskets": 0, "rejects": 0, "unwinds": 0, "maker_orders": 0, "hedges": 0}
        self._last_logged: dict[tuple, float] = {}
        self.resume()
        self.kalshi_stream: KalshiStreamBook | None = None
        self.stream_book: StreamBook | None = None
        if cfg.execution_websocket:
            if not self.us or not isinstance(self.poly, PolymarketUS) or not self.poly.authenticated:
                raise ValueError("execution WebSocket requires authenticated Polymarket US")
            self.stream_book = StreamBook(self.poly, self.pair.polymarket_market, cfg.quote_max_age, self.changed)
            kalshi_client = Kalshi(authenticated=True)
            if not kalshi_client.key:
                raise ValueError("execution WebSocket requires Kalshi credentials")
            self.kalshi_stream = KalshiStreamBook(kalshi_client,
                sorted({name for name, _ in self.pair.contracts("kalshi")}), cfg.quote_max_age, self.changed)
            metadata_kalshi = Kalshi(authenticated=False, base_url=self.kalshi.base)
            metadata_poly = PolymarketUS(gateway_url=self.poly.gateway, api_url=self.poly.api)
            self.metadata = Metadata(lambda: self._read_metadata(metadata_kalshi, metadata_poly), self.changed)
            self.metadata.thread.start()
            self.kalshi_stream.start()
            self.stream_book.start()

        if isinstance(kalshi_adapter, Paper) and self.us:
            kalshi_adapter.client = SimpleNamespace(book=self.kalshi_execution_book,
                market=lambda ticker: self.references()[0][ticker])
            poly_adapter.client = SimpleNamespace(book=lambda ticker: self.us_execution_book(),
                market=lambda ticker: normalize_us_market(self.references()[2]))

    def _read_metadata(self, kalshi: Any = None, poly: Any = None) -> tuple[dict[str, Any], dict[str, Any], Any]:
        kalshi, poly = kalshi or self.kalshi, poly or self.poly
        markets = {name: kalshi.market(name) for name, _ in self.pair.contracts("kalshi")}
        schedule = kalshi.get(f"/series/{self.pair.kalshi_series}")["series"]
        market = poly.market_raw(self.pair.polymarket_market) if self.us else None
        return markets, schedule, market

    def references(self) -> tuple[dict[str, Any], dict[str, Any], Any]:
        return self.metadata.snapshot() if self.metadata is not None else self._read_metadata()

    def kalshi_execution_book(self, ticker: str) -> dict[str, Any]:
        if self.kalshi_stream is not None:
            return self.kalshi_stream.snapshot(ticker)
        started = time.monotonic()
        book = self.kalshi.book(ticker)
        elapsed = time.monotonic() - started
        if elapsed > self.cfg.quote_max_age:
            raise QuoteUnavailable("kalshi_rest_request_stale")
        return {**book, "execution_quote": {"source": "kalshi_rest",
            "received_at": time.time(), "request_seconds": elapsed}}

    def us_execution_book(self) -> dict[str, Any]:
        if self.stream_book is not None:
            return self.stream_book.snapshot()
        return rest_snapshot(self.poly, self.pair.polymarket_market, self.cfg.quote_max_age)

    def validate_inventory(self) -> None:
        """The selected portfolio may contain only this run's pair."""
        for venue, broker in self.brokers.items():
            for lot in broker.state().lots.values():
                if lot["market"] in self.cfg.settling_markets:
                    continue
                if (lot["market"], lot["side"].upper()) not in self.pair.contracts(venue):
                    raise ValueError(f"incompatible existing holdings in {broker.pool_id}; reconcile before starting this pair")

    @contextmanager
    def one_ledger_read(self):
        """Price every basket size of a scan against one read of each pool's ledger.
        Selection only: execution checks and submits against the current ledger."""
        with ExitStack() as stack:
            for broker in self.brokers.values():
                stack.enter_context(broker.frozen())
            yield

    def kalshi_exchange_block(self, markets: dict[str, Any]) -> str | None:
        """A live Kalshi order goes to the cash pool's exchange. A market listed on
        another exchange is not found there (404 market_not_found), so it cannot trade."""
        if not self.live:
            return None
        pool = self.kalshi_broker.metadata.get("exchange_index", 0)
        if all(m.get("exchange_index", 0) == pool for m in markets.values()):
            return None
        if not self._throttled(("exchange", pool), 300):
            log.warning("Kalshi markets %s are on exchange %s but cash pool %s trades on exchange %s",
                        sorted(markets), sorted({m.get("exchange_index", 0) for m in markets.values()}),
                        self.kalshi_broker.pool_id, pool)
        return "kalshi_exchange_mismatch"

    def budget_block(self, basket: Basket) -> str | None:
        """Check limit costs and broker reservations against each selected pool."""
        need: dict[str, Decimal] = {}
        for leg in basket.legs:
            venue = venue_of(leg["ticker"])
            contract = (leg["ticker"], leg["contract"])
            if venue not in self.brokers or contract not in self.pair.contracts(venue):
                raise ValueError("basket contains a contract outside the selected pair")
            price = decimal(leg["limit"])
            checked = self.brokers[venue].check({"ticker": leg["ticker"], **buy(leg), "count": str(basket.sets)})
            if checked["status"] != "ready":
                return f"{venue}: {checked.get('detail', checked['reason'])}"
            # Broker reservation and the priced fee can differ. Budget for both.
            required = max(decimal(checked["reserved"]), basket.sets * price + decimal(leg["fee"]))
            need[venue] = need.get(venue, Decimal(0)) + required
        if any(self.brokers[venue].available < amount for venue, amount in need.items()):
            return "selected allocation cannot fund the full basket at its limit prices"
        return None

    def check_basket(self, basket: Basket) -> str | None:
        self.validate_inventory()
        block = "halted" if self.halted else self.live_block()
        if block:
            return block
        if len({leg["ticker"] for leg in basket.legs}) != len(basket.legs):
            return "basket contains opposite sides of the same market; fills would net"
        block = self.budget_block(basket)
        if block:
            return block
        # Opposite inventory would close an existing position instead of buying a set.
        return self.inventory_conflict(basket.legs)

    # -- state ---------------------------------------------------------------

    RESUME_KINDS = ("transaction", "observation", "correction", "order")
    RESUME_OBSERVATIONS = ("halt", "halt_cleared", "basket_settled", "basket_execution")

    def resume(self) -> None:
        """Recover actual holdings and the halt state from the shared store. Skipped while
        no pool has a new transaction, correction, order event or halt-related record
        since the last full recovery (scans alone change nothing here)."""
        seen = getattr(self, "_resumed_through", None)
        # Amends change an order's reservation, and so the cash available.
        changes = self.RESUME_OBSERVATIONS + ("amend_intent", "amend_acknowledged")
        if seen is not None and not any(self.store.events(pool, kinds=self.RESUME_KINDS,
                observations=changes, after_sequence=sequence) for pool, sequence in seen.items()):
            return
        through = {b.pool_id: self.store.db.execute("SELECT COALESCE(MAX(sequence), 0) FROM events WHERE portfolio_id=?",
                                                    (b.pool_id,)).fetchone()[0] for b in self.brokers.values()}
        self._recover()
        self._resumed_through = through

    def _recover(self) -> None:
        # Read orders before lots so reconciliation cannot make older lots look incomplete.
        # A resting bid is not an order awaiting its outcome: its fills are booked as they come.
        awaiting = {o["context"].get("trade_id") for b in self.brokers.values()
                    for o in b.orders(("pending", "unknown", "acknowledged")) if not resting(o)}
        state = combine_states([b.state() for b in self.brokers.values()])
        self.cash = sum((b.available for b in self.brokers.values()), Decimal(0))
        self.bankroll = state.contributed
        events = active_events(sorted(
            [e for b in self.brokers.values() for e in self.store.events(b.pool_id,
             kinds=self.RESUME_KINDS, observations=self.RESUME_OBSERVATIONS)],
            key=lambda e: (e["effective_at"], e["sequence"])))
        observations = [e for e in events if e["type"] == "observation"]
        cleared = {e["data"]["halt_id"] for e in observations if e["data"].get("kind") == "halt_cleared"}
        reported = {e["data"]["trade_id"] for e in observations if e["data"].get("kind") == "basket_settled"}
        # Recognize old execution halts only for orders owned by these pools.
        legacy_recovery = {"incomplete basket repair; reconcile holdings and orders before clearing the halt",
                           "basket repair failed; reconcile holdings and orders before clearing the halt"}
        for e in events:
            d = e["data"]
            if e["type"] == "order" and d.get("status") == "intent":
                order = d["order"]
                legacy_recovery.update({f"order on {order['ticker']} has an unknown outcome",
                    f"order {order['client_order_id']} may have executed; reconcile before repairing this experiment"})
        self._halts = {}
        self.halted = None
        for e in observations:
            if e["data"].get("kind") == "halt" and e["record_id"] not in cleared:
                d = e["data"]
                self._halts[d["reason"]] = {"id": e["record_id"],
                    "recoverable": d.get("recoverable", d["reason"] in legacy_recovery)}
                self.halted = d["reason"]
        self.positions = {}
        for lot in state.lots.values():
            context = lot["context"]
            if not context.get("trade_id"):
                self.halt("existing inventory has no basket provenance; reconcile before adding exposure")
            else:
                position = self.positions.setdefault(context["trade_id"], {**context, "capital": Decimal(0)})
                position["capital"] += lot["cost"]
        totals: dict[str, Decimal] = {}
        contexts: dict[str, dict[str, Any]] = {}
        filled: dict[str, dict[tuple[str, str], Decimal]] = {}
        repaired = set()
        settled = set()
        for e in events:
            d = e["data"]
            tid = (d.get("context") or {}).get("trade_id")
            if e["type"] != "transaction" or not tid:
                continue
            totals[tid] = totals.get(tid, Decimal(0)) + decimal(d["cash_delta"])
            contexts[tid] = d["context"]
            if d["context"].get("repair"):
                repaired.add(tid)
            if d["reason"] == "settlement":
                settled.add(tid)
            for leg in d.get("legs", []):
                if d["reason"] == "fill" and decimal(leg["quantity_delta"]) > 0 and not d["context"].get("repair"):
                    key = (leg["market"], leg["side"])
                    filled.setdefault(tid, {})[key] = filled.get(tid, {}).get(key, Decimal(0)) + decimal(leg["quantity_delta"])
        for tid, pnl in totals.items():
            if tid in self.positions:
                continue
            intended = {(leg["ticker"], leg["contract"].lower()): decimal(leg["qty"])
                        for leg in contexts[tid].get("intended_legs", [])}
            status = ("complete" if filled.get(tid) == intended else "partial") if intended else "unknown"
            if tid in repaired:
                status = "repaired"
            if tid not in reported:
                self.kalshi_broker.observe("basket_settled", {"trade_id": tid, "net_pnl": str(pnl), "fill_status": status,
                    "context": contexts[tid], "filled_legs": [{"ticker": t, "side": s, "quantity": str(q)}
                                                              for (t, s), q in filled.get(tid, {}).items()]})
            # Only a complete basket's loss contradicts the arbitrage; a partial one is directional.
            # A hedged set may lose up to the hedge allowance it was placed with.
            allowed = decimal(contexts[tid].get("max_loss") or "0")
            if pnl < -allowed - Decimal("0.005") and status not in ("partial", "repaired"):
                self.halt(f"settled trade {tid} lost ${-pnl:.2f}")

        # Account for fungible contracts across baskets: FIFO closes can change
        # lot provenance without changing the experiment's matched quantities.
        self.repairs = []
        if awaiting or settled & self.positions.keys():
            # Once a trade still holding contracts starts settling, wait for the other payout.
            # FIFO may have moved lot provenance between equivalent baskets. Trades that
            # settled completely (earlier markets on a long-lived pool) must not block repairs.
            return
        by_role: list[list[dict[str, Any]]] = [[], []]
        for lot in state.lots.values():
            for role, outcome in enumerate(self.pair.outcomes):
                if (lot["market"], lot["side"].upper()) in {
                    (outcome.kalshi, outcome.kalshi_side), (outcome.polymarket, outcome.polymarket_side)}:
                    by_role[role].append(lot)
        quantities = [sum((lot["quantity"] for lot in lots), Decimal(0)) for lots in by_role]
        keep = min(quantities)
        for role, lots in enumerate(by_role):
            excess = quantities[role] - keep
            for lot in reversed(lots):
                count = min(excess, lot["quantity"])
                if count > 0:
                    leg = {"ticker": lot["market"], "contract": lot["side"].upper(),
                           "venue": venue_of(lot["market"])}
                    self.repairs.append((leg, count, lot["context"]))
                    excess -= count
        if self.repairs:
            self.halt("unmatched inventory requires automatic sell recovery", recoverable=True)

    def halt(self, reason: str, *, recoverable: bool = False) -> None:
        if reason not in self._halts:
            self.halted = reason
            identifier = self.kalshi_broker.observe("halt", {"reason": reason, "recoverable": recoverable})
            self._halts[reason] = {"id": identifier, "recoverable": recoverable}
            log.error("HALT: %s", reason)

    def exposure(self) -> Decimal:
        return sum((p["capital"] for p in self.positions.values()), Decimal(0))

    def limits(self) -> Decimal:
        cap = min(self.cash, self.bankroll * Decimal(str(self.cfg.max_capital_frac)) - self.exposure())
        if self.cfg.max_total_dollars is not None:
            cap = min(cap, Decimal(str(self.cfg.max_total_dollars)) - self.exposure()
                      - sum((b.state().cash - b.available for b in self.brokers.values()), Decimal(0)))
        if self.cfg.max_basket_dollars is not None:
            cap = min(cap, Decimal(str(self.cfg.max_basket_dollars)))
        return max(cap, Decimal(0))

    def live_block(self) -> str | None:
        """Unknown writes and monitor discrepancies halt; acknowledged orders and
        missing or stale monitor checks pause until reconciliation catches up."""
        unresolved = sum(len(b.orders(("pending", "unknown"))) for b in self.brokers.values())
        if unresolved:
            self.halt(f"{unresolved} order(s) awaiting reconciliation", recoverable=True)
            return "halted"
        busy = any(not resting(o) for b in self.brokers.values() for o in b.orders(("acknowledged",)))
        if not self.live or self.cfg.dry_run:
            return "awaiting_reconciliation" if busy else None
        now = datetime.now(timezone.utc)
        for component in ("account", "polymarket_us"):
            last = self.store.latest_health(component)
            if last is None:
                return f"no_{component}_monitor"
            age = (now - datetime.fromisoformat(last["effective_at"])).total_seconds()
            if age > self.cfg.monitor_max_age or last["data"].get("status") == "failed":
                return f"stale_{component}_monitor"
            mine = [d for d in last["data"].get("discrepancies") or [] if d.get("portfolio") in {b.pool_id for b in self.brokers.values()}]
            if mine:
                self.halt(f"{component} monitor reports {mine[0].get('kind')}: reconcile before trading")
                return "halted"
        return "awaiting_reconciliation" if busy else None

    def _throttled(self, key: tuple, every: float = 300.0) -> bool:
        now = time.monotonic()
        if now - self._last_logged.get(key, -1e18) < every:
            return True
        self._last_logged[key] = now
        return False

    def reject(self, event: str, reason: str, *, every: bool = False, **extra: Any) -> None:
        """Record a refused basket, at most once per reason every 5 minutes unless
        `every` (a refusal after a selected scan, which is itself always recorded)."""
        if every or not self._throttled(("reject", event, reason)):
            self.counters["rejects"] += 1
            self.kalshi_broker.observe("reject", {"event": event, "reason": reason, **extra})

    # -- selected market data and pricing ------------------------------------

    def price_pair(self, recheck: set[tuple[str, str]] | None = None) -> tuple[Basket | None, str]:
        """Read only the prepared pair. No listings, league scans or matching."""
        pair = self.pair
        self.scan_quote = {"experiment_id": self.experiment.id, "status": "error",
                           "legs": [], "routes": [], "books": {},
                           "interval": self.cfg.interval_seconds,
                           "started_at": datetime.now(timezone.utc).isoformat()}
        self.scan_offers = {}
        try:
            markets, schedule, us_market = self.references()
        except QuoteUnavailable as exc:
            return None, str(exc)
        for name, market in markets.items():
            if market["ticker"] != name or market["event_ticker"] != pair.kalshi_event:
                raise ValueError("Kalshi metadata differs from the prepared pair")
            if market["status"] not in ("active", "open"):
                return None, "kalshi_not_trading"
        blocked = self.kalshi_exchange_block(markets)
        if blocked:
            return None, blocked
        if schedule["fee_type"] not in FEE_TYPES:
            return None, "unsupported_kalshi_fees"
        multiplier = decimal(schedule.get("fee_multiplier", "1"))
        try:
            kbooks = {name: self.kalshi_execution_book(name) for name in markets}
        except QuoteUnavailable as exc:
            return None, str(exc)
        self.scan_quote["fee_multiplier"] = multiplier
        self.scan_quote["books"] = {"kalshi": kbooks}
        move = self.kalshi_move(kbooks) if recheck is None else self._kalshi_move
        self.scan_quote["kalshi_move"] = move
        self.scan_quote["kalshi_read_at"] = datetime.now(timezone.utc).isoformat()
        offers: dict[str, list] = {}
        if self.us:
            market = us_market
            if market["slug"] != pair.polymarket_market:
                raise ValueError("Polymarket metadata differs from the prepared pair")
            if market["status"] != "MARKET_STATUS_OPEN":
                return None, "polymarket_not_trading"
            try:
                pbook = self.us_execution_book()
            except QuoteUnavailable as exc:
                return None, str(exc)
            self.scan_quote["books"]["polymarket"] = pbook
            self.scan_quote["source"] = pbook["execution_quote"]
            skew = quote_skew(kbooks, pbook)
            self.scan_quote["quote_skew_seconds"] = skew
            theta = self.theta_override if self.theta_override is not None else decimal(market.get("feeCoefficient", DEFAULT_THETA))
            self.scan_quote["fee_coefficient"] = theta
        else:
            market = self.poly.market_by_slug(pair.polymarket_event)
            if str(market["id"]) != pair.polymarket_market:
                raise ValueError("Polymarket metadata differs from the prepared pair")
            self.poly.remember(market)
            tokens = [o.polymarket.removeprefix("PM:") for o in pair.outcomes]
            pbooks = {token: kalshi_layout(raw) for token, raw in self.poly.books(tokens).items()}
            self.scan_quote["books"]["polymarket"] = pbooks
            self.scan_quote["source"] = {"source": "polymarket_rest"}
        for index, outcome in enumerate(pair.outcomes):
            role = str(index)
            ways = [kalshi_offer(role, outcome.kalshi, kbooks[outcome.kalshi], multiplier, outcome.kalshi_side)]
            if self.us:
                ways.append(polymarket_us_offer(role, outcome.polymarket, pbook, theta, outcome.polymarket_side,
                                                 decimal(market.get("orderPriceMinTickSize") or "0.01")))
            else:
                token = outcome.polymarket.removeprefix("PM:")
                normalized = normalize_market(market, token)
                if normalized["status"] != "active":
                    return None, "polymarket_not_trading"
                ways.append(polymarket_offer(role, outcome.polymarket, pbooks[token], normalized["fee_schedule"]))
            offers[role] = [w for w in ways if (w.ticker, w.contract) in recheck] if recheck else ways
        self.scan_offers = offers
        self.scan_quote["status"] = "ok"
        days = max((datetime.fromisoformat(pair.resolves_at).timestamp() - time.time()) / 86400, 1 / 24)
        if (recheck is None and self.cfg.require_cross and len(offers) == 2
                and all(len(ways) == 2 and all(w.asks for w in ways) for ways in offers.values())
                and max(top_gap((offers["0"][0], offers["1"][1])), top_gap((offers["1"][0], offers["0"][1]))) <= 0):
            # Neither cross-venue pair is profitable even before fees and at the best asks,
            # so no basket can pass: skip sizing. Empty books and capital keep best()'s reasons.
            with self.one_ledger_read():
                if self.limits() >= 1:
                    return None, "no_edge"
        with self.one_ledger_read():
            basket, reason = best(offers, days, self.cfg.risk_free, self.cfg.max_sets, self.limits(),
                        Decimal(str(self.cfg.min_net)), Decimal(str(self.cfg.min_edge)), self.cfg.max_apr,
                        self.cfg.require_cross, fundable=lambda basket: self.budget_block(basket) is None)
        if basket is None:
            return None, reason
        # Filters run after pricing, so a basket they refuse is still recorded (with its
        # legs and limits) and can be judged later: was it real, or noise?
        blocked = self.quote_filter()
        if blocked:
            self.scan_quote["filtered"] = {"reason": blocked, "basket": basket.summary()}
            return None, blocked
        return basket, reason

    def quote_filter(self) -> str | None:
        skew, move = self.scan_quote.get("quote_skew_seconds"), self.scan_quote.get("kalshi_move")
        if skew is not None and self.cfg.max_quote_skew is not None and skew > self.cfg.max_quote_skew:
            return "polymarket_quote_behind"
        if move is not None and self.cfg.kalshi_move_seconds is not None and move > self.cfg.kalshi_move_max:
            return "kalshi_just_moved"
        return None

    def kalshi_move(self, kbooks: dict[str, dict[str, Any]]) -> float | None:
        """Largest change in any Kalshi best bid (either side) over the last
        kalshi_move_seconds, from the tops seen by earlier scans."""
        window = self.cfg.kalshi_move_seconds or 1.0
        now = time.monotonic()
        tops = tuple(top_bid(kbooks[name], side) for name in sorted(kbooks) for side in ("yes", "no"))
        history = self._kalshi_tops
        history.append((now, tops))
        while history and now - history[0][0] > window:
            history.popleft()
        moves = [abs(a - b) for _, old in history for a, b in zip(old, tops)
                 if a is not None and b is not None]
        self._kalshi_move = round(max(moves), 4) if moves else None
        return self._kalshi_move

    def scan(self, *, defer: bool = False, measure_now: bool = True) -> Basket | None:
        """Price the pair. The route diagnostic is measured here, or by finish_scan after
        any order when the caller defers it off the quote-to-order path."""
        self.counters["scans"] += 1
        basket, reason = None, "scan_error"
        try:
            with self.one_ledger_read():
                basket, reason = self.price_pair()
        finally:
            self._pending_scan = {"reason": reason, "candidates": int(basket is not None),
                "pair": self.pair.kalshi_event, "basket": basket.summary() if basket else None,
                "quote": {**self.scan_quote, "reason": reason}}
            self._pending_offers = self.scan_offers
            if measure_now:
                self.measure_scan()
            if not defer:
                self.flush_scan()
        return basket

    def measure_scan(self) -> None:
        """Route diagnostics for the pending scan. Failures never change a trading decision."""
        offers, self._pending_offers = self._pending_offers, {}
        if self._pending_scan is None or not offers or len(self.pair.outcomes) != 2:
            return
        quote = self._pending_scan["quote"]
        try:
            names = {alias: name for name, alias in self.pair.evidence.get("kalshi", [])}
            with self.one_ledger_read():
                quote.update(measure(offers,
                    [names.get(o.kalshi.rsplit("-", 1)[-1], o.kalshi.rsplit("-", 1)[-1]) for o in self.pair.outcomes],
                    self.cfg.max_sets, self.limits(), lambda b: self.budget_block(b) is None))
        except Exception:
            log.exception("Could not measure scan quotes")
            quote.update(status="error", legs=[], routes=[])

    def finish_scan(self) -> None:
        self.measure_scan()
        self.flush_scan()

    def flush_scan(self) -> None:
        """Record the scan. Full books are kept only as evidence for a selected basket;
        a scan repeating the last recorded outcome and prices is recorded only as a
        periodic keepalive."""
        scan, self._pending_scan = self._pending_scan, None
        if scan is None:
            return
        if not scan["candidates"]:
            scan["quote"] = {k: v for k, v in scan["quote"].items() if k != "books"}
        quote = scan["quote"]
        key = (scan["reason"], scan["candidates"], quote.get("status"),
               json.dumps(quote.get("legs"), sort_keys=True, default=str))
        now = time.monotonic()
        if (not scan["candidates"] and self._last_recorded is not None and self._last_recorded[0] == key
                and now - self._last_recorded[1] < SCAN_RECORD_KEEPALIVE):
            return
        self._last_recorded = (key, now)
        self.kalshi_broker.observe("scan_complete", scan)

    # -- execution -------------------------------------------------------------

    def risk_block(self) -> str | None:
        if self.limits() < 1:
            return "no_cash" if self.cash < 1 else "capital_limit"
        return None

    def execute(self, basket: Basket) -> None:
        event = self.pair.kalshi_event
        intended = {(leg["ticker"], leg["contract"]) for leg in basket.legs}
        if self.streaming and not self.changed.is_set():
            # No book or metadata update since this basket was priced: a reprice would
            # read the same books, so the recheck holds without repeating the work.
            current, why, recheck = basket, "ok", "unchanged_books"
        else:
            current, why = self.price_pair(recheck=intended)
            recheck = "repriced"
        if current is None or {(leg["ticker"], leg["contract"]) for leg in current.legs} != intended:
            self.reject(event, "recheck_failed", every=True, recheck=recheck,
                        why=why if current is None else "legs_changed")
            return
        capital_limit = self.limits()
        edge = max(Decimal(str(self.cfg.min_edge)), 1 - capital_limit / current.sets)
        if self.us and self.cfg.profit_slippage:
            def fundable(leg: dict[str, Any], price: Decimal, quantity: int = current.sets) -> bool:
                candidate = {**leg, "limit": str(price)}
                return self.brokers[leg["venue"]].check({"ticker": leg["ticker"], **buy(candidate),
                                                       "count": str(quantity)})["status"] == "ready"
            widened = split_limits(current.legs, current.sets, edge, fundable)
            if widened is None:
                self.reject(event, "slippage_profit_floor", every=True)
                return
            current.legs = widened
            if sum(current.sets * decimal(l["limit"]) + decimal(l["fee"]) for l in widened) > self.limits():
                self.reject(event, "slippage_capital_limit", every=True)
                return
        blocked = self.check_basket(current)
        if blocked:
            self.reject(event, "basket_preflight", detail=blocked)
            return
        trade_id = uuid.uuid4().hex[:12]
        context = {"trade_id": trade_id, "experiment_id": self.experiment.id, "strategy": STRATEGY,
                   "kalshi_event": event, "polymarket_event": self.pair.polymarket_event,
                   "pair": asdict(self.pair), "sets": current.sets, "intended_legs": current.legs,
                   "expected_net": str(current.net), "edge": str(current.edge), "apr": current.apr, "days": current.days,
                   "recheck": recheck}
        legs, context["first_leg"] = self.leg_order(current.legs)
        target, outcomes, sent = Decimal(current.sets), [], []
        failure: BaseException | None = None
        attempted: tuple[dict[str, Any], str] | None = None
        diagnostics: list[tuple[str, dict[str, Any]]] = []
        try:
            first_price, first_fees, first_cost = Decimal(0), Decimal(0), Decimal(0)
            first_quantity = Decimal(0)
            for index, leg in enumerate(legs):
                if target < 1:
                    break
                if self.us and self.cfg.profit_slippage and index == 1:
                    revised = second_limit(leg, int(target), edge, first_price, first_fees / first_quantity,
                                           lambda p: fundable(leg, p, int(target))
                                           and first_cost + cost(leg, p, int(target)) <= capital_limit)
                    if revised is None:
                        outcomes.append({"status": "profit_floor", "filled": "0", "ticker": leg["ticker"]})
                        break
                    leg = {**leg, "limit": str(revised)}
                    diagnostics.append(("slippage_reprice", {"trade_id": trade_id, "leg": leg,
                        "first_price_bound": str(first_price), "first_fees": str(first_fees), "sets": int(target)}))
                quotes = []
                if self.kalshi_stream is not None:
                    for ticker, _ in self.pair.contracts("kalshi"):
                        quotes.append({"ticker": ticker, **self.kalshi_execution_book(ticker)["execution_quote"]})
                if self.us:
                    quotes.append({"ticker": "PMUS:" + self.pair.polymarket_market,
                                   **self.us_execution_book()["execution_quote"]})
                identifier = str(uuid.uuid4())
                attempted = (leg, identifier)
                result = self.brokers[venue_of(leg["ticker"])].submit({"client_order_id": identifier, "ticker": leg["ticker"], **buy(leg), "count": str(int(target)),
                                             "time_in_force": "immediate_or_cancel",
                                             "self_trade_prevention_type": "taker_at_cross"}, {**context, "execution_quotes": quotes})
                got = decimal(result.get("filled") or "0")
                outcomes.append({"ticker": leg["ticker"], "venue": leg["venue"], "asked": str(int(target)),
                                 "status": result["status"], "filled": str(got)})
                if result.get("status") not in TERMINAL or "filled" not in result:
                    # Never send the next leg (or an unwind) on a guess about this one.
                    self.halt(f"order on {leg['ticker']} has an unknown outcome", recoverable=True)
                    sent.append((leg, got))
                    break
                sent.append((leg, got))
                target = min(target, got)
                if self.us and self.cfg.profit_slippage and got > 0:
                    evidence = result.get("execution")
                    if evidence is None or decimal(evidence["quantity"]) != got:
                        self.halt("missing execution evidence; reconcile before repair", recoverable=True)
                        break
                    price_bound = (decimal(evidence["yes_price_max"]) if leg["contract"] == "YES"
                                   else 1 - decimal(evidence["yes_price_min"]))
                    fees = decimal(evidence["fee"])
                    if index == 0:
                        first_quantity, first_price, first_fees = got, price_bound, fees
                        notional = decimal(evidence["yes_notional"])
                        first_cost = (notional if leg["contract"] == "YES" else got - notional) + fees
                    elif 1 - first_price - first_fees / first_quantity - price_bound - fees / got < edge:
                        failure = ValueError("matched fill bounds fall below the profit floor; repairing both legs")
                        break
        except Exception as exc:
            failure = exc
            outcomes.append({"status": "error", "error": f"{type(exc).__name__}: {exc}"[:200]})
            if attempted is not None:
                failed_leg, identifier = attempted
                rows = [o for o in self.brokers[venue_of(failed_leg["ticker"])].orders()
                        if o["client_order_id"] == identifier]
                if rows and rows[0]["status"] in ("pending", "unknown", "acknowledged"):
                    self.halt(f"order {identifier} may have executed; reconcile before repairing this experiment", recoverable=True)
                elif rows and not any(leg is failed_leg for leg, _ in sent):
                    sent.append((failed_leg, decimal(rows[0]["filled"])))
        # A known failure still needs repair of fills already obtained. Unknown writes
        # retain every holding and reservation until authoritative recovery is available.
        keep = target if failure is None and len(sent) == len(legs) else Decimal(0)
        for leg, got in ([] if self.halted else sent):
            if got <= keep:
                continue
            try:
                outcome = self.unwind(leg, got - keep, context)
                outcomes.append(outcome)
                if outcome["status"] not in TERMINAL or decimal(outcome["sold"]) < got - keep:
                    self.halt("incomplete basket repair; waiting for automatic sell recovery", recoverable=True)
                    break
            except Exception as exc:
                outcomes.append({"status": "repair_error", "ticker": leg["ticker"], "error": str(exc)[:200]})
                self.halt("basket repair failed; waiting for automatic sell recovery", recoverable=True)
                failure = failure or exc
                break
        with self.store.transaction():
            for kind, data in diagnostics:
                self.kalshi_broker.observe(kind, data)
            self.kalshi_broker.observe("basket_execution", {"context": context, "outcomes": outcomes})
        self.resume()
        if failure is not None:
            # Keep the recovery loop alive after a transport failure. Durable
            # broker intent, acknowledgement and fills determine the next action.
            log.error("basket execution failed: %s", failure)
        if any(decimal(o.get("filled") or "0") > 0 for o in outcomes):
            self.counters["baskets"] += 1
        log.info("BASKET %s %s sets, expected net %s; actual %s", event, current.sets, current.net, outcomes)

    @property
    def streaming(self) -> bool:
        return self.kalshi_stream is not None and self.stream_book is not None

    def quiet_seconds(self) -> dict[str, float]:
        """Per venue, seconds since its priced book last received an update (streams only)."""
        books = self.scan_quote.get("books") or {}
        ages: dict[str, float] = {}
        for book in (books.get("kalshi") or {}).values():
            age = (book.get("execution_quote") or {}).get("receive_age_seconds")
            if age is not None:
                ages["kalshi"] = max(ages.get("kalshi", 0.0), float(age))
        age = ((books.get("polymarket") or {}).get("execution_quote") or {}).get("receive_age_seconds")
        if age is not None:
            ages[self.pair.venue] = float(age)
        return ages

    def leg_order(self, legs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
        """The lagging venue's leg first: when one book has gone quiet while the other
        moved, the quiet book holds the quote most likely to be repriced away. Without
        a clear lag, the thinnest book first: it is the leg most likely to come up short."""
        ages = self.quiet_seconds()
        venues = [leg["venue"] for leg in legs]
        if len(set(venues)) == 2 and all(v in ages for v in venues) \
                and abs(ages[venues[0]] - ages[venues[1]]) > LAGGING_LEG_SECONDS:
            older = max(venues, key=lambda v: ages[v])
            return sorted(legs, key=lambda leg: leg["venue"] != older), "lagging_venue"
        return sorted(legs, key=lambda leg: decimal(leg["depth"])), "thinnest_book"

    def unwind(self, leg: dict[str, Any], count: Decimal, context: dict[str, Any]) -> dict[str, Any]:
        """Sell excess at visible bids, without an entry-price loss floor."""
        ticker, venue = leg["ticker"], venue_of(leg["ticker"])
        if venue == "kalshi":
            market = self.references()[0][ticker]
            trading = market["status"] in ("open", "active")
            book = self.kalshi_execution_book(ticker) if trading else {}
        elif self.us:
            trading = self.references()[2]["status"] == "MARKET_STATUS_OPEN"
            book = self.us_execution_book() if trading else {}
        else:
            token = ticker.removeprefix("PM:")
            market = self.poly.market_by_slug(self.pair.polymarket_event)
            trading = normalize_market(market, token)["status"] == "active"
            book = kalshi_layout(self.poly.books([token])[token]) if trading else {}
        quantity, floor = Decimal(0), Decimal(0)
        for price, depth in book_levels(book)[leg["contract"].lower()]:
            if not 0 < price < 1:
                continue
            quantity += min(depth, count - quantity)
            floor = price
            if quantity >= count:
                break
        if quantity == 0:
            return {"ticker": ticker, "venue": venue, "unwind": str(count), "sold": "0",
                    "status": "no_liquidity" if trading else "market_closed"}
        no = leg["contract"] == "NO"  # orders are on the YES book: selling NO is buying YES at 1 - price
        result = self.brokers[venue].submit({"ticker": ticker, "side": "bid" if no else "ask",
                                     "count": str(quantity), "price": str(1 - floor if no else floor),
                                     "time_in_force": "immediate_or_cancel",
                                     "self_trade_prevention_type": "taker_at_cross", "reduce_only": True},
                                    {**context, "repair": "unwind"})
        self.counters["unwinds"] += 1
        sold = decimal(result.get("filled") or "0")
        return {"ticker": leg["ticker"], "venue": leg["venue"], "unwind": str(count), "sold": str(sold),
                "status": result["status"], "floor": str(floor)}

    def recover(self) -> None:
        """One recovery pass; outstanding intents fence retries across restarts."""
        if any(not h["recoverable"] for h in self._halts.values()) or self.live_block():
            return
        self.validate_inventory()
        if self.repairs:
            # Recompute after each reconciled sale, since FIFO can change lots.
            # Submit at most one repair per scan and never enter a new basket here.
            leg, count, context = self.repairs[0]
            try:
                outcome = self.unwind(leg, count, context)
                self.kalshi_broker.observe("recovery_attempt", {"context": context, "outcome": outcome})
            except QuoteUnavailable as exc:
                if not self._throttled(("recovery_quote", str(exc)), 5):
                    self.kalshi_broker.observe("recovery_waiting", {"reason": str(exc), "context": context})
                    log.warning("Recovery waiting for current quotes: %s", exc)
            except Exception as exc:
                self.kalshi_broker.observe("recovery_attempt", {"context": context,
                    "outcome": {"ticker": leg["ticker"], "status": "error", "error": str(exc)[:200]}})
                log.error("automatic sell recovery failed: %s", exc)
            self.resume()
        if not self.repairs and not self.live_block() and all(h["recoverable"] for h in self._halts.values()):
            for h in self._halts.values():
                self.kalshi_broker.observe("halt_cleared", {"halt_id": h["id"],
                    "reason": "Automatic recovery: reconciled holdings have no unmatched contracts"})
            self.resume()

    # -- hedged execution ------------------------------------------------------

    def make(self, basket: Basket | None) -> None:
        """One scan of hedged execution: take a basket when the asks already lock the
        edge, otherwise keep the best resting Kalshi bid shown (place, move or cancel)."""
        if basket is not None:
            if self.maker is not None:
                # Bids on the same market net against a taker basket's legs: clear first.
                self.cancel_maker("taking")
                return
            block = self.risk_block()
            if block:
                self.reject(self.pair.kalshi_event, block)
                return
            self.execute(basket)
            return
        want, why = self.maker_quote()
        if self._pending_scan is not None:
            self._pending_scan["quote"]["maker"] = {"reason": why, **(want.summary() if want else {})}
        current = self.maker
        if current is not None:
            if current["canceling"]:
                return  # the new bid goes up once the old one is gone
            if want is None:
                self.cancel_maker(why)
            elif (want.key() != current["quote"].key()
                    and time.monotonic() - current["placed_at"] >= self.cfg.maker_reprice_seconds):
                self.cancel_maker("reprice")
            return
        if want is not None:
            self.place_maker(want)

    def maker_quote(self) -> tuple[hedging.MakerQuote | None, str]:
        """The bid to rest now, or (None, why): the best candidate that does not net
        against held contracts. A new bid must also pass the basket preflight (funding,
        halts, monitors); the bid already resting holds cash, so it is compared only."""
        if self.scan_quote.get("status") != "ok" or not self.scan_offers:
            return None, "no_quotes"
        kbooks = (self.scan_quote.get("books") or {}).get("kalshi") or {}
        _, schedule, _ = self.references()
        with self.one_ledger_read():
            sets = max(1, min(self.cfg.max_sets, int(self.limits()))) if self.maker else min(self.cfg.max_sets, int(self.limits()))
            candidates, why = hedging.quotes(self.scan_offers, kbooks, sets,
                                             Decimal(str(self.cfg.min_edge)), hedging.maker_rate(schedule))
            for candidate in candidates:
                legs = self.maker_legs(candidate)
                if self.maker is not None:
                    blocked = self.inventory_conflict(legs)
                else:
                    blocked = self.check_basket(Basket(candidate.sets, legs=legs))
                if blocked is None:
                    return candidate, "ok"
                why = f"maker_blocked: {blocked}"
        return None, why

    def inventory_conflict(self, legs: list[dict[str, Any]]) -> str | None:
        """Buying a leg whose opposite side is held would close it instead of adding a set."""
        for leg in legs:
            if any(lot["market"] == leg["ticker"] and lot["side"].upper() != leg["contract"]
                   for lot in self.brokers[venue_of(leg["ticker"])].state().lots.values()):
                return "basket conflicts with existing inventory; reconcile before adding a set"
        return None

    def maker_legs(self, quote: hedging.MakerQuote) -> list[dict[str, Any]]:
        h = quote.hedge
        hedge_fee = (Decimal(str(h["fee_coefficient"])) * quote.sets * h["ask"] * (1 - h["ask"])).quantize(
            Decimal("0.01"), rounding="ROUND_CEILING")
        _, schedule, _ = self.references()
        return [{"role": quote.role, "venue": "kalshi", "ticker": quote.ticker, "contract": quote.contract,
                 "qty": quote.sets, "limit": str(quote.limit), "liquidity": "maker",
                 "fee": str(hedging.maker_fee(hedging.maker_rate(schedule), quote.limit, quote.sets))},
                {"role": h["role"], "venue": h["venue"], "ticker": h["ticker"], "contract": h["contract"],
                 "qty": quote.sets, "limit": str(h["ask"]), "liquidity": "taker", "fee": str(hedge_fee),
                 "tick": str(h["tick"]), "fee_coefficient": str(h["fee_coefficient"])}]

    def place_maker(self, quote: hedging.MakerQuote) -> None:
        legs = self.maker_legs(quote)
        context = {"trade_id": uuid.uuid4().hex[:12], "experiment_id": self.experiment.id, "strategy": STRATEGY,
                   "kalshi_event": self.pair.kalshi_event, "polymarket_event": self.pair.polymarket_event,
                   "pair": asdict(self.pair), "sets": quote.sets, "intended_legs": legs,
                   "expected_net": str(quote.edge * quote.sets), "edge": str(quote.edge),
                   "execution": "hedge", "maker": True, "quote": quote.summary(),
                   "max_loss": str(quote.sets * Decimal(str(self.cfg.hedge_max_loss)))}
        identifier = str(uuid.uuid4())
        result = self.kalshi_broker.submit({"client_order_id": identifier, "ticker": quote.ticker,
            **buy({"contract": quote.contract, "limit": str(quote.limit)}), "count": str(quote.sets),
            "time_in_force": "good_till_canceled", "post_only": True}, context)
        if result.get("status") != "resting":
            self.reject(self.pair.kalshi_event, "maker_" + str(result.get("reason") or result.get("status")))
            return
        self.counters["maker_orders"] += 1
        self.maker = {"id": identifier, "quote": quote, "context": context,
                      "placed_at": time.monotonic(), "canceling": False}

    def cancel_maker(self, reason: str) -> None:
        """Send the resting bid's cancel. It may still fill until the cancel lands."""
        maker = self.maker
        if maker is None or maker["canceling"]:
            return
        maker["canceling"], maker["cancel_reason"] = True, reason
        self.kalshi_broker.cancel(maker["id"])

    def tend_maker(self) -> None:
        """Book the resting bid's new fills, hedge them, and forget the bid once it is done."""
        maker = self.maker
        if maker is None:
            return
        try:
            result = self.kalshi_broker.adapter.poll(self.kalshi_broker, maker["id"])
        except (QuoteUnavailable, httpx.HTTPError, TimeoutError, ConnectionError) as exc:
            if not self._throttled(("maker_poll", type(exc).__name__), 5):
                log.warning("Resting bid poll waiting for current data: %s", exc)
            return
        new = decimal(result.get("new") or "0")
        if new > 0:
            self.hedge(maker, new, result.get("execution"))
        if result["status"] != "resting":
            self.maker = None
            self.resume()

    def hedge(self, maker: dict[str, Any], quantity: Decimal, execution: dict[str, str] | None) -> None:
        """Buy the other outcome on Polymarket US for contracts just filled on Kalshi."""
        quote: hedging.MakerQuote = maker["quote"]
        context = maker["context"]
        outcomes: list[dict[str, Any]] = [{"ticker": quote.ticker, "venue": "kalshi", "liquidity": "maker",
                                           "status": "filled", "filled": str(quantity)}]
        got = Decimal(0)
        try:
            if execution is None or decimal(execution["quantity"]) != quantity:
                raise ValueError("resting bid fill has no execution evidence")
            notional = decimal(execution["yes_notional"])
            per_set = ((notional if quote.contract == "YES" else quantity - notional)
                       + decimal(execution["fee"])) / quantity
            outcomes[0]["price_per_set"] = str(per_set)
            leg = {**quote.hedge, "tick": str(quote.hedge["tick"]), "fee_coefficient": str(quote.hedge["fee_coefficient"])}
            count = int(quantity)
            allowance = Decimal(str(self.cfg.hedge_max_loss))
            limit = limit_for(leg, count, lambda n: n * (1 + allowance - per_set),
                              lambda p: self.poly_broker.check({"ticker": leg["ticker"], **buy({**leg, "limit": str(p)}),
                                                               "count": str(count)})["status"] == "ready") if count else None
            if limit is None:
                outcomes.append({"ticker": leg["ticker"], "venue": leg["venue"], "status": "no_hedge_price", "filled": "0"})
            else:
                identifier = str(uuid.uuid4())
                result = self.poly_broker.submit({"client_order_id": identifier, "ticker": leg["ticker"],
                    **buy({**leg, "limit": str(limit)}), "count": str(count), "time_in_force": "immediate_or_cancel",
                    "self_trade_prevention_type": "taker_at_cross"},
                    {**context, "maker": False, "hedge_of": maker["id"]})
                got = decimal(result.get("filled") or "0")
                outcomes.append({"ticker": leg["ticker"], "venue": leg["venue"], "liquidity": "taker",
                                 "asked": str(count), "limit": str(limit), "status": result.get("status"), "filled": str(got)})
                if result.get("status") not in TERMINAL or "filled" not in result:
                    self.halt(f"order on {leg['ticker']} has an unknown outcome", recoverable=True)
        except Exception as exc:
            outcomes.append({"status": "error", "error": f"{type(exc).__name__}: {exc}"[:200]})
            log.error("hedge failed: %s", exc)
        if got < quantity:
            # Unmatched Kalshi contracts: stop adding to them. Automatic recovery sells them back.
            self.cancel_maker("hedge_short")
        self.kalshi_broker.observe("hedge_execution", {"context": context, "maker_order": maker["id"],
                                                        "outcomes": outcomes})
        self.counters["hedges"] += 1
        if got > 0:
            self.counters["baskets"] += 1
        self.resume()
        log.info("HEDGE %s: %s filled on Kalshi at %s, hedged %s", self.pair.kalshi_event, quantity,
                 quote.limit, outcomes[1:] if len(outcomes) > 1 else "nothing")

    def close_maker(self) -> None:
        """At the end of a run: book and hedge any last fills, then take the bid down."""
        if self.maker is None:
            return
        try:
            self.tend_maker()
        except Exception:
            log.exception("Could not book the resting bid's last fills")
        if self.maker is not None:
            self.kalshi_broker.adapter.resting.pop(self.maker["id"], None)
            self.kalshi_broker.finish(self.maker["id"], "canceled")
            self.maker = None

    # -- run -------------------------------------------------------------------

    def step(self, *, scan_quotes: bool = True) -> None:
        if os.path.exists(os.path.join(self.diagnostics, "KILL")):
            self.halt("kill switch file present")
        self.resume()
        if self.maker is not None:
            # Fills of the resting bid are hedged first, whatever else is going on.
            self.tend_maker()
        if self.halted:
            self._entry_waiting = True
            self.cancel_maker("halted")
            self.recover()
            return
        pause = self.live_block()
        if pause:
            self._entry_waiting = True
            self.cancel_maker(pause)
            if not self._throttled(("live_block", pause), 60):
                self.kalshi_broker.observe("live_paused", {"reason": pause})
            return
        if not scan_quotes and not self._entry_waiting:
            return
        self._entry_waiting = False
        try:
            basket = self.scan(defer=True, measure_now=False)
            reason = str(self._pending_scan["reason"]) if self._pending_scan else "unknown"
            if reason != self._pause_reason:
                log.info("Execution scan: %s", reason)
                self._pause_reason = reason
            if self.cfg.execution == "hedge":
                self.make(basket)
                return
            if basket is None:
                return
            block = self.risk_block()
            if block:
                self.reject(self.pair.kalshi_event, block)
                return
            self.execute(basket)
        except (QuoteUnavailable, httpx.HTTPError, TimeoutError, ConnectionError) as exc:
            reason = str(exc) if isinstance(exc, QuoteUnavailable) else type(exc).__name__
            if reason != self._pause_reason:
                log.warning("Execution paused: %s; waiting for current data", reason)
                self.kalshi_broker.observe("execution_paused", {"reason": reason})
                self._pause_reason = reason
            # A resting bid priced from data that is no longer current comes down.
            self.cancel_maker(reason)
        finally:
            # Route diagnostics and the scan record come after any order.
            self.finish_scan()

    def order_clients(self) -> list[Any]:
        """Clients that send real orders: none in paper or dry-run mode."""
        if not self.live or self.cfg.dry_run:
            return []
        clients = [getattr(b.adapter, attr) for b in self.brokers.values()
                   for attr in ("api", "client") if hasattr(getattr(b.adapter, attr, None), "warm")]
        return list({id(c): c for c in clients}.values())

    def run(self, once: bool = False) -> None:
        deadline = time.monotonic() + self.cfg.duration_minutes * 60 if self.cfg.duration_minutes else None
        warmer = None
        if self.cfg.warm_seconds and self.order_clients():
            warmer = ConnectionWarmer(self.order_clients(), self.cfg.warm_seconds)
            warmer.start()
        scan_quotes = True
        try:
            while True:
                started = time.monotonic()
                changed = self.changed.consume()
                scan_quotes = scan_quotes or changed
                self.step(scan_quotes=scan_quotes)
                if not self._throttled(("heartbeat",), 5):
                    self.kalshi_broker.observe("heartbeat", {"cash": str(self.cash), "exposure": str(self.exposure()),
                        "open_trades": len(self.positions), "halted": self.halted, "counters": dict(self.counters)})
                if once or (deadline and time.monotonic() >= deadline):
                    break
                wait = max(0.0, self.cfg.interval_seconds - (time.monotonic() - started))
                if deadline:
                    wait = max(0.0, min(wait, deadline - time.monotonic()))
                if self.cfg.execution_websocket:
                    gap = min(wait, max(0.0, self.cfg.min_scan_seconds - (time.monotonic() - started)))
                    if gap:
                        time.sleep(gap)  # updates meanwhile are kept in `changed`
                    scan_quotes = self.changed.wait(max(0.0, wait - gap))
                else:
                    time.sleep(wait)
                    scan_quotes = True
        finally:
            self.close_maker()
            if warmer is not None:
                warmer.close()
            if self.metadata is not None:
                self.metadata.close()
            if self.kalshi_stream is not None:
                self.kalshi_stream.close()
            if self.stream_book is not None:
                self.stream_book.close()
            self.kalshi_broker.observe("run_stop", {"cash": str(self.cash), "counters": dict(self.counters)})


def top_bid(book: dict[str, Any], side: str) -> float | None:
    levels = (book.get("orderbook_fp") or {}).get(f"{side}_dollars") or []
    return max((float(price) for price, size in levels if float(size) > 0), default=None)


def quote_skew(kbooks: dict[str, dict[str, Any]], pbook: dict[str, Any]) -> float | None:
    """Seconds the Polymarket book's exchange time trails the newest Kalshi book's;
    None when either side carries no exchange time (REST books)."""
    poly = (pbook.get("execution_quote") or {}).get("exchange_time")
    kalshi = [t for b in kbooks.values() if (t := (b.get("execution_quote") or {}).get("exchange_time")) is not None]
    if poly is None or not kalshi:
        return None
    return max(kalshi) - float(poly)


def resting(order: dict[str, Any]) -> bool:
    """A resting maker bid of hedged execution (live until filled or canceled)."""
    return bool(order["context"].get("maker"))


def buy(leg: dict[str, Any]) -> dict[str, str]:
    """Orders are on the YES book: buying NO at p is an ask (selling YES) at 1 - p."""
    if leg["contract"] == "NO":
        return {"side": "ask", "price": str(1 - decimal(leg["limit"]))}
    return {"side": "bid", "price": leg["limit"]}
