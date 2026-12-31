"""Basket execution for Kalshi strategies built from `strategies/_template`.

A basket is a set of IOC legs sent together (an exhaustive event's YES legs, a hedge pair,
...). What a strategy decides is in its hooks: a detector (books to an opportunity), a
sizer (an opportunity and the pool's limits to a priced basket) and a repair policy (what
to do when the legs fill unequal amounts). Everything learned from live runs stays here,
the same for every strategy:

  * live pools record each order as it is submitted (`Broker.submit`); only paper pools
    record a basket in one write (`Broker.record_basket`). 2026-12-21: recording a live
    basket the paper way crashed the pool.
  * prices go out in Kalshi's format, two to four decimals (`price_str`). 2026-12-21: "0.2"
    was refused, stranding the leg that had filled.
  * a definite 4xx refusal on a leg counts as zero filled, so the filled legs are sold back.
    An unclear send error (timeout, 5xx, 408/409/429) stops the trader without unwinding:
    the leg may have filled, and only the account monitor can say.
  * one-sided legs held across a restart are sold back by `reconcile`, unless the trade is
    named in `hold_trades`. A basket is judged by its own fills (`own_lots`), over the legs
    that have not settled: the pool closes its oldest lots first, whichever basket they are.
  * entries pass `gapgate` (gap age, feed lag, survival) and a per-book freshness check.
  * halts come from the ledger; a cleared halt stays cleared after a restart, and a settled
    loss is judged once per trade using the basket's own context, never a manual sale's.

`czquant.replay` holds the incidents behind these rules as tests every strategy runs.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol

import httpx

from . import gapgate
from .accounting import active_events
from .broker import Broker
from .store import Store

log = logging.getLogger("czquant.basket")

CENT = 0.01
SUB_CENT = 0.001  # Kalshi's tick in the tails: many basket legs trade below a cent
APR_CAP = 1e6  # keeps the ledger valid JSON for very short holds
MIN_DAYS = 1 / 24
TAKER_COEF = 0.07


# --------------------------------------------------------------------------- order fields

def price_str(price: float | Decimal | str) -> str:
    """Kalshi dollar price: at least two decimals ("0.2" is refused as precision -1), at most four."""
    text = f"{round(float(price), 4):.4f}".rstrip("0")
    return text + "0" * max(0, 2 - len(text.split(".")[1]))


def count_str(quantity: Decimal | float | int | str) -> str:
    """A contract count without exponent or trailing zeros; fills can be fractions."""
    return format(Decimal(str(quantity)).normalize(), "f")


def sell_floor(price: float) -> float:
    """A sell floor on the venue's grid: whole cents, or the smallest tick below one cent."""
    return round(price, 2) if price >= CENT else SUB_CENT


def definitely_rejected(error: object) -> bool:
    """The venue refused the order outright: a 4xx other than 408/409/429. Nothing filled."""
    if not isinstance(error, httpx.HTTPStatusError):
        return False
    code = error.response.status_code
    return 400 <= code < 500 and code not in (408, 409, 429)


def taker_fee(fee_base: float, multiplier: float = 1.0) -> float:
    """Kalshi's taker fee on sum(q * p * (1 - p)), rounded up to the cent."""
    return math.ceil(round(TAKER_COEF * multiplier * fee_base * 100, 6)) / 100


def leg_cost(order: dict, result: dict) -> tuple[float, float]:
    """(contracts filled, dollars paid including fee) for one submitted leg.

    A bid buys YES at the YES price; an ask buys NO, which costs 1 - the YES price.
    """
    live = result.get("execution")  # live adapter: exact notional and fee for the filled quantity
    if live:
        qty, yes = float(live["quantity"]), float(live["yes_notional"])
        return qty, (yes if order["side"] == "bid" else qty - yes) + float(live["fee"])
    levels = (result.get("evidence") or {}).get("levels") or []
    paid = sum(float(q) * (float(p) if order["side"] == "bid" else 1 - float(p)) for p, q in levels)
    return float(result.get("filled") or 0), paid + float(result.get("fee") or 0)


# --------------------------------------------------------------------------- books and opportunities

@dataclass
class Book:
    """Both sides from the YES contract's point of view, best first, with when it was read."""
    yes_bids: list[tuple[float, float]]
    yes_asks: list[tuple[float, float]]
    received: float = 0.0

    @classmethod
    def from_kalshi(cls, raw: dict, received: float | None = None) -> Book:
        """Kalshi publishes bids only: a NO bid at p is a YES ask at 1 - p."""
        from .book import levels
        lv = levels(raw)
        return cls([(float(p), float(q)) for p, q in lv["yes"]],
                   sorted((round(1 - float(p), 6), float(q)) for p, q in lv["no"]),
                   time.time() if received is None else received)


class BookSource(Protocol):
    def snapshot(self, tickers: list[str]) -> dict[str, Book]: ...
    def lag(self) -> float | None:
        """Seconds since the newest message of a stream, or None for polled books."""
        ...


