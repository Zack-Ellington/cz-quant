import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from stream_book import QuoteUnavailable, StreamBook


def fake(**fields: Any) -> Any:
    """A duck-typed stand-in for a venue client."""
    return SimpleNamespace(**fields)


def message(age: float = 0, state="MARKET_STATE_OPEN", slug="game"):
    return {"marketData": {"marketSlug": slug, "state": state,
        "transactTime": datetime.fromtimestamp(time.time() - age, UTC).isoformat(),
        "bids": [{"px": {"value": ".60"}, "qty": "100"}],
        "offers": [{"px": {"value": ".62"}, "qty": "100"}]}}


def feed():
    return StreamBook(fake(), "game", 2)


def test_snapshot_freshness_and_disconnect():
    f = feed()
    with pytest.raises(QuoteUnavailable, match="unavailable"):
        f.snapshot()
    f.accept(message())
    assert f.snapshot()["execution_quote"]["source"] == "polymarket_us_websocket"
    f.received -= 3
    with pytest.raises(QuoteUnavailable, match="stale"):
        f.snapshot()
    f.clear()
    with pytest.raises(QuoteUnavailable, match="unavailable"):
        f.snapshot()


@pytest.mark.parametrize("age", [3, -5])
def test_old_or_future_exchange_timestamp_is_rejected(age):
    f = feed()
    f.accept(message(age))
    with pytest.raises(QuoteUnavailable, match="stale"):
        f.snapshot()


def test_suspended_market_and_wrong_slug():
    f = feed()
    f.accept(message(slug="other"))
    with pytest.raises(QuoteUnavailable, match="unavailable"):
        f.snapshot()
    f.accept(message(state="MARKET_STATE_SUSPENDED"))
    with pytest.raises(QuoteUnavailable, match="not_open"):
        f.snapshot()


def test_duplicate_or_old_messages_do_not_refresh_age():
    f = feed()
    m = message()
    f.accept(m)
    received = f.received
    f.accept(m)
    f.accept(message(10))
    assert f.received == received


def test_reconnect_clears_cache_and_signs_again(monkeypatch):
    from contextlib import contextmanager
    signatures = []
    client = fake(api="https://api.polymarket.us", headers=lambda *a: signatures.append(a) or {})
    f = StreamBook(client, "game", 2)
    f.accept(message())
    calls = []
    @contextmanager
    def connection(*a, **k):
        calls.append(a)
        assert f.data is None
        if len(calls) == 1:
            raise ConnectionError("disconnected")
        f.stop.set()
        yield fake(send=lambda s: None)
    monkeypatch.setattr("stream_book.connect", connection)
    monkeypatch.setattr(f.stop, "wait", lambda *a: None)
    f._run()
    assert len(calls) == 2
    assert signatures == [("GET", "/v1/ws/markets")] * 2
    assert f.data is None


def test_a_silent_subscription_is_replaced(monkeypatch):
    """Polymarket US can answer a subscription made as a market opens with an old CLOSED snapshot
    and then never publish to it, while new subscriptions get the live book."""
    from contextlib import contextmanager
    client = fake(api="https://api.polymarket.us", headers=lambda *a: {})
    f = StreamBook(client, "game", 2)
    clock = [0.0]
    monkeypatch.setattr("stream_book.time.monotonic", lambda: clock[0])
    calls = []

    class Silent:
        def __init__(self):
            self.sent = False

        def send(self, s):
            pass

        def recv(self, timeout):
            if not self.sent:
                self.sent = True
                return ('{"marketData": {"marketSlug": "game", "state": "MARKET_STATE_CLOSED", '
                        '"transactTime": "2026-12-07T01:03:01Z", "bids": [], "offers": []}}')
            clock[0] += 1  # one quiet second per poll
            raise TimeoutError

    @contextmanager
    def connection(*a, **k):
        calls.append(clock[0])
        if len(calls) == 2:
            f.stop.set()
        yield Silent()

    monkeypatch.setattr("stream_book.connect", connection)
    monkeypatch.setattr(f.stop, "wait", lambda *a: None)
    f._run()
    assert len(calls) == 2
    assert calls[1] - calls[0] == pytest.approx(StreamBook.resubscribe_after, abs=1.5)


