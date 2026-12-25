"""Runtime guard: venue clients send order requests only while a Broker is sending one.

Every trade goes through a broker (design principle 5), which records the intent before
anything reaches a venue. The venue clients (Kalshi, PolymarketUS) call `guard` before they
sign or send a request; a write to an order endpoint outside `Broker` raises
`OrderGuardError` and nothing is sent. Reads, including Polymarket's POST book queries, are
never affected.

czlint's CZ014 catches direct order calls in strategy code statically; this guard covers
what a static check can't see (getattr, computed URLs, clients passed around). `_sending` is
private: czlint's CZ007 rejects importing it outside czquant.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

# Kalshi: /portfolio/events/orders, /portfolio/orders/...; Polymarket US: /v1/orders, /v1/order/<id>/cancel.
ORDER_PATH = re.compile(r"/orders?(?:/|$|\?)")

_broker_sending: ContextVar[bool] = ContextVar("czquant_broker_sending", default=False)


class OrderGuardError(RuntimeError):
    """An order request was attempted outside czquant.Broker."""


def is_order_write(method: str, path: str) -> bool:
    return method.upper() != "GET" and ORDER_PATH.search(path) is not None


def guard(venue: str, method: str, path: str) -> None:
    """Raise unless a Broker is sending, for writes to an order endpoint."""
    if is_order_write(method, path) and not _broker_sending.get():
        raise OrderGuardError(f"{venue} {method.upper()} {path.split('?', 1)[0]} refused: "
                              "orders, cancels and amendments go through czquant.Broker")


@contextmanager
def _sending() -> Iterator[None]:
    """Mark the current thread or task as sending for a Broker. Only Broker uses this."""
    token = _broker_sending.set(True)
    try:
        yield
    finally:
        _broker_sending.reset(token)
