"""Failure replay: every live incident as a test that every template strategy runs.

A strategy's `tests/test_replay.py` builds a `Harness` around its own engine and runs
every case in `CASES` (see `strategies/_template/tests/test_replay.py`). czquant runs
them against the plain `BasketEngine` too.

Adding an incident: write one function that takes a `Harness`, decorate it with
`@incident("YYYY-MM-DD", "one-line story")`, and assert what must never happen again.
Use `FakeKalshi` for the venue: it fills IOC orders against books you set, refuses what
Kalshi refuses, and keeps its own account so the ledger can be checked against it.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

import httpx

from .basket import Book, Leg, Opportunity, Quote, quote
from .paper import Paper
from .store import Store, decimal

# --------------------------------------------------------------------------- fakes

def http_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://kalshi.test/portfolio/orders")
    return httpx.HTTPStatusError(f"{code}", request=request, response=httpx.Response(code, request=request))


log = logging.getLogger(__name__)
PRICE = re.compile(r"^(0|1)\.\d{2,4}$")


class FakeKalshi:
    """A Kalshi stand-in: public books for paper pools, and a live adapter with an account.

    `script[ticker]` is a list consumed one entry per order on that ticker: an exception
    to raise (not filled), or a number capping the fill. Live fills are booked into the
    ledger at once, as the account monitor would.
    """
    venue = "kalshi"
    mode = "live"
    takes_broker = True

    def __init__(self, cash: str = "1000"):
        self.yes: dict[str, list[list[Decimal]]] = {}  # YES bids [[price, qty]], best first
        self.no: dict[str, list[list[Decimal]]] = {}  # NO bids
        self.status: dict[str, str] = {}
        self.script: dict[str, list[Any]] = {}
        self.cash = decimal(cash)
        self.position: dict[str, Decimal] = {}  # signed YES contracts per market
        self.orders: list[dict] = []

    def set_book(self, ticker: str, bid: tuple[float, float] | None = None, ask: tuple[float, float] | None = None) -> None:
        """Top of the YES book: a bid (price, qty) and an ask (price, qty)."""
        self.yes[ticker] = [[decimal(str(bid[0])), decimal(str(bid[1]))]] if bid else []
        self.no[ticker] = [[decimal(str(round(1 - ask[0], 6))), decimal(str(ask[1]))]] if ask else []
        self.status[ticker] = "active"

    # paper client
    def book(self, ticker: str) -> dict:
        return {"orderbook_fp": {"yes_dollars": [[str(p), str(q)] for p, q in self.yes.get(ticker, [])],
                                 "no_dollars": [[str(p), str(q)] for p, q in self.no.get(ticker, [])]}}

    def market(self, ticker: str) -> dict:
        return {"ticker": ticker, "status": self.status.get(ticker, "active"), "series_ticker": "FAKE"}

    def get(self, path: str, params: Any = None) -> dict:
        return {"series": {"fee_type": "quadratic", "fee_multiplier": 1}}

    # live adapter
    def create_order(self, order: dict, broker: Any) -> dict:
        self.orders.append(dict(order))
        identifier, ticker = order["client_order_id"], order["ticker"]
        step = (self.script.get(ticker) or [None]).pop(0) if self.script.get(ticker) else None
        if isinstance(step, BaseException):
            raise step
        if not PRICE.match(order["price"]):
            raise http_error(400)  # Kalshi: "invalid price precision"
        limit, want = decimal(order["price"]), decimal(order["count"])
        if step is not None:
            want = min(want, decimal(str(step)))
        held = self.position.get(ticker, Decimal(0))
        if order.get("reduce_only"):
            closable = held if order["side"] == "ask" else -held
            if decimal(order["count"]) > max(closable, Decimal(0)):
                broker.finish(identifier, "rejected")
                return {"client_order_id": identifier, "status": "rejected", "filled": "0"}
        # A bid takes NO bids (YES asks at 1 - p); an ask takes YES bids.
        levels = self.no[ticker] if order["side"] == "bid" else self.yes[ticker]
        fills, left = [], want
        for level in levels:
            yes = 1 - level[0] if order["side"] == "bid" else level[0]
            if left <= 0 or (yes > limit if order["side"] == "bid" else yes < limit):
                continue
            take = min(left, level[1])
            level[1] -= take
            left -= take
            if take > 0:
                fills.append((yes, take))
        qty = want - left
        for index, (yes, take) in enumerate(fills):
            fee = (Decimal("0.07") * take * yes * (1 - yes)).quantize(Decimal("0.01"), rounding="ROUND_CEILING")
            sign = 1 if order["side"] == "bid" else -1
            netted = min(take, max(Decimal(0), -sign * self.position.get(ticker, Decimal(0))))
            self.cash += -(take * yes if sign == 1 else take * (1 - yes)) + netted - fee
            self.position[ticker] = self.position.get(ticker, Decimal(0)) + sign * take
            broker.fill(identifier, str(take), str(yes), str(fee), f"fake:{identifier}:{index}", {"fake": True})
        status = "filled" if qty == decimal(order["count"]) else "canceled"
        broker.finish(identifier, status)
        notional = sum((y * t for y, t in fills), Decimal(0))
        fee_total = sum(((Decimal("0.07") * t * y * (1 - y)).quantize(Decimal("0.01"), rounding="ROUND_CEILING")
                         for y, t in fills), Decimal(0))
        return {"client_order_id": identifier, "status": status, "filled": str(qty),
                **({"execution": {"quantity": str(qty), "yes_notional": str(notional), "fee": str(fee_total)}}
                   if qty else {})}

    def sent(self, reduce_only: bool | None = None) -> list[dict]:
        return [o for o in self.orders if reduce_only is None or bool(o.get("reduce_only")) == reduce_only]


class PaperFake(Paper):
    """czquant's paper venue reading FakeKalshi's books, with no delay."""

    def __init__(self, fake: FakeKalshi):
        super().__init__(fake, latency=0.0, fee_schedule=lambda m: {"fee_type": "quadratic", "fee_multiplier": 1})


@dataclass
class FakeBooks:
    """Book source over FakeKalshi: `age` seconds old, and a stream `feed_lag` behind (None = polled)."""
    fake: FakeKalshi
    clock: Callable[[], float]
    age: float = 0.0
    feed_lag: float | None = None

    def snapshot(self, tickers: list[str]) -> dict[str, Book]:
        return {t: Book.from_kalshi(self.fake.book(t), self.clock() - self.age) for t in tickers if t in self.fake.yes}

    def lag(self) -> float | None:
        return self.feed_lag


def always_detector(event: str, info: dict, books: dict[str, Book]) -> Opportunity | None:
    """Buy YES on every leg at the ask, whatever the price: forces the engine past detection."""
    if any(not books[t].yes_asks for t in info["tickers"]):
        return None
    return Opportunity(event, [Leg(t, "bid", list(books[t].yes_asks)) for t in info["tickers"]], 1.0, info.get("days", 1.0))


# --------------------------------------------------------------------------- harness

class Target(Protocol):
    """What a case drives: the strategy's engine, or an adapter around it.

    `execute(quote)` sends a priced basket through the strategy's real send path and returns
    {"trade_id", "outcomes"} (or {"trade_id", "refused"}); an unclear send error raises.
    `scan()` runs one detection and entry pass on the harness books (two YES asks summing
    below $1, so any sum-check-like detector sees an opportunity). `reconcile()` returns the
    `basket_reconcile` records it wrote.
    """
    broker: Any

    @property
    def halted(self) -> str | None: ...

    def execute(self, q: Quote) -> dict: ...
    def scan(self) -> None: ...
    def reconcile(self) -> list[dict]: ...
    def resume(self) -> None: ...
    def exposure(self, event: str | None = None) -> float: ...


TargetFactory = Callable[..., Target]
DEFAULTS = {"min_gap_age": 0.0, "unwind_delay": 0.0, "reconcile_after": 0.0, "cooldown": 0.0, "miss_cooldown": 0.0,
            "max_apr": None, "min_net": 0.0, "risk_free": 0.0}
EVENT = "KXFAKE-E"


@dataclass
class Harness:
    """`make_engine(store, pool, adapter, books, universe, **config)` returns a `Target` for
    the strategy with these config overrides (names from czquant.basket.EngineConfig):
    live, min_gap_age, unwind_delay, unwind_attempts, reconcile_after, cooldown,
    miss_cooldown, max_apr, min_net, risk_free, max_sets, max_event_frac, max_total_frac,
    max_feed_lag, max_book_age, hold_trades. `books` is a FakeBooks whose `feed_lag` and
    `age` the cases change; `universe` is {event: {"tickers", "days", "fee_mult"}}."""
    root: Path
    make_engine: TargetFactory
    fake: FakeKalshi = field(default_factory=FakeKalshi)
    books: Any = None
    universe: dict = field(default_factory=dict)
    pool: str = ""
    adapter: Any = None
    config: dict = field(default_factory=dict)

    def clock(self) -> float:
        return time.time()

    @property
    def tickers(self) -> list[str]:
        return self.universe[EVENT]["tickers"]

    def setup(self, mode: str = "live", cash: str = "1000", legs: int = 2, ask: float = 0.45, depth: float = 100,
              bid: float | None = None, **config: Any) -> tuple[Target, FakeKalshi, Store]:
        """One event with `legs` legs, each YES ask `ask` x `depth` and YES bid `bid` x `depth`."""
        store = Store(self.root)
        self.fake = fake = FakeKalshi(cash)
        tickers = [f"{EVENT}-{chr(65 + i)}" for i in range(legs)]
        for t in tickers:
            fake.set_book(t, bid=(bid if bid is not None else round(ask - 0.02, 4), depth), ask=(ask, depth))
        self.pool = pool = f"replay-{mode}"
        if not any(p["id"] == pool for p in store.pools()):
            if mode == "live":
                store.create_pool(pool, "kalshi", cash, "live", subaccount=1)
                store.append("transaction", {"reason": "funding", "cash_delta": cash, "external_delta": cash,
                                             "fee": "0", "legs": []}, pool)
            else:
                store.create_pool(pool, "kalshi", cash)
        self.adapter = fake if mode == "live" else PaperFake(fake)
        self.books = FakeBooks(fake, self.clock)
        self.universe = {EVENT: {"tickers": tickers, "days": 2.0, "fee_mult": 1.0}}
        self.config = {**DEFAULTS, "live": mode == "live", **config}
        return self.make_engine(store, pool, self.adapter, self.books, self.universe, **self.config), fake, store

    def restart(self, **config: Any) -> Target:
        """A new engine on the same pool, venue and books: what a process restart sees."""
        return self.make_engine(Store(self.root), self.pool, self.adapter, self.books, self.universe,
                                **{**self.config, **config})


def basket(h: Harness, sets: int, side: str = "bid") -> Quote:
    """A priced basket on every leg of the harness event, at the current asks (or bids)."""
    books = h.books.snapshot(h.tickers)
    legs = [Leg(t, side, list(books[t].yes_asks if side == "bid" else books[t].yes_bids)) for t in h.tickers]
    payout = 1.0 if side == "bid" else float(len(legs) - 1)
    q = quote(Opportunity(EVENT, legs, payout, 2.0), sets, 0.0)
    assert q is not None, "harness books too thin for the basket"
    return q


def held(store: Store, pool: str) -> dict[str, Decimal]:
    """Signed YES contracts per market in the pool's ledger."""
    out: dict[str, Decimal] = {}
    from .accounting import portfolio_state
    for lot in portfolio_state(store, pool).lots.values():
        sign = 1 if lot["side"] == "yes" else -1
        out[lot["market"]] = out.get(lot["market"], Decimal(0)) + sign * lot["quantity"]
    return {k: v for k, v in out.items() if v}