def test_a_live_subscription_is_kept(monkeypatch):
    import json
    from contextlib import contextmanager
    client = fake(api="https://api.polymarket.us", headers=lambda *a: {})
    f = StreamBook(client, "game", 2)
    clock = [0.0]
    monkeypatch.setattr("stream_book.time.monotonic", lambda: clock[0])
    calls = []

    class Live:
        def send(self, s):
            pass

        def recv(self, timeout):
            clock[0] += 1
            if clock[0] > 3 * StreamBook.resubscribe_after:
                f.stop.set()
            return json.dumps(message())

    @contextmanager
    def connection(*a, **k):
        calls.append(1)
        yield Live()

    monkeypatch.setattr("stream_book.connect", connection)
    f._run()
    assert len(calls) == 1


def test_execution_pricing_never_falls_back_to_rest(setup, monkeypatch):
    _store, create, build = setup
    engine = build(create())
    f = StreamBook(engine.poly, engine.pair.polymarket_market, 2)
    engine.stream_book = f
    monkeypatch.setattr(engine.poly, "books", lambda *a: pytest.fail("REST book used"))
    assert engine.price_pair()[1] == "polymarket_websocket_unavailable"
    f.accept(message(3, slug=f.slug))
    assert engine.price_pair()[1] == "polymarket_websocket_stale"
    f.accept(message(slug=f.slug))
    assert engine.price_pair()[1] not in ("polymarket_websocket_stale", "polymarket_websocket_unavailable")


def test_stale_before_submission_sends_no_order_or_cooldown(setup, monkeypatch):
    store, create, build = setup
    engine = build(create(), profit_slippage=True, max_basket_dollars=50)
    basket = engine.scan()
    assert basket is not None
    monkeypatch.setattr(engine, "price_pair", lambda **_: (basket, "ok"))
    engine.stream_book = StreamBook(engine.poly, engine.pair.polymarket_market, 2)
    engine.execute(basket)
    assert not store.events(kinds=("order", "execution"))


def test_disconnect_after_first_fill_blocks_second_and_retains_repair(setup, monkeypatch):
    store, create, build = setup
    engine = build(create(), profit_slippage=True, max_basket_dollars=50)
    basket = engine.scan()
    assert basket is not None
    monkeypatch.setattr(engine, "price_pair", lambda **_: (basket, "ok"))
    f = StreamBook(engine.poly, engine.pair.polymarket_market, 2)
    snapshot = message(slug=f.slug)
    snapshot['marketData']['bids'][0]['px']['value'] = '.62'
    snapshot['marketData']['offers'][0]['px']['value'] = '.66'
    f.accept(snapshot)
    engine.stream_book = f
    first = min(basket.legs, key=lambda l: float(l['depth']))
    broker = engine.brokers[first['venue']]
    original = broker.adapter.create_order
    def fill_then_disconnect(order, bound):
        result = original(order, bound)
        f.clear()
        return result
    monkeypatch.setattr(broker.adapter, "create_order", fill_then_disconnect)
    engine.execute(basket)
    assert len([e for e in store.events(kinds=("order",)) if e['data']['status']=='intent']) == 1
    assert engine.halted
    assert broker.state().lots


def test_book_age_is_split_into_transport_and_parse(tmp_path, monkeypatch):
    trace = tmp_path / "trace.csv"
    monkeypatch.setenv("POLYMARKET_TRACE", str(trace))
    f = feed()
    sent = message(age=0.5)
    f.accept(sent, arrived=time.time() - 0.2)
    quote = f.snapshot()["execution_quote"]
    assert 0.25 < quote["transport_seconds"] < 0.35  # their clock -> recv() returned
    assert 0.15 < quote["parse_seconds"] < 0.5       # recv() -> stored
    f.accept(sent, arrived=time.time())              # repeat of the same snapshot: traced, not applied
    f.accept(message())                              # no arrival time (REST): no split
    assert f.snapshot()["execution_quote"]["transport_seconds"] is None
    f.close()
    lines = [line.split(",") for line in trace.read_text().splitlines()]
    assert [row[3] for row in lines] == ["1", "0"]
    assert all(row[4] == "MARKET_STATE_OPEN" and float(row[0]) < float(row[1]) <= float(row[2]) for row in lines)