@dataclass
class Leg:
    ticker: str
    side: str  # "bid" buys YES, "ask" buys NO (sells YES), on the YES book
    levels: list[tuple[float, float]]  # YES prices and depth this leg can take, best first

    @property
    def contract(self) -> str:
        return "YES" if self.side == "bid" else "NO"


@dataclass
class Opportunity:
    """What a detector found: legs, what one complete set pays, and when it pays."""
    event: str
    legs: list[Leg]
    payout_per_set: float
    days: float
    fee_mult: float = 1.0
    note: dict = field(default_factory=dict)  # strategy detail recorded in the trade's context


@dataclass
class Quote:
    """An opportunity priced at a size: what the sizer returns and the engine sends."""
    opp: Opportunity
    sets: int
    cost: float
    fees: float
    capital: float
    payout: float
    net: float
    apr: float
    hurdle: float
    excess: float
    legs: list[dict]  # intended legs, as recorded in the context

    @property
    def event(self) -> str:
        return self.opp.event


def fill_levels(levels: list[tuple[float, float]], qty: float) -> list[tuple[float, float]] | None:
    out, left = [], qty
    for price, avail in levels:
        if left <= 1e-9:
            break
        take = min(avail, left)
        out.append((price, take))
        left -= take
    return out if left <= 1e-9 else None


def depth_sets(opp: Opportunity) -> int:
    return math.floor(min(sum(q for _, q in leg.levels) for leg in opp.legs) + 1e-9)


def _annual_return(net: float, capital: float, days: float) -> float:
    roi = net / capital if capital > 0 else -1
    try:
        return min(math.expm1(math.log1p(roi) * 365 / days), APR_CAP) if roi > -1 else -1.0
    except OverflowError:
        return APR_CAP


def quote(opp: Opportunity, sets: int, risk_free: float) -> Quote | None:
    """Price `sets` complete sets through the books, with Kalshi taker fees per leg."""
    if sets < 1:
        return None
    legs, cost, fees = [], 0.0, 0.0
    for leg in opp.legs:
        fills = fill_levels(leg.levels, sets)
        if fills is None:
            return None
        fee = taker_fee(sum(q * p * (1 - p) for p, q in fills), opp.fee_mult)
        yes = sum(p * q for p, q in fills)
        paid = yes if leg.side == "bid" else sets - yes
        legs.append({"ticker": leg.ticker, "side": leg.side, "contract": leg.contract, "qty": sets,
                     "vwap": round(paid / sets, 6), "fee": fee, "levels": [[p, q] for p, q in fills]})
        cost += paid
        fees += fee
    days = max(opp.days, MIN_DAYS)
    payout = opp.payout_per_set * sets
    capital = round(cost + fees, 6)
    net = round(payout - capital, 6)
    hurdle = (1 + risk_free) ** (days / 365) - 1
    return Quote(opp, sets, round(cost, 6), round(fees, 2), capital, payout, net,
                 _annual_return(net, capital, days), hurdle, round(net - capital * hurdle, 6), legs)


def _leg_totals(leg: Leg, multiplier: float) -> Iterator[tuple[float, float]]:
    """Yield cumulative cost and rounded fee at each whole contract in book order."""
    depth = notional = fee_base = 0.0
    sets = 1
    for price, quantity in leg.levels:
        while sets <= depth + quantity + 1e-9:
            take = min(sets - depth, quantity)
            yes = notional + take * price
            fee = taker_fee(fee_base + take * price * (1 - price), multiplier)
            yield (yes if leg.side == "bid" else sets - yes), fee
            sets += 1
        depth += quantity
        notional += quantity * price
        fee_base += quantity * price * (1 - price)


def best_quote(opp: Opportunity, *, max_sets: int, max_capital: float, min_net: float,
               risk_free: float, min_apr: float | None, max_apr: float | None) -> tuple[Quote | None, str]:
    """Maximize excess over the holding-period hurdle among feasible whole sets, preferring smaller ties."""
    days = max(opp.days, MIN_DAYS)
    hurdle = (1 + risk_free) ** (days / 365) - 1
    totals = [_leg_totals(leg, opp.fee_mult) for leg in opp.legs]
    best_size, best_excess, why = 0, 0.0, "no_edge"
    for size, legs in enumerate(zip(*totals, strict=False), 1):
        if size > max_sets:
            break
        cost = fees = 0.0
        for paid, fee in legs:
            cost += paid
            fees += fee
        capital = round(cost + fees, 6)
        if capital > max_capital:
            if size == 1:
                why = "capital_limit"
            break
        payout = opp.payout_per_set * size
        net = round(payout - capital, 6)
        if net < min_net:
            if payout > cost:
                why = "below_min_net"
            continue
        excess = round(net - capital * hurdle, 6)
        if excess <= best_excess:
            why = "below_risk_free"
            continue
        apr = _annual_return(net, capital, days)
        if min_apr is not None and apr < min_apr:
            why = "below_min_apr"
            continue
        if max_apr is not None and apr > max_apr:
            why = "above_max_apr"
            continue
        best_size, best_excess = size, excess
    if not best_size:
        return None, why
    return quote(opp, best_size, risk_free), "ok"