def observations(store: Store, pool: str, kind: str) -> list[dict]:
    return [e["data"] for e in store.events(pool, kinds=("observation",)) if e["data"].get("kind") == kind]


# --------------------------------------------------------------------------- cases

@dataclass
class Case:
    name: str
    date: str
    story: str
    run: Callable[[Harness], None]


CASES: list[Case] = []


def incident(date: str, story: str) -> Callable[[Callable[[Harness], None]], Callable[[Harness], None]]:
    def register(fn: Callable[[Harness], None]) -> Callable[[Harness], None]:
        CASES.append(Case(fn.__name__, date, story, fn))
        return fn
    return register


@incident("2026-12-21", "A live pool crashed recording a basket the paper way; live legs go through Broker.submit.")
def live_basket_records_each_order(h: Harness) -> None:
    engine, fake, store = h.setup("live")
    out = engine.execute(basket(h, 10))
    assert [o["filled"] for o in out["outcomes"]] == ["10", "10"]
    intents = [e for e in store.events(h.pool, kinds=("order",)) if e["data"].get("status") == "intent"]
    assert len(intents) == 2 and len(fake.sent()) == 2


@incident("2026-12-21", "A leg priced 0.2 was refused for precision and the filled leg was stranded.")
def prices_have_two_to_four_decimals(h: Harness) -> None:
    engine, fake, store = h.setup("live", ask=0.2, bid=0.18)
    engine.execute(basket(h, 5))
    assert {o["price"] for o in fake.sent(reduce_only=False)} == {"0.20"}
    assert held(store, h.pool) == {t: Decimal(5) for t in h.tickers}


