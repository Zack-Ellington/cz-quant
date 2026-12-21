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

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from .basket import BasketEngine, Book, Leg, Opportunity, UnclearSend, quote
from .paper import Paper
from .store import Store, decimal


# --------------------------------------------------------------------------- fakes

def http_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://kalshi.test/portfolio/orders")
    return httpx.HTTPStatusError(f"{code}", request=request, response=httpx.Response(code, request=request))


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

EngineFactory = Callable[..., BasketEngine]


@dataclass
class Harness:
    """What a case needs from the strategy under test.

    `make_engine(store, pool, adapter, books, universe, **config)` returns the strategy's
    engine with the config overrides applied (each case passes only what it relies on).
    """
    root: Path
    make_engine: EngineFactory
    now: list = field(default_factory=lambda: [1_000_000.0])

    def clock(self) -> float:
        return self.now[0]

    def setup(self, mode: str = "live", cash: str = "1000", legs: int = 2, ask: float = 0.45, depth: float = 100,
              bid: float | None = None, **config: Any) -> tuple[BasketEngine, FakeKalshi, Store]:
        """One event E with `legs` legs, each YES ask `ask` x `depth` and YES bid `bid` x `depth`."""
        store = Store(self.root)
        fake = FakeKalshi(cash)
        tickers = [f"KXFAKE-E-{chr(65 + i)}" for i in range(legs)]
        for t in tickers:
            fake.set_book(t, bid=(bid if bid is not None else round(ask - 0.02, 4), depth), ask=(ask, depth))
        pool = f"replay-{mode}"
        if not any(p["id"] == pool for p in store.pools()):
            if mode == "live":
                store.create_pool(pool, "kalshi", cash, "live", subaccount=1)
                store.append("transaction", {"reason": "funding", "cash_delta": cash, "external_delta": cash,
                                             "fee": "0", "legs": []}, pool)
            else:
                store.create_pool(pool, "kalshi", cash)
        adapter = fake if mode == "live" else PaperFake(fake)
        books = FakeBooks(fake, self.clock)
        universe = {"KXFAKE-E": {"tickers": tickers, "days": 2.0, "fee_mult": 1.0}}
        defaults = {"live": mode == "live", "min_gap_age": 0.0, "unwind_delay": 0.0, "reconcile_after": 0.0,
                    "cooldown": 0.0, "miss_cooldown": 0.0, "max_apr": None, "min_net": 0.0, "risk_free": 0.0}
        engine = self.make_engine(store, pool, adapter, books, universe, **{**defaults, **config})
        engine.clock = self.clock
        return engine, fake, store

    def restart(self, engine: BasketEngine, **config: Any) -> BasketEngine:
        """A new engine on the same pool, venue and books: what a process restart sees."""
        defaults = {"live": engine.cfg.live, "min_gap_age": 0.0, "unwind_delay": 0.0, "reconcile_after": 0.0,
                    "cooldown": 0.0, "miss_cooldown": 0.0, "max_apr": None, "min_net": 0.0, "risk_free": 0.0}
        new = self.make_engine(Store(self.root), engine.broker.pool_id, engine.broker.adapter, engine.books,
                               engine.universe, **{**defaults, **config})
        new.clock = self.clock
        return new


def basket(engine: BasketEngine, sets: int, side: str = "bid"):
    """A priced basket on every leg of the harness event, at the current asks (or bids)."""
    info = engine.universe["KXFAKE-E"]
    books = engine.books.snapshot(info["tickers"])
    legs = [Leg(t, side, list(books[t].yes_asks if side == "bid" else books[t].yes_bids)) for t in info["tickers"]]
    payout = 1.0 if side == "bid" else float(len(legs) - 1)
    q = quote(Opportunity("KXFAKE-E", legs, payout, 2.0), sets, 0.0)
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
    out = engine.execute(basket(engine, 10))
    assert [o["filled"] for o in out["outcomes"]] == ["10", "10"]
    intents = [e for e in store.events(engine.broker.pool_id, kinds=("order",)) if e["data"].get("status") == "intent"]
    assert len(intents) == 2 and len(fake.sent()) == 2