# --------------------------------------------------------------------------- repair helpers

def unwind_orders(orders: list, results: list, slippage: float) -> list[dict]:
    """Reduce-only IOC orders that leave every leg at the smallest fill.

    A YES leg sells no lower than its break-even (entry plus fee) minus `slippage`; a NO
    leg buys YES back no higher than its break-even YES price plus `slippage`.
    """
    filled = [(Decimal(str(result.get("filled") or 0)), leg_cost(order, result)[1])
              for order, result in zip(orders, results, strict=True)]
    keep = min(qty for qty, _ in filled)
    out = []
    for order, (qty, paid) in zip(orders, filled, strict=True):
        excess = qty - keep
        if excess <= 0:
            continue
        entry = paid / float(qty)
        floor = sell_floor(entry - slippage)
        side, limit = ("ask", floor) if order["side"] == "bid" else ("bid", 1 - floor)
        out.append({"ticker": order["ticker"], "side": side, "count": count_str(excess),
                    "price": price_str(limit), "time_in_force": "immediate_or_cancel",
                    "self_trade_prevention_type": "taker_at_cross", "reduce_only": True})
    return out


def own_lots(events: list) -> tuple[dict[str, dict], set[str]]:
    """The pool's open lots with every sale taken from its own trade first, and the settled markets.

    The pool's accounting closes lots first in, first out, so selling back a partial basket
    takes the lots of an older basket on the same event, and by the pool's lots both look
    one-sided. Here a sale takes its own trade's lots, then the oldest of the others. Only
    the split between trades differs: each market's total is the pool's.
    """
    lots: dict[str, dict] = {}
    settled: set[str] = set()
    for event in events:
        d = event["data"]
        if event["type"] != "transaction":
            continue
        context = d.get("context") or {}
        for leg in d.get("legs") or []:
            market, side, change = leg["market"], leg["side"], Decimal(leg["quantity_delta"])
            if d["reason"] == "settlement":
                settled.add(market)
            if change > 0:
                cost = Decimal(d.get("external_delta", "0")) - Decimal(d["cash_delta"]) - Decimal(d.get("prepaid_delta", "0"))
                lots[event["record_id"]] = {"market": market, "side": side, "quantity": change, "cost": cost,
                                            "context": context}
                continue
            tid, left = context.get("trade_id"), -change
            mine = [(i, lot) for i, lot in lots.items() if lot["market"] == market and lot["side"] == side]
            for i, lot in sorted(mine, key=lambda x: tid is None or x[1]["context"].get("trade_id") != tid):
                take = min(left, lot["quantity"])
                lot["cost"] -= lot["cost"] * take / lot["quantity"]
                lot["quantity"] -= take
                left -= take
                if not lot["quantity"]:
                    del lots[i]
                if not left:
                    break
    return lots, settled


def stranded(lots: dict, hold=(), settled=()) -> list[dict]:
    """Legs held beyond complete sets, per trade, from lots split by `own_lots`.

    Lots carry their basket's context (trade_id, intended_legs). A basket holds as many
    complete sets as its least-filled leg; anything above that on a leg is one-sided.
    A leg whose market is in `settled` has paid and is no longer missing: legs of one event
    can settle weeks apart, and the others still make complete sets.
    Lots without intended legs (manual trades) and repair lots are not baskets.
    """
    trades: dict = {}
    for lot in lots.values():
        c = lot.get("context") or {}
        if not c.get("trade_id") or not c.get("intended_legs") or c.get("repair"):
            continue
        t = trades.setdefault(c["trade_id"], {"context": c, "legs": {}})
        contract = {leg["ticker"]: _contract(leg, c) for leg in c["intended_legs"]}.get(lot["market"])
        if lot["side"] != contract:
            continue
        q, cost = t["legs"].get(lot["market"], (Decimal(0), Decimal(0)))
        t["legs"][lot["market"]] = (q + Decimal(str(lot["quantity"])), cost + Decimal(str(lot["cost"])))
    out = []
    for trade_id, t in trades.items():
        if trade_id in hold:
            continue
        c = t["context"]
        legs = [leg for leg in c["intended_legs"] if leg["ticker"] not in settled]
        if not legs:
            continue
        sets = min(t["legs"].get(leg["ticker"], (Decimal(0), 0))[0] for leg in legs)
        for leg in legs:
            q, cost = t["legs"].get(leg["ticker"], (Decimal(0), Decimal(0)))
            if q > sets:
                out.append({"trade_id": trade_id, "event": c.get("event"), "ticker": leg["ticker"],
                            "side": _contract(leg, c), "excess": q - sets, "entry": float(cost / q)})
    return out


def one_sided(broker: Broker, hold=()) -> list[dict]:
    """The pool's one-sided legs (`stranded`), each basket judged by its own fills.

    Called every minute, so the pool's transactions are read only when its lots, already in
    memory, look uneven for some trade. Even lots mean the baskets together are complete sets."""
    if not stranded(broker.state().lots):
        return []
    lots, settled = own_lots(active_events(broker.store.events(broker.pool_id, kinds=("transaction", "correction"))))
    return stranded(lots, hold, settled)


