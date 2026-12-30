"""Order connections stay open between rare orders."""
import httpx
from czquant import kalshi as kalshi_module
from czquant.kalshi import KEEPALIVE_SECONDS, Kalshi
from czquant.polymarket_us import PolymarketUS


def test_clients_keep_idle_connections_past_httpx_default():
    assert KEEPALIVE_SECONDS >= 120
    for client in (Kalshi(authenticated=False), PolymarketUS()):
        assert client.http._transport._pool._keepalive_expiry == KEEPALIVE_SECONDS  # pyright: ignore[reportAttributeAccessIssue]


def test_kalshi_warm_reads_the_order_host_outside_the_rate_limiter(monkeypatch):
    seen = []
    client = Kalshi(authenticated=False)
    client.http = httpx.Client(transport=httpx.MockTransport(lambda r: seen.append(str(r.url)) or httpx.Response(200)))
    monkeypatch.setattr(kalshi_module.ratelimit, "acquire", lambda **_: (_ for _ in ()).throw(AssertionError("paced")))
    client.warm()
    assert seen == [client.base + "/exchange/status"]


def test_polymarket_us_warm_never_delays_the_next_order():
    seen = []
    client = PolymarketUS(http=httpx.Client(transport=httpx.MockTransport(
        lambda r: seen.append(str(r.url)) or httpx.Response(404))), min_interval=60)
    client.warm()
    assert seen == [client.api + "/"]
    assert client._last == 0.0  # the pacer did not see it