@incident("2026-12-21", "One leg was refused (4xx) after another filled; the trader crashed instead of selling back.")
def refused_leg_after_another_filled(h: Harness) -> None:
    engine, fake, store = h.setup("live", ask=0.45, bid=0.44)
    a, b = h.tickers
    fake.script[b] = [http_error(400)]
    out = engine.execute(basket(h, 10))
    assert [o["status"] for o in out["outcomes"]] == ["filled", "rejected"]
    assert [(o["ticker"], o["side"], o["count"]) for o in fake.sent(reduce_only=True)] == [(a, "ask", "10")]
    assert held(store, h.pool) == {}


@incident("2026-10-28", "Brewers-Rays: one leg missed, the other held 106 contracts unhedged. Uneven fills sell back to complete sets.")
def partial_and_uneven_fills(h: Harness) -> None:
    engine, fake, store = h.setup("live", legs=3, ask=0.30, bid=0.29)
    a, b, c = h.tickers
    fake.script.update({a: [10], b: [6], c: [8]})
    engine.execute(basket(h, 10))
    assert held(store, h.pool) == {a: Decimal(6), b: Decimal(6), c: Decimal(6)}
    assert observations(store, h.pool, "basket_unwind")[-1]["complete"] is True


@incident("2026-12-21", "One YES leg of a two-leg long basket filled alone (the live ledger shape); the sell-back order is the same as before.")
def lone_yes_leg_of_a_long_basket(h: Harness) -> None:
    engine, fake, _ = h.setup("live", ask=0.45, bid=0.44)
    a, b = h.tickers
    fake.script[b] = [0]
    engine.execute(basket(h, 10))
    # Entry 0.45 plus a $0.18 fee on 10 = 0.468; floor 0.10 below, on the cent grid.
    [o] = fake.sent(reduce_only=True)
    assert (o["ticker"], o["side"], o["count"], o["price"]) == (a, "ask", "10", "0.37")


