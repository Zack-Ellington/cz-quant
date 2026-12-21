"""Per-order paper fills against fresh books; no coordinated-fill guarantee.

Taker orders (IOC/FOK) fill at once against the book, after `latency`.

Resting orders (good_till_canceled with post_only) are maker orders. One that would
cross the book when placed is rejected, as the venue rejects it. Otherwise it goes
live `latency` seconds after placement and fills, at its own limit and the maker fee,
whenever a later book shows the other side at or through that limit: a seller (or
buyer) there would have traded with it. Fills of resting orders are booked only when
the caller polls the order (`poll`). A cancel takes effect `latency` seconds after it
is sent, and the order can still fill until then.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
from typing import Any

from .broker import Broker, execution_summary
from .store import decimal, utc


from .book import levels

RESTING = "good_till_canceled"
# Kalshi charges makers 0.0175 x C x P x (1 - P) on series whose fee type names maker fees.
KALSHI_MAKER = Decimal("0.0175")
MAKER_FEE_TYPES = ("quadratic_with_maker_fees", "quadratic_with_combo_maker_fees")


class Paper:
    mode = "paper"
    venue = "kalshi"
    policy = "ioc-depth-v1"
    resting_policy = "resting-touch-v1"

    def __init__(self, client: Any, latency: float = 0.3, *,
                 fee_schedule: Callable[[dict[str, Any]], dict[str, Any]] | None = None):
        self.client, self.latency = client, latency
        self._fee_schedule = fee_schedule
        self.series: dict[str, Any] = {}
        # client_order_id -> {"order", "live_at", "dead_at"} for resting orders.
        self.resting: dict[str, dict[str, Any]] = {}

    def fee_schedule(self, market: dict[str, Any]) -> dict[str, Any]:
        """Use the supplied reader, or fetch and cache the market's Kalshi series."""
        if self._fee_schedule is not None:
            return self._fee_schedule(market)
        series_id = market.get("series_ticker") or market.get("event_ticker", "").split("-")[0]
        if series_id not in self.series:
            self.series[series_id] = self.client.get(f"/series/{series_id}").get("series", {})
        return self.series[series_id]

    def fee(self, fills: list[tuple[Decimal, Decimal]], schedule: dict[str, Any]) -> Decimal:
        """Kalshi's taker fee for one order's fills (YES price, quantity), rounded up to the cent."""
        fee_type = schedule.get("fee_type", "quadratic")
        if fee_type not in ("quadratic", "quadratic_with_maker_fees", "quadratic_with_combo_maker_fees"):
            raise ValueError(f"unsupported paper fee type: {fee_type}")
        multiplier = decimal(schedule.get("fee_multiplier", "1"))
        base = sum((q * p * (1 - p) for p, q in fills), Decimal(0))
        return (Decimal("0.07") * multiplier * base).quantize(Decimal("0.01"), rounding=ROUND_CEILING)

    def maker_fee(self, fills: list[tuple[Decimal, Decimal]], schedule: dict[str, Any]) -> Decimal:
        """Kalshi's maker fee: 0.0175 x multiplier x C x P x (1 - P), rounded up to the
        cent, on series with maker fees; nothing otherwise."""
        if schedule.get("fee_type", "quadratic") not in MAKER_FEE_TYPES:
            return Decimal(0)
        multiplier = decimal(schedule.get("fee_multiplier", "1"))
        base = sum((q * p * (1 - p) for p, q in fills), Decimal(0))
        return (KALSHI_MAKER * multiplier * base).quantize(Decimal("0.01"), rounding=ROUND_CEILING)

    def create_order(self, order: dict[str, Any], broker: Broker) -> dict[str, Any]:
        tif = order.get("time_in_force", "immediate_or_cancel")
        if tif == RESTING and order.get("post_only"):
            return self._rest(order, broker)
        if tif not in ("immediate_or_cancel", "fill_or_kill") or order.get("post_only"):
            broker.finish(order["client_order_id"], "rejected")
            raise NotImplementedError("paper policy supports taker IOC/FOK and post-only resting orders only")
        time.sleep(self.latency)
        identifier, requested = order["client_order_id"], decimal(order["count"])
        result = self._match(order, broker, requested, maker=False, all_or_none=tif == "fill_or_kill")
        if "status" in result:
            return result
        quantity = decimal(result["filled"])
        status = "filled" if quantity == requested else "canceled"
        broker.finish(identifier, status)
        return {**result, "client_order_id": identifier, "status": status}

    # -- taker and maker matching ------------------------------------------------

    def _match(self, order: dict[str, Any], broker: Broker, count: Decimal, *, maker: bool,
               all_or_none: bool = False, dry: bool = False) -> dict[str, Any]:
        """Fill up to `count` of the order against the current book, booking fills.

        Returns {"filled", "fee", "evidence", "execution"?}, or a terminal result
        (with "status") when the market is closed or the fill is refused. Taker fills
        pay the price they meet; maker fills pay their own limit. With `dry`, nothing
        is booked: only the quantity that would fill is returned.
        """
        ticker, identifier = order["ticker"], order["client_order_id"]
        raw, market = self.client.book(ticker), self.client.market(ticker)
        observed = utc()
        if market.get("status") not in ("active", "open"):
            if dry:
                return {"filled": "0"}
            broker.finish(identifier, "canceled")
            return {"client_order_id": identifier, "status": "canceled", "filled": "0"}
        book = levels(raw)
        source_side = "no" if order["side"] == "bid" else "yes"
        limit = decimal(order["price"])
        now = time.time()
        store = broker.store
        with store.transaction():
            store.db.execute("""CREATE TABLE IF NOT EXISTS consumed (
                portfolio TEXT, market TEXT, side TEXT, price TEXT, quantity TEXT, absent_since REAL,
                PRIMARY KEY(portfolio,market,side,price))""")
            update_consumed(store, ticker, book, now)
            consumed = {decimal(r[0]): decimal(r[1]) for r in store.db.execute(
                "SELECT price,quantity FROM consumed WHERE portfolio=? AND market=? AND side=?",
                (broker.pool_id, ticker, source_side))}
            fills, left = [], count
            for native_price, depth in book[source_side]:
                yes_price = 1 - native_price if source_side == "no" else native_price
                if (order["side"] == "bid" and yes_price > limit) or (order["side"] == "ask" and yes_price < limit):
                    continue
                qty = min(left, max(Decimal(0), depth - consumed.get(native_price, Decimal(0))))
                if qty > 0:
                    fills.append((native_price, limit if maker else yes_price, qty))
                    left -= qty
                if not left:
                    break
            quantity = count - left
            if all_or_none and left:
                quantity, fills = Decimal(0), []
            if dry:
                return {"filled": str(quantity)}
            if order.get("reduce_only"):
                closing = "no" if order["side"] == "bid" else "yes"
                held = sum((lot["quantity"] for lot in broker.state().lots.values()
                            if lot["market"] == ticker and lot["side"] == closing), Decimal(0))
                if quantity > held:
                    broker.finish(identifier, "rejected")
                    return {"client_order_id": identifier, "status": "rejected", "filled": "0"}
            schedule = self.fee_schedule(market)
            priced = [(p, q) for _, p, q in fills]
            fee = self.maker_fee(priced, schedule) if maker else self.fee(priced, schedule)
            evidence = {"policy": self.resting_policy if maker else self.policy, "observed_at": observed,
                        "book": raw, "fee_schedule": schedule, "levels": [[str(p), str(q)] for _, p, q in fills],
                        "latency_seconds": self.latency, **({"liquidity": "maker"} if maker else {})}
            store.append("market", {"ticker": ticker, "market": market, "book": raw}, source=None, at=observed)
            receipts = []
            if quantity:
                average = sum((p * q for _, p, q in fills), Decimal(0)) / quantity
                # Check exact cash effects including closing opposing positions and fees.
                state = broker.state()
                closing = "no" if order["side"] == "bid" else "yes"
                held = sum((lot["quantity"] for lot in state.lots.values()
                            if lot["market"] == ticker and lot["side"] == closing), Decimal(0))
                closed = min(quantity, held)
                opening_price = average if order["side"] == "bid" else 1 - average
                cash_change = closed * (1 - opening_price) - (quantity - closed) * opening_price - fee
                other_reservations = store.reserved(broker.pool_id) - decimal(broker._order(identifier)["reserved"])
                if state.cash + cash_change < other_reservations:
                    broker.finish(identifier, "rejected")
                    return {"client_order_id": identifier, "status": "rejected", "filled": "0"}
                # Fill sources stay unique across the several polls of one resting order.
                offset = decimal(broker._order(identifier)["filled"])
                remaining_fee = fee
                for index, (_, price, qty) in enumerate(fills):
                    allocated_fee = (fee * qty / quantity).quantize(Decimal("0.0001"), rounding=ROUND_DOWN) if index < len(fills)-1 else remaining_fee
                    remaining_fee -= allocated_fee
                    receipts.append((price, qty, allocated_fee))
                    source = f"paper:{identifier}:{index}" if not maker else f"paper:{identifier}:{offset}:{index}"
                    broker.fill(identifier, str(qty), str(price), str(allocated_fee), source, evidence)
                for native_price, _, qty in fills:
                    current = consumed.get(native_price, Decimal(0)) + qty
                    store.db.execute("INSERT OR REPLACE INTO consumed VALUES(?,?,?,?,?,NULL)",
                                     (broker.pool_id, ticker, source_side, str(native_price), str(current)))
            return {"filled": str(quantity), "fee": str(fee), "evidence": evidence,
                    **({"execution": execution_summary(receipts)} if receipts else {})}

    # -- resting (maker) orders --------------------------------------------------

    def _rest(self, order: dict[str, Any], broker: Broker) -> dict[str, Any]:
        identifier = order["client_order_id"]
        crossing = self._match(order, broker, decimal(order["count"]), maker=False, dry=True)
        if "status" in crossing or decimal(crossing["filled"]) > 0:
            # Post-only: an order that would trade on arrival is refused, never filled as a taker.
            broker.finish(identifier, "rejected")
            return {"client_order_id": identifier, "status": "rejected", "filled": "0",
                    "reason": "post_only_cross" if "status" not in crossing else "market_closed"}
        now = time.monotonic()
        self.resting[identifier] = {"order": order, "live_at": now + self.latency, "dead_at": None}
        broker.acknowledge(identifier, identifier, {"status": "resting", "policy": self.resting_policy})
        return {"client_order_id": identifier, "status": "resting", "filled": "0"}

    def poll(self, broker: Broker, identifier: str) -> dict[str, Any]:
        """Book the fills a resting order got since the last poll.

        Returns {"status": resting|filled|canceled, "new": quantity just filled,
        "filled": total, "execution"?: summary of the new fills}.
        """
        entry = self.resting.get(identifier)
        row = broker._order(identifier)
        total = decimal(row["filled"])
        if entry is None:
            return {"status": row["status"] if row["status"] in ("filled", "canceled", "rejected") else "canceled",
                    "new": "0", "filled": str(total)}
        order, now = entry["order"], time.monotonic()
        result: dict[str, Any] = {"filled": "0"}
        if now >= entry["live_at"]:
            result = self._match(order, broker, decimal(order["count"]) - total, maker=True)
            if "status" in result:  # market closed or fill refused: the order is gone
                self.resting.pop(identifier, None)
                return {"status": result["status"], "new": "0", "filled": str(total)}
        new = decimal(result["filled"])
        total += new
        status = "resting"
        if total >= decimal(order["count"]):
            status = "filled"
        elif entry["dead_at"] is not None and now >= entry["dead_at"]:
            status = "canceled"
        if status != "resting":
            self.resting.pop(identifier, None)
            broker.finish(identifier, status)
        return {"status": status, "new": str(new), "filled": str(total),
                **({"execution": result["execution"]} if "execution" in result else {})}

    def cancel_resting(self, identifier: str, broker: Broker) -> dict[str, Any]:
        """Send a cancel: it takes effect after `latency`, and `poll` books fills until then."""
        entry = self.resting.get(identifier)
        if entry is None:
            broker.finish(identifier, "canceled")
            return {"status": "canceled"}
        if entry["dead_at"] is None:
            entry["dead_at"] = time.monotonic() + self.latency
        return {"status": "cancel_pending"}


def update_consumed(store: Any, ticker: str, book: dict[str, Any], now: float) -> None:
    exists = store.db.execute("SELECT 1 FROM sqlite_master WHERE name='consumed'").fetchone()
    if not exists:
        return
    for row in store.db.execute("SELECT * FROM consumed WHERE market=?", (ticker,)).fetchall():
        present = decimal(row["price"]) in {p for p, _ in book[row["side"]]}
        key = (row["portfolio"], ticker, row["side"], row["price"])
        if present:
            store.db.execute("UPDATE consumed SET absent_since=NULL WHERE portfolio=? AND market=? AND side=? AND price=?", key)
        elif row["absent_since"] is None:
            store.db.execute("UPDATE consumed SET absent_since=? WHERE portfolio=? AND market=? AND side=? AND price=?", (now, *key))
        elif now - row["absent_since"] >= 300:
            store.db.execute("DELETE FROM consumed WHERE portfolio=? AND market=? AND side=? AND price=?", key)
