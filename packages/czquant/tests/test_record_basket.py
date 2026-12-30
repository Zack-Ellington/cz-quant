"""Recording a paper basket's legs in one transaction."""
from decimal import Decimal

import pytest
from czquant import Broker, Store


class Venue:
    mode, venue = "paper", "kalshi"

    def __init__(self):
        self.sent = []

    def create_order(self, order, broker):
        self.sent.append(order["ticker"])
        broker.finish(order["client_order_id"], "canceled")
        return {"client_order_id": order["client_order_id"], "status": "canceled", "filled": "0"}


def leg(ticker, price="0.30", count="10", side="bid", **extra):
    return {"ticker": ticker, "side": side, "count": count, "price": price, "time_in_force": "immediate_or_cancel", **extra}


def broker(tmp_path, cash="100", pool="p"):
    store = Store(tmp_path)
    store.create_pool(pool, "kalshi", cash)
    return Broker(store, pool, Venue(), "run")


def test_one_transaction_records_what_separate_submits_would(tmp_path):
    together, apart = broker(tmp_path / "a"), broker(tmp_path / "b")
    legs = [leg("A", client_order_id="1"), leg("B", "0.60", client_order_id="2"), leg("A", "0.40", side="ask", client_order_id="3")]
    commits = []
    together.store.db.set_trace_callback(lambda sql: commits.append(sql) if sql == "COMMIT" else None)
    orders, refused = together.record_basket(legs, {"trade_id": "t"})
    assert refused is None and len(commits) == 1 and orders == legs
    # The same checks one at a time, leaving each order pending as a basket's legs are.
    apart.adapter.create_order = lambda order, b: {"status": "pending"}
    for order in legs:
        apart.submit(order, {"trade_id": "t"})
    rows = [[tuple(r) for r in b.store.db.execute("SELECT id,request,context,status,reserved,filled FROM orders ORDER BY id")]
            for b in (together, apart)]
    assert rows[0] == rows[1] and together.available == apart.available
    intents = [[e["data"] for e in b.store.events("p", kinds=("order",))] for b in (together, apart)]
    assert intents[0] == intents[1]


def test_legs_count_against_the_same_cash_and_one_refusal_records_none(tmp_path):
    b = broker(tmp_path, cash="7")  # each leg reserves 3.00 plus fees: the third does not fit
    orders, refused = b.record_basket([leg("A"), leg("B"), leg("C")], {"trade_id": "t"})
    assert refused is not None
    assert orders == [] and refused["reason"] == "insufficient_cash" and refused["order"]["ticker"] == "C"
    assert b.orders() == [] and b.available == Decimal(7) and b.adapter.sent == []
    assert [e["data"]["kind"] for e in b.store.events("p", kinds=("observation",))] == ["order_rejected"]


def test_an_invalid_leg_records_none_and_leaves_the_broker_usable(tmp_path):
    b = broker(tmp_path)
    with pytest.raises(ValueError):
        b.record_basket([leg("A"), leg("B", count="0")])
    assert b.orders() == [] and b.submit(leg("A"))["status"] == "canceled"


def test_a_recorded_leg_is_sent_once_and_only_as_recorded(tmp_path):
    b = broker(tmp_path)
    (order,), _ = b.record_basket([leg("A")])
    with pytest.raises(ValueError):
        b.send_recorded({**order, "price": "0.99"})
    assert b.send_recorded(order)["status"] == "canceled" and b.adapter.sent == ["A"]
    with pytest.raises(ValueError):
        b.send_recorded(order)
    assert b.available == Decimal(100)


def test_live_pools_cannot_record_a_basket(tmp_path):
    b = broker(tmp_path)
    b.mode = "live"
    with pytest.raises(ValueError, match="paper"):
        b.record_basket([leg("A")])


# check_basket: the same cumulative checks, read-only, for live pools whose legs are
# submitted one by one.

def test_check_basket_refuses_a_basket_whose_legs_together_exceed_the_pool(tmp_path):
    b = broker(tmp_path, cash="7")  # each leg reserves 3.00 plus fees: the third does not fit
    refused = b.check_basket([leg("A"), leg("B"), leg("C")])
    assert refused is not None and refused["reason"] == "insufficient_cash" and refused["order"]["ticker"] == "C"
    assert b.orders() == [] and b.available == Decimal(7) and b.adapter.sent == []
    assert [e["data"]["kind"] for e in b.store.events("p", kinds=("observation",))] == ["order_rejected"]


def test_check_basket_passes_a_basket_that_fits_and_reserves_nothing(tmp_path):
    b = broker(tmp_path, cash="7")
    assert b.check_basket([leg("A"), leg("B")]) is None
    assert b.orders() == [] and b.available == Decimal(7)
    assert b.store.events("p", kinds=("observation",)) == []
    assert b.submit(leg("A"))["status"] == "canceled"  # the broker is usable afterwards


def test_check_basket_counts_the_fee_reserve_of_many_cheap_legs(tmp_path):
    # The 2026-12-29 live basket: 27 legs near 0.001 and one at 0.565, 10 sets each. The
    # strategy's exact fees made it fit $10.06; the pool reserves 0.0175 a contract per leg
    # (0.18 a leg), so the legs together need about $14.8 and the big leg was refused.
    b = broker(tmp_path, cash="10.06")
    cheap = [leg(f"K-{i}", price="0.003") for i in range(27)]
    refused = b.check_basket([*cheap, leg("K-BIG", price="0.565")])
    assert refused is not None and refused["reason"] == "insufficient_cash"
    assert b.orders() == []