@incident("2026-12-21", "Positions left one-sided across a restart were never sold; the reconcile loop does it, except --hold-trade.")
def restart_with_one_sided_positions(h: Harness) -> None:
    engine, fake, store = h.setup("live", ask=0.45, bid=0.44, unwind_attempts=0)
    a, b = h.tickers
    fake.script[b] = [4]
    tid = engine.execute(basket(h, 10))["trade_id"]
    assert held(store, h.pool) == {a: Decimal(10), b: Decimal(4)}
    assert h.restart(hold_trades=[tid]).reconcile() == []
    assert held(store, h.pool) == {a: Decimal(10), b: Decimal(4)}
    after = h.restart()
    assert [r["ticker"] for r in after.reconcile()] == [a]
    assert held(store, h.pool) == {a: Decimal(4), b: Decimal(4)}
    assert after.reconcile() == []  # nothing left: never sells more than the pool holds


@incident("2026-12-30", "15 worthless legs of KXBTCY-27JAN0100 were offered every minute: 15,897 orders, 7 filled.")
def leg_nobody_buys(h: Harness) -> None:
    engine, fake, store = h.setup("live", ask=0.45, bid=0.44, unwind_attempts=0)
    a, b = h.tickers
    fake.script[b] = [0]
    engine.execute(basket(h, 10))
    fake.set_book(a, ask=(0.45, 100))  # no bid at all: nothing is sent
    after = h.restart()
    sent = len(fake.orders)
    assert after.reconcile() == [] and len(fake.orders) == sent
    fake.set_book(a, bid=(0.44, 100), ask=(0.45, 100))
    fake.script[a] = [0]  # the bid is gone when the order arrives: one try, then a wait
    assert [(r["ticker"], r["sold"]) for r in after.reconcile()] == [(a, "0")]
    assert [after.reconcile() for _ in range(3)] == [[], [], []] and len(fake.orders) == sent + 1
    assert [(r["ticker"], r["sold"]) for r in h.restart().reconcile()] == [(a, "10")]
    assert held(store, h.pool) == {}