def _contract(leg: dict, context: dict) -> str:
    if leg.get("contract"):
        return leg["contract"].lower()
    return "yes" if context.get("side") == "long" else "no"


def stranded_orders(items: list, slippage: float) -> list[dict]:
    """Reduce-only IOC sell-backs for stranded legs, no worse than entry minus slippage."""
    out = []
    for it in items:
        limit = sell_floor(it["entry"] - slippage)
        side, price = ("ask", limit) if it["side"] == "yes" else ("bid", 1 - limit)
        out.append({"ticker": it["ticker"], "side": side, "count": count_str(it["excess"]),
                    "price": price_str(price), "time_in_force": "immediate_or_cancel",
                    "self_trade_prevention_type": "taker_at_cross", "reduce_only": True})
    return out


# --------------------------------------------------------------------------- ledger readers

def trade_pnls(events: list) -> dict[str, Decimal]:
    """Final P&L per trade from its own fills; trades still waiting on a market are left out.

    Lots close first-in first-out across the pool, so one basket's sell-back can close
    another's lot (2026-12-17: a +$0.34 basket read as -$3.66). The pool total is right.
    """
    cash: dict[str, Decimal] = {}
    net: dict[str, dict[str, Decimal]] = {}
    value: dict[str, Decimal] = {}
    for event in events:
        d = event["data"]
        if event["type"] != "transaction":
            continue
        tid = d.get("context", {}).get("trade_id")
        for leg in d.get("legs", []):
            sign = 1 if leg["side"] == "yes" else -1
            price, delta = Decimal(leg["price"]), Decimal(leg["quantity_delta"])
            if d["reason"] == "settlement":
                value[leg["market"]] = price if sign == 1 else 1 - price
            elif d["reason"] == "fill" and tid:
                held = net.setdefault(tid, {})
                held[leg["market"]] = held.get(leg["market"], Decimal(0)) + sign * delta
                if sign == -1:
                    cash[tid] = cash.get(tid, Decimal(0)) + delta
        if d["reason"] == "fill" and tid:
            cash[tid] = cash.get(tid, Decimal(0)) + Decimal(d["cash_delta"])
    return {tid: total + sum((q * value[m] for m, q in net.get(tid, {}).items() if q), Decimal(0))
            for tid, total in cash.items()
            if all(m in value for m, q in net.get(tid, {}).items() if q)}


# --------------------------------------------------------------------------- shared execution steps
# Used by BasketEngine and by strategies with their own loop (the sum check's async engine).
# Log lines and record shapes are the ones the hourly check and reports read: keep them.

def classify(orders: list, results: list) -> tuple[list, list, BaseException | None]:
    """Each leg's outcome. A definite 4xx counts as zero filled (rejected); any other error
    is the basket's failure (it may have filled); None means the leg was never sent.
    Returns (results with refusals normalized, outcomes, first failure)."""
    results = list(results)
    outcomes, failure = [], None
    for i, (order, result) in enumerate(zip(orders, results, strict=True)):
        if definitely_rejected(result):
            results[i] = result = {  # noqa: PLW2901 -- the refused leg becomes a zero fill
                "client_order_id": order["client_order_id"], "status": "rejected", "filled": "0",
                "error": f"{type(result).__name__}: {result}"[:200]}
        if isinstance(result, BaseException):
            failure = failure or result
            outcomes.append({"ticker": order["ticker"], "filled": "0", "status": "error",
                             "error": f"{type(result).__name__}: {result}"[:200]})
        elif result is None:
            outcomes.append({"ticker": order["ticker"], "filled": "0", "status": "not_sent"})
        else:
            outcomes.append({"ticker": order["ticker"], "filled": result.get("filled", "0"), "status": result["status"],
                             **({"error": result["error"]} if "error" in result else {})})
    return results, outcomes, failure


Submit = Callable[[list, dict], Any]  # async (orders, context) -> results in order


