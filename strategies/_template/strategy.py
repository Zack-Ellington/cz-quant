"""Run the strategy: detector.py and sizing.py on czquant's shared basket engine.

Usage
  uv run python strategy.py --preset paper --event KXEXAMPLE-26DEC31
  uv run python strategy.py --preset dry-run ...   # live pool, orders built and recorded, none sent
  uv run python strategy.py --preset live ...      # real orders: a live pool and keys required

Modes: paper (a paper pool, fills against Kalshi's public books), dry-run (a live pool,
nothing sent) and live. The pool named by CZQUANT_PORTFOLIO must have the matching mode.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import Any

from czquant import Store
from czquant.basket import BasketEngine, Book, EngineConfig
from czquant.kalshi import Kalshi
from czquant.live import KalshiLive
from czquant.paper import Paper

import detector
import sizing

HERE = os.path.dirname(os.path.abspath(__file__))
PRESETS = ("paper", "dry-run", "live")
log = logging.getLogger("strategy")


@dataclass
class Config(EngineConfig):
    """Engine settings plus this strategy's own. Every field is a --flag."""
    events: list = field(default_factory=list)  # event tickers you have checked are exhaustive
    latency: float = 0.30  # paper: seconds between decision and fill


class Engine(BasketEngine):
    """The hooks: detector and sizer are passed in; override `repair` for another policy."""
    strategy = "strategy-template"


class RestBooks:
    """Polled Kalshi books: each scan reads every leg, so `lag` is None (not a stream)."""

    def __init__(self, client: Kalshi):
        self.client = client

    def snapshot(self, tickers: list[str]) -> dict[str, Book]:
        return {t: Book.from_kalshi(self.client.book(t)) for t in tickers}

    def lag(self) -> float | None:
        return None


def discover(client: Kalshi, events: list[str]) -> dict[str, dict]:
    """Universe: each listed event's active markets, days to payout and fee multiplier."""
    out = {}
    for ticker in events:
        ev = client.get(f"/events/{ticker}", {"with_nested_markets": "true"}).get("event", {})
        markets = [m for m in ev.get("markets") or [] if m.get("status") == "active"]
        expiry = max((m.get("expected_expiration_time") or m.get("close_time") or "" for m in markets), default="")
        if not markets or not expiry:
            log.warning("skipping %s: no active markets or payout date", ticker)
            continue
        days = (datetime.fromisoformat(expiry.replace("Z", "+00:00")).timestamp() - time.time()) / 86400
        series = client.get(f"/series/{ev.get('series_ticker')}").get("series", {})
        out[ticker] = {"tickers": [m["ticker"] for m in markets], "days": max(days, 1 / 24),
                       "fee_mult": float(series.get("fee_multiplier", 1))}
    return out


def build(cfg: Config, store: Store, pool: str, adapter: Any, books: Any, universe: dict, **kw: Any) -> Engine:
    return Engine(cfg, store, pool, adapter, books, universe, detector.detect, sizing.size, **kw)


def load_config(preset: str, overrides: dict | None = None) -> Config:
    with open(os.path.join(HERE, "presets", preset + ".json"), encoding="utf-8") as f:
        return Config(**{**json.load(f), **(overrides or {})})


def parser(defaults: Config) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--preset", choices=PRESETS, default="paper")
    p.add_argument("--duration", type=float, default=None, help="minutes to run, then stop")
    p.add_argument("--event", dest="events", action="append", default=None, help="event to trade (repeatable)")
    p.add_argument("--hold-trade", dest="hold_trades", action="append", default=None,
                   help="trade ID whose one-sided legs are kept, never sold back (repeatable)")
    for f in fields(defaults):
        if f.name in ("events", "hold_trades"):
            continue
        value = getattr(defaults, f.name)
        flag = "--" + f.name.replace("_", "-")
        if isinstance(value, bool):
            p.add_argument(flag, dest=f.name, action=argparse.BooleanOptionalAction, default=value)
        else:
            kind = type(value) if value is not None else float
            p.add_argument(flag, dest=f.name, default=value,
                           type=(lambda v, k=kind: None if v == "none" else k(v)), help=f"(default {value})")
    return p


def main(argv: list[str] | None = None) -> None:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--preset", choices=PRESETS, default="paper")
    preset = pre.parse_known_args(argv)[0].preset
    defaults = load_config(preset)
    args = vars(parser(defaults).parse_args(argv))
    duration = args.pop("duration")
    args.pop("preset")
    args = {k: v for k, v in args.items() if v is not None or k in ("min_apr", "max_apr", "survival_table", "kill_file")}
    cfg = Config(**{**vars(defaults), **args})
    pool = os.environ.get("CZQUANT_PORTFOLIO")
    if not pool:
        raise SystemExit("Set CZQUANT_PORTFOLIO to an explicitly created cash pool")
    public = Kalshi(authenticated=False)
    adapter = KalshiLive(Kalshi(authenticated=True), dry_run=cfg.dry_run) if cfg.live else Paper(public, latency=cfg.latency)
    universe = discover(public, cfg.events)
    if not universe:
        raise SystemExit("no tradable events: pass --event for each exhaustive event to trade")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=HERE, text=True).strip()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    engine = build(cfg, Store(), pool, adapter, RestBooks(public), universe, revision=revision)
    log.info("run %s on %s (%s, %s) at %s", engine.run_id, pool, "live" if cfg.live else "paper",
             "dry run" if cfg.dry_run else "sending", revision)
    engine.run(None if duration is None else duration * 60)


if __name__ == "__main__":
    main()