@incident("2026-12-27", "Seen in a replay: selling back a partial basket closed an older basket's lots; both looked one-sided and were sold off every minute.")
def partial_basket_beside_an_older_one(h: Harness) -> None:
    engine, fake, store = h.setup("live", ask=0.45, bid=0.44, depth=10_000)
    a, b = h.tickers
    engine.execute(basket(h, 10))
    fake.script[b] = [4]
    engine.execute(basket(h, 10))  # its own repair sells 6 of A, booked against the older basket
    whole = {a: Decimal(14), b: Decimal(14)}
    assert held(store, h.pool) == whole
    after = h.restart()
    assert [after.reconcile() for _ in range(3)] == [[], [], []]
    assert held(store, h.pool) == whole
    # A leg still one-sided beside them is sold, and only that leg.
    fake.script[b] = [0]
    h.restart(unwind_attempts=0).execute(basket(h, 5))
    after = h.restart()
    assert [(r["ticker"], r["sold"]) for r in after.reconcile()] == [(a, "5")]
    assert after.reconcile() == [] and held(store, h.pool) == whole


@incident("2026-12-27", "Found in review: legs of one event can settle weeks apart; a leg that has paid must not make the rest look one-sided.")
def leg_settles_before_the_others(h: Harness) -> None:
    engine, _, store = h.setup("paper", legs=3, ask=0.30, bid=0.29, unwind_attempts=0)
    a, b, c = h.tickers
    tid = engine.execute(basket(h, 10))["trade_id"]
    [lot] = [i for i, lot in engine.broker.state().lots.items() if lot["market"] == c]
    engine.broker.settle(lot, "0", {"fake": True})
    assert h.restart().reconcile() == []
    assert held(store, h.pool) == {a: Decimal(10), b: Decimal(10)}
    # The open legs are still compared with each other.
    engine.broker.submit({"client_order_id": "by-hand", "ticker": b, "side": "ask", "count": "3", "price": "0.29",
                          "time_in_force": "immediate_or_cancel", "reduce_only": True}, {"trade_id": tid})
    assert [(r["ticker"], r["sold"]) for r in h.restart().reconcile()] == [(a, "3")]


@incident("2026-12-21", "An unclear send error (timeout, 5xx, 429) may have filled: stop the trader, never unwind on a guess.")
def unclear_send_error_stops_without_unwinding(h: Harness) -> None:
    for error in (httpx.ReadTimeout("timed out"), http_error(503), http_error(429)):
        engine, fake, store = h.setup("live", ask=0.45, bid=0.44)
        a, b = h.tickers
        before = held(store, h.pool).get(a, Decimal(0))
        fake.script[b] = [error]
        try:
            engine.execute(basket(h, 10))
        except AssertionError:
            raise
        except Exception:
            log.info("stopped, as it must", exc_info=True)
        else:
            raise AssertionError(f"{error!r} did not stop the trader")
        assert fake.sent(reduce_only=True) == []
        assert held(store, h.pool).get(a, Decimal(0)) == before + 10


@incident("2026-12-16", "Frozen books counted as current after a lost subscription; stale or silent feeds must block entries.")
def stale_or_silent_feed_blocks_entries(h: Harness) -> None:
    engine, _, store = h.setup("paper", ask=0.40, bid=0.38, max_feed_lag=0.5, max_book_age=60.0)
    h.books.feed_lag = 5.5  # stream silent
    engine.scan()
    h.books.feed_lag, h.books.age = None, 120.0  # books too old
    engine.scan()
    assert engine.broker.orders() == []
    seen = {d.get("reason") or d.get("ended_by") for d in observations(store, h.pool, "reject")
            + observations(store, h.pool, "opportunity_closed")}
    assert "stale_prices" in seen and "stale_book" in seen
    h.books.age = 0.0
    engine.scan()  # fresh again: it trades
    assert engine.broker.orders()


@incident("2026-12-21", "A manual sale booked to the pool carried only the trade ID and was read as the basket.")
def manual_trade_booked_to_pool(h: Harness) -> None:
    engine, fake, store = h.setup("paper", ask=0.45, bid=0.44)
    a, b = h.tickers
    tid = engine.execute(basket(h, 10))["trade_id"]
    # Operator sells 2 of each leg by hand (context: trade ID only), and buys an unrelated lot.
    fake.set_book("KXFAKE-X", bid=(0.50, 100), ask=(0.52, 100))
    for t in (a, b):
        engine.broker.submit({"ticker": t, "side": "ask", "count": "2", "price": "0.01",
                              "time_in_force": "immediate_or_cancel", "reduce_only": True}, {"trade_id": tid})
    engine.broker.submit({"ticker": "KXFAKE-X", "side": "bid", "count": "3", "price": "0.52",
                          "time_in_force": "immediate_or_cancel"}, {"note": "manual"})
    for t, value in ((a, "1"), (b, "0")):
        for lot_id, lot in engine.broker.state().lots.items():
            if lot["market"] == t:
                engine.broker.settle(lot_id, value, {"fake": True})
    fresh = h.restart()
    assert fresh.halted is None
    settled = [d for d in observations(store, h.pool, "basket_settled") if d["trade_id"] == tid]
    assert len(settled) == 1 and settled[0]["fill_status"] == "complete" and "intended_legs" in settled[0]["context"]
    assert fresh.reconcile() == [] and held(store, h.pool) == {"KXFAKE-X": Decimal(3)}