async def unwind(orders: list, results: list, context: dict, *, slippage: float, attempts: int, delay: float,
                 held: Callable[[dict], Decimal], submit: Submit, logger: logging.Logger = log,
                 wait: Callable[[float], Awaitable[None]] = asyncio.sleep) -> dict:
    """Sell every leg back to the smallest fill: up to `attempts` tries, `delay` seconds apart
    (an async sleep: the event loop keeps running). Never asks for more than is held.
    Returns the `basket_unwind` record's fields plus `planned` and `sold` per ticker."""
    legs = {o["ticker"]: o for o in unwind_orders(orders, results, slippage)}
    planned = {t: Decimal(o["count"]) for t, o in legs.items()}
    sold = dict.fromkeys(planned, Decimal(0))
    for attempt in range(attempts):
        pending = []
        for t, order in legs.items():
            left = planned[t] - sold[t]
            n = min(left, Decimal(held(order)))
            if n < left:
                logger.warning("UNWIND %s %s: %s left to sell, %s held", t, order["side"], left, n)
            if n > 0:
                pending.append({**order, "count": count_str(n), "client_order_id": str(uuid.uuid4())})
        if not pending:
            break
        await wait(delay if attempt else 0)
        # One refused leg must neither stop the trader nor hide what the others sold.
        outcomes = await asyncio.gather(
            *(submit([o], {**context, "repair": "unwind", "attempt": attempt + 1}) for o in pending),
            return_exceptions=True)
        for order, outcome in zip(pending, outcomes, strict=True):
            if isinstance(outcome, Exception):
                logger.warning("UNWIND %s attempt %d refused: %s", order["ticker"], attempt + 1, outcome)
            elif isinstance(outcome, BaseException):
                raise outcome
            else:
                sold[order["ticker"]] += Decimal(str(outcome[0].get("filled") or 0))
    return {"complete": all(sold[t] >= n for t, n in planned.items()),
            "legs": [{"ticker": t, "excess": float(n), "sold": float(sold[t])} for t, n in planned.items()],
            "planned": planned, "sold": sold}


def has_buyer(book: Book | None, order: dict) -> bool | None:
    """Would this sell-back trade against anything in the book? None: no book to tell by."""
    if book is None:
        return None
    limit = float(order["price"])
    if order["side"] == "ask":
        return any(q > 0 and p >= limit - 1e-9 for p, q in book.yes_bids)
    return any(q > 0 and p <= limit + 1e-9 for p, q in book.yes_asks)


class SellBackRetry:
    """When a one-sided leg that did not sell may be offered again: after `first` seconds, then
    twice as long each time, up to `longest`. A sale starts over. Kept in memory, so a restarted
    trader tries every leg once at once.

    On 2026-12-28 to 30 the live trader offered 15 worthless legs of KXBTCY-27JAN0100 every
    minute: 15,897 orders, 7 of them filled.
    """

    def __init__(self, first: float = 60.0, longest: float = 3600.0):
        self.first, self.longest = first, longest
        self._tries: dict[tuple[str, str], tuple[int, float]] = {}  # leg -> failures in a row, next try

    def due(self, item: dict, now: float) -> bool:
        return now >= self._tries.get((item["trade_id"], item["ticker"]), (0, now))[1]

    def tried(self, item: dict, sold: Decimal, now: float) -> float:
        """Note one attempt; returns the seconds until the next is allowed."""
        key = item["trade_id"], item["ticker"]
        if sold > 0:
            self._tries.pop(key, None)
            return 0.0
        failures = self._tries.get(key, (0, 0.0))[0] + 1
        wait = min(self.longest, self.first * 2.0 ** min(failures, 30))
        self._tries[key] = failures, now + wait
        return wait


async def reconcile_lots(items: list, *, slippage: float, held: Callable[[dict], Decimal], submit: Submit,
                         observe: Callable[[str, dict], Any], retry: SellBackRetry, clock: Callable[[], float],
                         buyer: Callable[[dict], bool | None], logger: logging.Logger = log) -> list[dict]:
    """Sell back the one-sided legs `one_sided` found, never more than is held.
    A leg that `retry` holds back, or whose book `buyer` says has nobody to sell to, gets no order.
    Each attempt is recorded as `basket_reconcile`; a refusal is logged, never raised."""
    done = []
    for it, order in zip(items, stranded_orders(items, slippage), strict=True):
        n = min(Decimal(order["count"]), Decimal(held(order)))
        if n <= 0 or not retry.due(it, clock()) or buyer(order) is False:
            continue
        context = {"trade_id": it["trade_id"], "event": it["event"], "repair": "reconcile"}
        logger.warning("RECONCILE %s %s: %s one-sided (entry %.4f); selling back at %s",
                       it["trade_id"], it["ticker"], n, it["entry"], order["price"])
        try:
            result = (await submit([{**order, "count": count_str(n), "client_order_id": str(uuid.uuid4())}], context))[0]
            sold = result.get("filled", "0")
        except Exception as exc:
            logger.warning("RECONCILE %s refused: %s", it["ticker"], exc, exc_info=True)
            sold = "0"
        wait = retry.tried(it, Decimal(str(sold)), clock())
        record = {**context, "ticker": it["ticker"], "excess": str(n), "sold": str(sold), "price": order["price"],
                  "retry_after": wait}
        observe("basket_reconcile", record)
        done.append(record)
    return done


