"""An order Kalshi turns away with 429 is sent again; an order that may have been accepted never is."""
import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from czquant import ratelimit
from czquant.kalshi import ORDER_RESEND_DELAYS, Kalshi
from czquant.order_guard import _sending


def client(answer: Callable[[httpx.Request], httpx.Response]) -> Kalshi:
    api = Kalshi(authenticated=False)
    api.http.close()
    api.http = httpx.Client(transport=httpx.MockTransport(answer))
    return api


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []
    monkeypatch.setattr("czquant.kalshi.time.sleep", delays.append)
    monkeypatch.setattr("czquant.kalshi.ratelimit.acquire", lambda **kwargs: None)
    return delays


def test_a_refused_order_is_sent_again_unchanged(slept: list[float]) -> None:
    sent: list[bytes] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(429 if len(sent) < 3 else 201, json={"order": {"order_id": "v1"}})
    with _sending():
        reply = client(answer).create_order({"ticker": "T", "client_order_id": "one"})
    assert reply["order"]["order_id"] == "v1"
    assert len(sent) == 3
    assert set(sent) == {sent[0]}
    assert slept == list(ORDER_RESEND_DELAYS[:2])


def test_an_order_refused_every_time_still_fails(slept: list[float]) -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(429)
    with _sending(), pytest.raises(httpx.HTTPStatusError):
        client(answer).create_order({"ticker": "T"})
    assert len(sent) == 1 + len(ORDER_RESEND_DELAYS)


@pytest.mark.parametrize("status", [400, 408, 409, 500, 503])
def test_an_order_with_any_other_error_is_sent_once(slept: list[float], status: int) -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status)
    with _sending(), pytest.raises(httpx.HTTPStatusError):
        client(answer).create_order({"ticker": "T"})
    assert len(sent) == 1


def test_a_timed_out_order_is_sent_once(slept: list[float]) -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        raise httpx.ReadTimeout("no answer")
    with _sending(), pytest.raises(httpx.ReadTimeout):
        client(answer).create_order({"ticker": "T"})
    assert len(sent) == 1


def test_a_refused_transfer_is_not_sent_again(slept: list[float]) -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(429)
    with pytest.raises(httpx.HTTPStatusError):
        client(answer).request("POST", "/portfolio/subaccounts/transfer", {})
    assert len(sent) == 1


def test_a_28_leg_basket_survives_kalshis_order_limit(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-31: legs sent at 15 a second against a limit of 10 lost 2 of 28 to 429.
    28 legs at 15 a second only just reach that limit, so this sends 30 a second to pass it every time."""
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path))
    monkeypatch.setenv("KALSHI_SHARED_RPS", "30")
    lock, tokens, last, refused, filled = threading.Lock(), 10.0, time.monotonic(), 0, []

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal tokens, last, refused
        with lock:
            now = time.monotonic()
            tokens, last = min(10.0, tokens + (now - last) * 10), now
            if tokens < 1:
                refused += 1
                return httpx.Response(429)
            tokens -= 1
            filled.append(json.loads(request.content)["client_order_id"])
            return httpx.Response(201, json={})
    api, turns = client(answer), ratelimit.Turns(28)

    def leg(i: int) -> None:
        with _sending(), turns.turn(i):
            api.create_order({"client_order_id": str(i)})
    with ThreadPoolExecutor(28) as pool:
        list(pool.map(leg, range(28)))
    assert refused  # the limit did bite
    assert sorted(filled, key=int) == [str(i) for i in range(28)]