@incident("2026-12-21", "A halt that had been reviewed and cleared came back on every restart.")
def cleared_halt_does_not_return(h: Harness) -> None:
    engine, _, store = h.setup("paper", ask=0.45, bid=0.44)
    engine.execute(basket(h, 10))
    for lot_id in list(engine.broker.state().lots):  # neither leg wins: the full basket loses
        engine.broker.settle(lot_id, "0", {"fake": True})
    engine.resume()
    assert engine.halted and engine.halted.startswith("settled trade")
    halt_id = [e["record_id"] for e in store.events(h.pool, kinds=("observation",)) if e["data"].get("kind") == "halt"][-1]
    engine.broker.observe("halt_cleared", {"halt_id": halt_id})
    for _ in range(2):
        assert h.restart().halted is None
    assert len(observations(store, h.pool, "halt")) == 1


@incident("2026-12-21", "A losing trade with no recorded basket legs (a manual trade) halts once; cleared, it stays cleared.")
def unknown_trade_loss_halts_once(h: Harness) -> None:
    engine, _, store = h.setup("paper", ask=0.45, bid=0.44)
    a = h.tickers[0]
    engine.broker.submit({"ticker": a, "side": "bid", "count": "5", "price": "0.45",
                          "time_in_force": "immediate_or_cancel"}, {"trade_id": "manual-1"})
    for lot_id in list(engine.broker.state().lots):
        engine.broker.settle(lot_id, "0", {"fake": True})
    first = h.restart()
    assert first.halted and "manual-1" in first.halted
    [settled] = [d for d in observations(store, h.pool, "basket_settled") if d["trade_id"] == "manual-1"]
    assert settled["fill_status"] == "unknown"
    halt_id = [e["record_id"] for e in store.events(h.pool, kinds=("observation",)) if e["data"].get("kind") == "halt"][-1]
    first.broker.observe("halt_cleared", {"halt_id": halt_id})
    assert h.restart().halted is None and len(observations(store, h.pool, "halt")) == 1


@incident("2026-12-21", "Money rules: never over the pool, the per-event cap or the order cap; sell-backs never exceed holdings.")
def money_rules(h: Harness) -> None:
    engine, fake, store = h.setup("live", cash="100", legs=2, ask=0.45, bid=0.44, depth=10_000,
                                  max_event_frac=0.20, max_total_frac=1.0, max_sets=50)
    engine.scan()
    orders = fake.sent(reduce_only=False)
    assert orders, "the strategy refused a basket well inside every limit"
    assert all(Decimal(o["count"]) <= 50 for o in orders)
    assert engine.exposure(EVENT) <= 0.20 * 100 + 1e-6
    assert engine.broker.state().cash >= 0
    _, b = h.tickers
    fake.script[b] = [0]
    before = held(store, h.pool)
    engine.execute(basket(h, 5))
    for o in fake.sent(reduce_only=True):  # a sell-back never asks for more than is held
        assert Decimal(o["count"]) <= before.get(o["ticker"], Decimal(0)) + 5
    assert held(store, h.pool) == before


@incident("2026-12-21", "Ledger cash and positions must match the venue's account after a run with fills, misses and sell-backs.")
def ledger_matches_venue(h: Harness) -> None:
    engine, fake, store = h.setup("live", cash="500", legs=3, ask=0.30, bid=0.28, unwind_attempts=1)
    a, b, c = h.tickers
    engine.execute(basket(h, 10))
    fake.script.update({b: [3], c: [http_error(400)]})
    engine.execute(basket(h, 8))
    fake.script[a] = [2]
    engine.execute(basket(h, 4))
    engine.reconcile()
    state = engine.broker.state()
    assert state.cash == fake.cash, (state.cash, fake.cash)
    assert held(store, h.pool) == {k: v for k, v in fake.position.items() if v}
