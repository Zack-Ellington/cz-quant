"""Venue clients refuse order writes unless a Broker is sending them."""

from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519
from czquant.kalshi import Kalshi, signed_headers
from czquant.order_guard import OrderGuardError, _sending, guard, is_order_write
from czquant.polymarket_us import PolymarketUS


def recording_kalshi(sent: list[httpx.Request]) -> Kalshi:
    client = Kalshi(authenticated=False)
    client.http.close()

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"order": {"order_id": "v1"}})

    client.http = httpx.Client(transport=httpx.MockTransport(answer))
    return client


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("czquant.kalshi.ratelimit.acquire", lambda **kwargs: None)


@pytest.mark.parametrize(("method", "path", "write"), [
    ("POST", "/portfolio/events/orders", True),
    ("DELETE", "/portfolio/events/orders/abc", True),
    ("POST", "/portfolio/events/orders/abc/amend", True),
    ("POST", "/v1/orders", True),
    ("POST", "/v1/order/abc/cancel", True),
    ("GET", "/portfolio/orders", False),        # reading orders is fine
    ("POST", "/books", False),                  # Polymarket book query is a POST read
    ("GET", "/markets/X/orderbook", False),
])
def test_order_writes_are_recognized(method: str, path: str, write: bool) -> None:
    assert is_order_write(method, path) is write


@pytest.mark.parametrize("call", [
    lambda k: k.create_order({"ticker": "T"}),
    lambda k: k.cancel_order("abc", {}),
    lambda k: k.amend_order("abc", {}),
    lambda k: k.request("POST", "/portfolio/events/orders", {}),
    lambda k: k.request("post", "/portfolio/" + "events/orders"),
    lambda k: k.headers("POST", "/trade-api/v2/portfolio/events/orders"),   # no signing either
])
def test_kalshi_refuses_order_writes_outside_a_broker(call: Any) -> None:
    sent: list[httpx.Request] = []
    with pytest.raises(OrderGuardError):
        call(recording_kalshi(sent))
    assert sent == []


def test_signing_directly_does_not_get_past_the_broker() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    with pytest.raises(OrderGuardError):
        signed_headers("id", key, "POST", "/trade-api/v2/portfolio/events/orders")
    assert signed_headers("id", key, "GET", "/trade-api/ws/v2")["KALSHI-ACCESS-KEY"] == "id"


def test_kalshi_reads_are_unaffected() -> None:
    sent: list[httpx.Request] = []
    recording_kalshi(sent).get("/portfolio/orders")
    assert [r.method for r in sent] == ["GET"]


def test_polymarket_us_refuses_order_writes_outside_a_broker() -> None:
    client = PolymarketUS("key-id", ed25519.Ed25519PrivateKey.generate(), min_interval=0)
    sent: list[httpx.Request] = []
    client.http.close()
    client.http = httpx.Client(transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, json={})))
    with pytest.raises(OrderGuardError):
        client.create_order({"marketSlug": "m"})
    with pytest.raises(OrderGuardError):
        client.cancel("abc", "m")
    assert sent == []


def test_sending_allows_and_then_resets() -> None:
    with _sending():
        guard("Kalshi", "POST", "/portfolio/events/orders")
    with pytest.raises(OrderGuardError):
        guard("Kalshi", "POST", "/portfolio/events/orders")