def ledger_verdicts(events: list, observe: Callable[[str, dict], Any], halt: Callable[[str], Any]) -> str | None:
    """Halts and settled-trade verdicts from a pool's active events.

    Returns the reason of the newest halt not cleared (None if none). Each settled trade is
    reported once as `basket_settled`, judged with the basket's own context (manual and
    reconcile sales carry only the trade ID); a loss halts unless the basket was partial
    (a partial basket's loss is directional exposure, not evidence against the payoff).
    A trade with no recorded basket legs ("unknown", e.g. a manual trade) halts on a loss.
    Judged once: a reviewed and cleared halt must not return on every restart."""
    cleared = {e["data"].get("halt_id") for e in events
               if e["type"] == "observation" and e["data"].get("kind") == "halt_cleared"}
    reported = {e["data"]["trade_id"] for e in events
                if e["type"] == "observation" and e["data"].get("kind") == "basket_settled"}
    halted = None
    contexts: dict[str, dict] = {}
    quantities: dict[str, dict] = {}
    for event in events:
        d = event["data"]
        if event["type"] == "observation" and d.get("kind") == "halt" and event["record_id"] not in cleared:
            halted = d["reason"]
        context = d.get("context", {})
        tid = context.get("trade_id")
        if event["type"] == "transaction" and tid:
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
            observe("basket_settled", {"trade_id": tid, "net_pnl": str(pnl), "fill_status": status, "context": context,
                                       "filled_legs": [{"ticker": ticker, "side": side, "quantity": str(qty)}
                                                       for (ticker, side), qty in quantities.get(tid, {}).items()]})
        if tid not in reported and pnl < Decimal("-0.005") and status != "partial":
            halt(f"settled trade {tid} lost ${-pnl:.2f}")
    return halted


# --------------------------------------------------------------------------- engine

@dataclass
class EngineConfig:
    live: bool = False
    dry_run: bool = False  # live only: build and record each order, send nothing
    # Money rules, read by the sizer
    max_sets: int = 500
    max_event_frac: float = 0.20  # share of pool equity one event may hold
    max_total_frac: float = 1.00  # share of pool equity all open trades may hold
    max_open_events: int = 25
    risk_free: float = 0.05
    min_net: float = 0.10
    min_apr: float | None = None
    max_apr: float | None = 20.0
    # Entry gates
    min_gap_age: float = 0.05
    max_feed_lag: float = 0.5
    max_book_age: float = 60.0
    survival_table: str | None = None
    survival_prior: float = 10.0
    min_survival: float = 0.0
    miss_loss_frac: float = 0.01
    cooldown: float = 30.0
    miss_cooldown: float = 1800.0
    # Repair and reconcile
    unwind_slippage: float = 0.10
    unwind_attempts: int = 3
    unwind_delay: float = 1.0
    reconcile_every: float = 60.0
    reconcile_after: float = 120.0
    reconcile_retry_max: float = 3600.0  # longest wait between tries to sell a leg nobody buys
    hold_trades: list = field(default_factory=list)
    # Loop
    poll_seconds: float = 1.0
    heartbeat_seconds: float = 30.0
    kill_file: str | None = None
    leg_workers: int = 16


@dataclass
class Limits:
    """What the pool lets one event spend now; the sizer must stay inside it."""
    cash: float
    equity: float
    exposure: float
    event_exposure: float

    def capital(self, cfg: EngineConfig) -> float:
        return max(0.0, min(self.cash, cfg.max_total_frac * self.equity - self.exposure,
                            cfg.max_event_frac * self.equity - self.event_exposure))


Detector = Callable[[str, dict, dict[str, Book]], "Opportunity | None"]
Sizer = Callable[[Opportunity, Limits, EngineConfig], "Quote | None"]


class UnclearSend(RuntimeError):
    """A leg's send failed without a definite answer: it may have filled. The trader stops."""


