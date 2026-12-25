"""Kalshi public-API readers for sum_history.py.

Copied from strategies/cross-market-polymarket/history_study.py (2026-12-24) so this
strategy no longer imports another strategy's code (docs/design-principles.md §3).
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"


class Limiter:
    def __init__(self, per_second: float):
        self.gap, self.lock, self.next = 1 / per_second, threading.Lock(), 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            delay = self.next - now
            self.next = max(now, self.next) + self.gap
        if delay > 0:
            time.sleep(delay)


LIMITS = {KALSHI: Limiter(12)}


def get(base: str, path: str, params: dict | list | None = None) -> Any:
    url = base + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-https URL {url}")
    for attempt in range(6):
        LIMITS[base].wait()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "research", "Accept": "application/json"})  # noqa: S310 -- https only, checked above
            with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 -- https only, checked above
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {}
            if e.code not in (429, 500, 502, 503, 504):
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(2 ** attempt)
    raise RuntimeError(f"giving up on {url}")


def ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def kalshi_markets(out: Path, series: str) -> list[dict]:
    """Every market of a series: the historical archive plus the live API's settled/open ones."""
    path = out / "kalshi" / f"{series}.json"
    if path.exists():
        return json.loads(path.read_text())
    seen: dict[str, dict] = {}
    for base_path, params in (("/historical/markets", {}), ("/markets", {"status": "settled"}),
                              ("/markets", {"status": "closed"}), ("/markets", {"status": "open"})):
        cursor = None
        while True:
            page = get(KALSHI, base_path, {"series_ticker": series, "limit": 1000, **params,
                                           **({"cursor": cursor} if cursor else {})})
            for m in page.get("markets") or []:
                m["_historical"] = base_path.startswith("/historical")
                seen.setdefault(m["ticker"], m)
            cursor = page.get("cursor")
            if not cursor:
                break
    data = list(seen.values())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return data


def dollars(d: dict, key: str) -> float | None:
    v = (d or {}).get(f"{key}_dollars", (d or {}).get(key))
    return None if v in (None, "") else float(v)