@incident("2026-12-21", "A leg priced 0.2 was refused for precision and the filled leg was stranded.")
def prices_have_two_to_four_decimals(h: Harness) -> None:
    engine, fake, store = h.setup("live", ask=0.2, bid=0.18)
    engine.execute(basket(engine, 5))
    assert {o["price"] for o in fake.sent(reduce_only=False)} == {"0.20"}
    assert held(store, engine.broker.pool_id) == {t: Decimal(5) for t in engine.universe["KXFAKE-E"]["tickers"]}


@incident("2026-12-21", "One leg was refused (4xx) after another filled; the trader crashed instead of selling back.")
def refused_leg_after_another_filled(h: Harness) -> None:
    engine, fake, store = h.setup("live", ask=0.45, bid=0.44)
    a, b = engine.universe["KXFAKE-E"]["tickers"]
    fake.script[b] = [http_error(400)]
    out = engine.execute(basket(engine, 10))
    assert [o["status"] for o in out["outcomes"]] == ["filled", "rejected"]
    assert [(o["ticker"], o["side"], o["count"]) for o in fake.sent(reduce_only=True)] == [(a, "ask", "10")]
    assert held(store, engine.broker.pool_id) == {}


@incident("2026-10-28", "Brewers-Rays: one leg missed, the other held 106 contracts unhedged. Uneven fills sell back to complete sets.")
def partial_and_uneven_fills(h: Harness) -> None:
    engine, fake, store = h.setup("live", legs=3, ask=0.30, bid=0.29)
    a, b, c = engine.universe["KXFAKE-E"]["tickers"]
    fake.script.update({a: [10], b: [6], c: [8]})
    engine.execute(basket(engine, 10))
    assert held(store, engine.broker.pool_id) == {a: Decimal(6), b: Decimal(6), c: Decimal(6)}
    record = [e["data"] for e in store.events(engine.broker.pool_id, kinds=("observation",))
              if e["data"].get("kind") == "basket_unwind"][-1]
    assert record["complete"] is True


@incident("2026-12-21", "Positions left one-sided across a restart were never sold; the reconcile loop does it, except --hold-trade.")
def restart_with_one_sided_positions(h: Harness) -> None:
    engine, fake, store = h.setup("live", ask=0.45, bid=0.44, unwind_attempts=0)
    a, b = engine.universe["KXFAKE-E"]["tickers"]
    fake.script[b] = [4]
    tid = engine.execute(basket(engine, 10))["trade_id"]
    assert held(store, engine.broker.pool_id) == {a: Decimal(10), b: Decimal(4)}
    kept = h.restart(engine, hold_trades=[tid])
    assert kept.reconcile() == [] and held(store, engine.broker.pool_id) == {a: Decimal(10), b: Decimal(4)}
    after = h.restart(engine)
    assert [r["ticker"] for r in after.reconcile()] == [a]
    assert held(store, engine.broker.pool_id) == {a: Decimal(4), b: Decimal(4)}
    assert after.reconcile() == []  # nothing left to do: never sells more than the pool holds


@incident("2026-12-21", "An unclear send error (timeout, 5xx, 429) may have filled: stop the trader, never unwind on a guess.")
def unclear_send_error_stops_without_unwinding(h: Harness) -> None:
    for error in (httpx.ReadTimeout("timed out"), http_error(503), http_error(429)):
        engine, fake, store = h.setup("live", ask=0.45, bid=0.44)
        a, b = engine.universe["KXFAKE-E"]["tickers"]
        before = held(store, engine.broker.pool_id).get(a, Decimal(0))
        fake.script[b] = [error]
        try:
            engine.execute(basket(engine, 10))
            raise AssertionError(f"{error!r} did not stop the trader")
        except UnclearSend:
            pass
        assert fake.sent(reduce_only=True) == []
        assert held(store, engine.broker.pool_id).get(a, Decimal(0)) == before + 10


@incident("2026-12-16", "Frozen books counted as current after a lost subscription; stale or silent feeds must block entries.")
def stale_or_silent_feed_blocks_entries(h: Harness) -> None:
    engine, fake, store = h.setup("paper", ask=0.40)
    engine.detector = always_detector
    books = engine.books
    assert isinstance(books, FakeBooks)
    books.feed_lag = engine.cfg.max_feed_lag + 5  # stream silent
    engine.scan()
    books.feed_lag, books.age = None, engine.cfg.max_book_age + 60  # polled books too old
    engine.scan()
    assert engine.broker.orders() == []
    reasons = [e["data"]["reason"] for e in store.events(engine.broker.pool_id, kinds=("observation",))
               if e["data"].get("kind") == "reject"]
    assert "stale_prices" in reasons and "stale_book" in reasons
    books.age = 0.0
    engine.scan()  # fresh again: it trades
    assert engine.broker.orders()