class BasketEngine:
    """Detect, size, gate, send, repair and reconcile baskets on one Kalshi cash pool.

    `universe` maps event to info with at least `tickers`; the detector gets it as is.
    Subclasses override `repair` for another repair policy (the default sells back to
    complete sets).
    """
    strategy = "basket"

    def __init__(self, cfg: EngineConfig, store: Store, pool: str, adapter: Any, books: BookSource,
                 universe: dict[str, dict], detector: Detector, sizer: Sizer, *,
                 run_id: str | None = None, revision: str = "unknown", clock: Callable[[], float] = time.time):
        if cfg.dry_run and not cfg.live:
            raise ValueError("dry_run requires live mode")
        self.cfg, self.store, self.books, self.universe = cfg, store, books, universe
        self.detector, self.sizer, self.clock = detector, sizer, clock
        self.broker = Broker(store, pool, adapter, run_id)
        if self.broker.mode != ("live" if cfg.live else "paper"):
            raise ValueError(f"pool {pool} is a {self.broker.mode} pool; "
                             f"{'--live needs a live pool' if cfg.live else 'paper runs need a paper pool'}")
        self.run_id = self.broker.run_id
        self.survival = gapgate.SurvivalTable.load(cfg.survival_table, cfg.survival_prior)
        self._pool = ThreadPoolExecutor(max_workers=cfg.leg_workers, thread_name_prefix="leg")
        self._threads: dict[int, Broker] = {}
        self.episodes: dict[str, float] = {}  # event -> when its gap was first seen
        self.cooldown_until: dict[str, float] = {}
        self.sent_trades: dict[str, float] = {}
        self.sell_retry = SellBackRetry(cfg.reconcile_every, cfg.reconcile_retry_max)
        self.halted: str | None = None
        self.positions: dict[str, dict] = {}
        self.counters = {"scans": 0, "opportunities": 0, "trades": 0, "rejects": 0}
        self.broker.start(self.strategy, revision, _jsonable(cfg))
        self.resume()

    # -- state ---------------------------------------------------------------

    def resume(self) -> None:
        """Rebuild holdings, halts and settled-trade verdicts from the ledger."""
        state = self.broker.state()
        self.positions = {}
        for lot in state.lots.values():
            context = lot["context"] or {}
            tid = context.get("trade_id") or f"manual:{lot['market']}"
            p = self.positions.setdefault(tid, {"event": context.get("event"), "capital": 0.0, "legs": []})
            p["capital"] += float(lot["cost"])
            p["legs"].append({"ticker": lot["market"], "quantity": float(lot["quantity"])})
        events = active_events(self.store.events(self.broker.pool_id, kinds=("transaction", "observation", "correction"),
                                                 observations=("halt", "halt_cleared", "basket_settled")))
        halted = ledger_verdicts(events, self.broker.observe, self.halt)
        if halted:
            self.halted = halted

    def halt(self, reason: str) -> None:
        if not self.halted:
            self.halted = reason
            self.broker.observe("halt", {"reason": reason})
            log.error("HALT: %s", reason)

    def exposure(self, event: str | None = None) -> float:
        return sum(p["capital"] for p in self.positions.values() if event is None or p["event"] == event)

    def open_events(self) -> set:
        return {p["event"] for p in self.positions.values() if p["event"]}

    def limits(self, event: str) -> Limits:
        state = self.broker.state()
        return Limits(float(self.broker.available), float(state.contributed + state.realized),
                      self.exposure(), self.exposure(event))

    def held(self, order: dict) -> Decimal:
        """Contracts this pool can still close on the order's side (the reduce-only limit)."""
        return self.broker.closing_quantity(order)

    def _reject(self, event: str, reason: str, **extra: Any) -> None:
        self.counters["rejects"] += 1
        self.broker.observe("reject", {"event": event, "reason": reason, **extra})

    # -- scan ----------------------------------------------------------------

    def scan(self) -> None:
        """One pass over the universe: detect, size, gate and execute."""
        self.counters["scans"] += 1
        if self.cfg.kill_file and os.path.exists(self.cfg.kill_file):
            self.halt("kill switch file present")
        if self.halted:
            return
        lag = self.books.lag()
        for event, info in self.universe.items():
            if self.halted:
                return
            now = self.clock()
            books = self.books.snapshot(list(info["tickers"]))
            if any(t not in books for t in info["tickers"]):
                self.episodes.pop(event, None)
                continue
            if max(now - b.received for b in books.values()) > self.cfg.max_book_age:
                self.episodes.pop(event, None)
                self._reject(event, "stale_book")
                continue
            opp = self.detector(event, info, books)
            if opp is None:
                self.episodes.pop(event, None)
                continue
            if event not in self.episodes:
                self.episodes[event] = now
                self.counters["opportunities"] += 1
            block = self._risk_block(event)
            if block:
                self._reject(event, block)
                continue
            q = self.sizer(opp, self.limits(event), self.cfg)
            if q is None:
                self._reject(event, "sized_out")
                continue
            p, _ = self.survival.p(gapgate.series_of(event))
            c = self.cfg
            why, _ = gapgate.check(gapgate.GateConfig(c.min_gap_age, c.max_feed_lag, c.min_survival, c.miss_loss_frac),
                                   now - self.episodes[event], lag, q.net, q.capital, p)
            if why == "too_young":
                continue
            if why:
                self._reject(event, why, apr=q.apr)
                continue
            self.execute(q)

    def _risk_block(self, event: str) -> str | None:
        if self.clock() < self.cooldown_until.get(event, 0):
            return "cooldown"
        if event not in self.open_events() and len(self.open_events()) >= self.cfg.max_open_events:
            return "max_open_events"
        return None

    # -- execute -------------------------------------------------------------

    def _thread_broker(self) -> Broker:
        """One broker per leg thread: SQLite connections cannot cross threads."""
        import threading
        key = threading.get_ident()
        broker = self._threads.get(key)
        if broker is None:
            broker = Broker(Store(self.store.root), self.broker.pool_id, self.broker.adapter, self.run_id)
            self._threads[key] = broker
        return broker

    def _parallel(self, fn: Callable, items: list) -> list:
        futures = [self._pool.submit(fn, item) for item in items]
        out: list = []
        for f in futures:
            try:
                out.append(f.result())
            except Exception as exc:  # returned, not raised: one leg must not hide the others
                log.warning("leg call failed", exc_info=True)
                out.append(exc)
        return out

    def execute(self, q: Quote) -> dict:
        """Send every leg, classify what came back, repair uneven fills. Returns the outcome."""
        trade_id = uuid.uuid4().hex[:12]
        context = {"trade_id": trade_id, "event": q.event, "strategy": self.strategy, "sets": q.sets,
                   "intended_legs": q.legs, "expected_net": q.net, "apr": q.apr, "days": q.opp.days, **q.opp.note}
        orders = []
        for leg in q.legs:
            prices = [p for p, qty in leg["levels"] if qty > 0]
            limit = max(prices) if leg["side"] == "bid" else min(prices)
            orders.append({"client_order_id": str(uuid.uuid4()), "ticker": leg["ticker"], "side": leg["side"],
                           "count": str(q.sets), "price": price_str(limit), "time_in_force": "immediate_or_cancel",
                           "self_trade_prevention_type": "taker_at_cross"})
        self.sent_trades[trade_id] = self.clock()
        if self.cfg.live:
            # Live pools record each order's intent as it is submitted.
            results = self._parallel(lambda o: self._thread_broker().submit(o, context), orders)
        else:
            orders, refused = self.broker.record_basket(orders, context)
            if refused:
                self._reject(q.event, "leg_refused", why=refused["reason"])
                self.cooldown_until[q.event] = self.clock() + self.cfg.cooldown
                return {"trade_id": trade_id, "refused": refused}
            results = self._parallel(lambda o: self._thread_broker().send_recorded(o), orders)
        results, outcomes, failure = classify(orders, results)
        self.broker.observe("basket_execution", {"context": context, "outcomes": outcomes})
        if failure is not None:
            self.resume()
            raise UnclearSend(f"basket {trade_id}: {type(failure).__name__}: {failure}") from failure
        if len({Decimal(o["filled"]) for o in outcomes}) > 1:
            self.repair(q, context, orders, results)
        self.resume()
        if any(Decimal(o["filled"]) > 0 for o in outcomes):
            self.counters["trades"] += 1
        missed = any(o["status"] != "filled" for o in outcomes)
        self.cooldown_until[q.event] = self.clock() + (self.cfg.miss_cooldown if missed else self.cfg.cooldown)
        self.episodes.pop(q.event, None)
        return {"trade_id": trade_id, "outcomes": outcomes}

    async def _submit(self, orders: list, context: dict) -> list:
        """Orders sent concurrently, each through its leg thread's broker; an error is raised."""
        import asyncio
        out = await asyncio.to_thread(self._parallel, lambda o: self._thread_broker().submit(o, context), orders)
        for item in out:
            if isinstance(item, BaseException):
                raise item
        return out

    def repair(self, q: Quote, context: dict, orders: list, results: list) -> None:
        """Default repair policy: keep complete sets, sell every contract above them."""
        import asyncio
        record = asyncio.run(unwind(orders, results, context, slippage=self.cfg.unwind_slippage,
                                    attempts=self.cfg.unwind_attempts, delay=self.cfg.unwind_delay,
                                    held=self.held, submit=self._submit))
        self.broker.observe("basket_unwind", {"context": context, "complete": record["complete"], "legs": record["legs"]})

    def reconcile(self) -> list[dict]:
        """Sell back one-sided legs the per-basket repair never saw (held across a restart,
        or left by an error mid-basket). Trades in `hold_trades` and recent ones are left."""
        import asyncio
        now = self.clock()
        recent = {t for t, at in self.sent_trades.items() if now - at < self.cfg.reconcile_after}
        items = one_sided(self.broker, set(self.cfg.hold_trades) | recent)
        books = self.books.snapshot([it["ticker"] for it in items]) if items else {}
        done = asyncio.run(reconcile_lots(items, slippage=self.cfg.unwind_slippage, held=self.held,
                                          submit=self._submit, observe=self.broker.observe,
                                          retry=self.sell_retry, clock=self.clock,
                                          buyer=lambda o: has_buyer(self._current(books.get(o["ticker"])), o)))
        if done:
            self.resume()
        return done

    def _current(self, book: Book | None) -> Book | None:
        return book if book is not None and self.clock() - book.received <= self.cfg.max_book_age else None

    # -- loop ----------------------------------------------------------------

    def run(self, duration: float | None = None) -> None:
        """Scan until `duration` seconds pass, a halt, or an unclear send stops the trader."""
        started = last_reconcile = last_beat = time.monotonic()
        self.broker.observe("run_start", {"mode": "live" if self.cfg.live else "paper", "dry_run": self.cfg.dry_run})
        try:
            if self.cfg.reconcile_every > 0:
                self.reconcile()
            while duration is None or time.monotonic() - started < duration:
                self.scan()
                now = time.monotonic()
                if self.cfg.reconcile_every > 0 and now - last_reconcile >= self.cfg.reconcile_every:
                    last_reconcile = now
                    self.reconcile()
                if now - last_beat >= self.cfg.heartbeat_seconds:
                    last_beat = now
                    self.resume()
                    self.broker.observe("heartbeat", {"cash": str(self.broker.available), "exposure": self.exposure(),
                                                      "open_trades": len(self.positions), "halted": self.halted,
                                                      "counters": dict(self.counters)})
                time.sleep(self.cfg.poll_seconds)
        finally:
            self.broker.observe("run_stop", {"counters": dict(self.counters), "halted": self.halted})
            self._pool.shutdown(wait=True)


def _jsonable(cfg: Any) -> dict:
    from dataclasses import asdict
    return dict(asdict(cfg))
