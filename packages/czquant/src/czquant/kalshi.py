"""Authenticated transport. Configuration is exported by the caller."""

from __future__ import annotations

import base64
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding

from . import ratelimit
from .http_errors import raise_for_status
from .order_guard import guard, is_order_write

# Venues keep an idle connection open for at least 60 s; httpx's default drops it after 5 s,
# so a rare request (an order) would otherwise pay a new TCP and TLS handshake.
KEEPALIVE_SECONDS = 300.0

# A 429 is the rate limiter turning a request away before it reaches the exchange, so the same
# order, with the same client order ID, can be sent again. Kalshi's basic tier takes 10 orders
# at once and 10 a second after that; a token is back in 0.1 s, with no other penalty.
ORDER_RESEND_DELAYS = (0.1, 0.2, 0.4, 0.8, 1.0)


def signed_headers(key_id: Any, key: Any, method: str, path: str) -> dict[str, str]:
    """Kalshi auth headers for a REST or websocket path; the query is not signed.

    Order writes are refused here too, so signing them directly does not get past the Broker."""
    guard("Kalshi", method, path)
    ts = str(int(time.time() * 1000))
    message = (ts + method + path.split("?", 1)[0]).encode()
    signature = key.sign(message) if isinstance(key, ed25519.Ed25519PrivateKey) else key.sign(
        message, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    return {"KALSHI-ACCESS-KEY": str(key_id), "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode()}


class Kalshi:
    def __init__(self, authenticated: bool = True, base_url: str | None = None):
        self.base = (base_url or os.environ.get("KALSHI_API_BASE_URL", "https://external-api.kalshi.com/trade-api/v2")).rstrip("/")
        self.key_id = os.environ.get("KALSHI_API_KEY_ID") if authenticated else None
        self.key: Any = None
        if self.key_id:
            self.key = serialization.load_pem_private_key(
                Path(os.environ["KALSHI_PRIVATE_KEY_PATH"]).expanduser().read_bytes(), password=None)
        self.http = httpx.Client(timeout=30, limits=httpx.Limits(keepalive_expiry=KEEPALIVE_SECONDS))

    def warm(self) -> None:
        """Keep the pooled connection to the order host open: one unsigned public read,
        outside the shared rate limiter. Its answer is ignored."""
        self.http.get(self.base + "/exchange/status", timeout=5)

    def headers(self, method: str, path: str) -> dict[str, str]:
        """Sign an HTTP or WebSocket handshake path, without query parameters."""
        guard("Kalshi", method, path)
        return signed_headers(self.key_id, self.key, method, path) if self.key else {}

    def request(self, method: str, path: str, data: dict[str, Any] | None = None,
                params: Any = None) -> dict[str, Any]:
        url = self.base + path
        guard("Kalshi", method, path)
        # Reads are retried. A write is sent again only when it is an order refused with 429, which
        # never reached the exchange. Uncertain writes (timeouts, 5xx) are reconciled, never resent.
        order = is_order_write(method, path)
        for attempt in range(5 if method == "GET" else 1 + len(ORDER_RESEND_DELAYS) if order else 1):
            headers = self.headers(method, urlparse(url).path)
            ratelimit.acquire()
            response = self.http.request(method, url, headers=headers, json=data, params=params)
            if order and response.status_code == 429 and attempt < len(ORDER_RESEND_DELAYS):
                # The other legs keep their pace: pushing every process back would delay them too.
                time.sleep(ORDER_RESEND_DELAYS[attempt])
                continue
            if response.status_code == 429:
                ratelimit.acquire(penalty=1.0)  # every process backs off, not just this one
            if method == "GET" and response.status_code in (429, 500, 502, 503, 504) and attempt < 4:
                time.sleep(0.5 * 2**attempt)
                continue
            raise_for_status(response, "Kalshi")
            return response.json() if response.content else {}
        raise RuntimeError("retries exhausted")

    def get(self, path: str, params: Any = None) -> dict[str, Any]:
        return self.request("GET", path, params=params)

    def pages(self, path: str, key: str, **params: Any) -> Iterator[dict[str, Any]]:
        cursor = None
        while True:
            data = self.get(path, {**params, **({"cursor": cursor} if cursor else {})})
            yield from data.get(key, [])
            cursor = data.get("cursor")
            if not cursor:
                break

    def book(self, ticker: str) -> dict[str, Any]:
        return self.get(f"/markets/{ticker}/orderbook")

    def market(self, ticker: str) -> dict[str, Any]:
        return self.get(f"/markets/{ticker}")["market"]

    def create_order(self, order: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/portfolio/events/orders", order)

    def cancel_order(self, venue_id: str, params: dict[str, Any]) -> dict[str, Any]:
        return self.request("DELETE", f"/portfolio/events/orders/{venue_id}", params=params)

    def amend_order(self, venue_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", f"/portfolio/events/orders/{venue_id}/amend", changes)