@incident("2026-12-21", "A manual sale booked to the pool carried only the trade ID and was read as the basket.")
def manual_trade_booked_to_pool(h: Harness) -> None:
    engine, fake, store = h.setup("paper", ask=0.45, bid=0.44)
    a, b = engine.universe["KXFAKE-E"]["tickers"]
    tid = engine.execute(basket(engine, 10))["trade_id"]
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
    fresh = h.restart(engine)
    assert fresh.halted is None
    settled = [e["data"] for e in store.events(engine.broker.pool_id, kinds=("observation",))
               if e["data"].get("kind") == "basket_settled" and e["data"]["trade_id"] == tid]
    assert len(settled) == 1 and settled[0]["fill_status"] == "complete" and "intended_legs" in settled[0]["context"]
    assert fresh.reconcile() == [] and held(store, engine.broker.pool_id) == {"KXFAKE-X": Decimal(3)}


@incident("2026-12-21", "A halt that had been reviewed and cleared came back on every restart.")
def cleared_halt_does_not_return(h: Harness) -> None:
    engine, fake, store = h.setup("paper", ask=0.45, bid=0.44)
    engine.execute(basket(engine, 10))
    for lot_id in list(engine.broker.state().lots):  # neither leg wins: the full basket loses
        engine.broker.settle(lot_id, "0", {"fake": True})
    engine.resume()
    assert engine.halted and engine.halted.startswith("settled trade")
    halt_id = [e["record_id"] for e in store.events(engine.broker.pool_id, kinds=("observation",))
               if e["data"].get("kind") == "halt"][-1]
    engine.broker.observe("halt_cleared", {"halt_id": halt_id})
    for _ in range(2):
        assert h.restart(engine).halted is None
    halts = [e for e in store.events(engine.broker.pool_id, kinds=("observation",)) if e["data"].get("kind") == "halt"]
    assert len(halts) == 1


@incident("2026-12-21", "Money rules: never over the pool, the per-event cap or the order cap; sell-backs never exceed holdings.")
def money_rules(h: Harness) -> None:
    engine, fake, store = h.setup("live", cash="100", legs=2, ask=0.45, bid=0.44, depth=10_000,
                                  max_event_frac=0.20, max_total_frac=1.0, max_sets=50)
    engine.detector = always_detector
    engine.scan()
    orders = fake.sent(reduce_only=False)
    assert orders, "the sizer refused a basket well inside every limit"
    assert all(Decimal(o["count"]) <= 50 for o in orders)
    assert engine.exposure("KXFAKE-E") <= 0.20 * 100 + 1e-6
    assert float(engine.broker.state().cash) >= 0
    # Sell-backs: a repair asked to sell more than is held sells only what is held.
    a, b = engine.universe["KXFAKE-E"]["tickers"]
    fake.script[b] = [0]
    engine.cooldown_until.clear()
    pos = held(store, engine.broker.pool_id)
    engine.execute(basket(engine, 5))
    for o in fake.sent(reduce_only=True):
        assert Decimal(o["count"]) <= pos.get(o["ticker"], Decimal(0)) + 5
    assert all(v >= 0 for v in held(store, engine.broker.pool_id).values())


@incident("2026-12-21", "Ledger cash and positions must match the venue's account after a run with fills, misses and sell-backs.")
def ledger_matches_venue(h: Harness) -> None:
    engine, fake, store = h.setup("live", cash="500", legs=3, ask=0.30, bid=0.28, unwind_attempts=1)
    a, b, c = engine.universe["KXFAKE-E"]["tickers"]
    engine.execute(basket(engine, 10))
    fake.script.update({b: [3], c: [http_error(400)]})
    engine.execute(basket(engine, 8))
    fake.script[a] = [2]
    engine.execute(basket(engine, 4))
    engine.reconcile()
    state = engine.broker.state()
    assert state.cash == fake.cash, (state.cash, fake.cash)
    assert held(store, engine.broker.pool_id) == {k: v for k, v in fake.position.items() if v}
