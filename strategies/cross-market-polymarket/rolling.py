"""Run one experiment continuously on a recurring up/down series, one window at a time.

Each window pairs the open Kalshi market of kalshi_series (e.g. KXBTC15M) with the
Polymarket US market of polymarket_series (e.g. btc-updown-15m) for the same window.
A pair is used only when both venues name the same index, window and starting price,
so Kalshi YES and Polymarket US YES both pay on "up". The engine runs until
stop_before_seconds before the window closes; the next window starts a new run on
the same pools. Lots from closed windows stay in the pools until the monitors book
their payout, and count against the capital caps until then.

Config (JSON or YAML): id, portfolio ID, mode, parameters, and
rolling {kalshi_series, polymarket_series, index, stop_before_seconds}.
"""
from __future__ import annotations

import argparse
import logging
import os
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from czquant import Broker, Store
from czquant.config import load_config
from czquant.kalshi import Kalshi
from czquant.polymarket_us import PolymarketUS
from trader import Config, Engine

from experiments import Experiment, SelectedPair, resolve_portfolio

log = logging.getLogger("cross_market_polymarket.rolling")
MIN_RUN_SECONDS = 60


def when(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def window_pair(kalshi_market: dict[str, Any], us_market: dict[str, Any], spec: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """The pair for one window, or why the two markets are not the same question."""
    terms = us_market.get("assetPriceTerms") or {}
    opened, closes = when(kalshi_market["open_time"]), when(kalshi_market["close_time"])
    if kalshi_market.get("strike_type") != "greater_or_equal":
        return None, "kalshi_not_up_or_equal"
    if spec["index"] not in (kalshi_market.get("rules_primary") or "") + (kalshi_market.get("rules_secondary") or ""):
        return None, "kalshi_index_differs"
    if terms.get("marketType") != "ASSET_PRICE_MARKET_TYPE_UP_DOWN" or terms.get("indexSymbol") != spec["index"]:
        return None, "polymarket_index_differs"
    if when(terms["windowStart"]) != opened or when(terms["windowEnd"]) != closes:
        return None, "window_differs"
    if "greater than or equal" not in (us_market.get("description") or ""):
        return None, "polymarket_not_up_or_equal"
    target = (terms.get("priceToBeat") or {}).get("value")
    if target is None or kalshi_market.get("floor_strike") is None:
        return None, "start_price_pending"
    if Decimal(str(target)) != Decimal(str(kalshi_market["floor_strike"])):
        return None, "start_price_differs"
    if us_market.get("status") != "MARKET_STATUS_OPEN":
        return None, "polymarket_not_open"
    ticker, slug = kalshi_market["ticker"], us_market["slug"]
    return {"venue": "polymarket_us", "kalshi_event": kalshi_market["event_ticker"],
            "kalshi_series": spec["kalshi_series"], "polymarket_event": slug.removeprefix("cpc-"),
            "polymarket_market": slug, "resolves_at": closes.isoformat(),
            "outcomes": [{"kalshi": ticker, "kalshi_side": "YES", "polymarket": "PMUS:" + slug, "polymarket_side": "YES"},
                         {"kalshi": ticker, "kalshi_side": "NO", "polymarket": "PMUS:" + slug, "polymarket_side": "NO"}],
            "evidence": {"method": "rolling_up_down", "index": spec["index"], "start_price": str(target),
                         "window": [opened.isoformat(), closes.isoformat()],
                         "rules": "Both venues settle on the same index average, Up when the end value is at "
                                  "least the start value; the start prices were checked equal."}}, "ok"


def current_window(kalshi: Any, us: Any, spec: dict[str, Any], now: datetime) -> tuple[dict[str, Any] | None, str]:
    stop = spec.get("stop_before_seconds", 120)
    for event in kalshi.pages("/events", "events", series_ticker=spec["kalshi_series"], status="open",
                              with_nested_markets="true", limit=50):
        for market in event.get("markets", []):
            if not market.get("open_time") or not market.get("close_time"):
                continue
            opened, closes = when(market["open_time"]), when(market["close_time"])
            if opened <= now and (closes - now).total_seconds() > stop + MIN_RUN_SECONDS:
                if len(event["markets"]) != 1:
                    return None, "kalshi_event_not_binary"
                slug = f"cpc-{spec['polymarket_series']}-{opened:%Y-%m-%d-%H%M}z"
                try:
                    us_market = us.market_raw(slug)
                except Exception as exc:
                    log.debug("Polymarket US market %s unavailable", slug, exc_info=True)
                    return None, f"polymarket_market_unavailable:{type(exc).__name__}"
                return window_pair(market, us_market, spec)
    return None, "no_open_window"


def settling(store: Store, pools: dict[str, str], pair: dict[str, Any], spec: dict[str, Any]) -> tuple[str, ...]:
    """Held markets from this series' earlier windows. Anything else is left for the
    engine's inventory check to refuse."""
    current = {pair["outcomes"][0]["kalshi"], pair["outcomes"][0]["polymarket"]}
    prefixes = (spec["kalshi_series"] + "-", "PMUS:cpc-" + spec["polymarket_series"] + "-")
    held = {lot["market"] for venue, pid in pools.items()
            for lot in Broker(store, pid, venue=venue).state().lots.values()}
    return tuple(sorted(m for m in held if m not in current and m.startswith(prefixes)))


def remaining_minutes(closes: datetime, spec: dict[str, Any]) -> float:
    """Minutes left before the window's entry cutoff, from now."""
    return (closes.timestamp() - spec.get("stop_before_seconds", 120) - time.time()) / 60


def build(data: dict[str, Any], pair: dict[str, Any], closes: datetime, prior: tuple[str, ...],
          *, portfolio_id: str | None = None) -> Config:
    experiment = Experiment(id=data["id"], portfolio=data["portfolio"], mode=data["mode"], pair=SelectedPair.from_config(pair))
    minutes = remaining_minutes(closes, data["rolling"])
    return Config(experiment=experiment, portfolio_id=portfolio_id, **{**data.get("parameters", {}), "duration_minutes": minutes,
                                            "settling_markets": prior})


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", required=True)
    p.add_argument("--minutes", type=float, help="stop after this many minutes: the current window's run "
                   "ends on time and no new window starts")
    a = p.parse_args(argv)
    if not os.environ.get("STRATEGY_RUNS_DIR"):
        p.error("export STRATEGY_RUNS_DIR before starting")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    data = load_config(a.config)
    spec = data["rolling"]
    try:
        portfolio_id = data["portfolio"]
        data["portfolio"] = resolve_portfolio(portfolio_id, "polymarket_us", data["mode"])
    except (KeyError, ValueError) as exc:
        p.error(f"invalid portfolio: {exc}")
    kalshi, us = Kalshi(authenticated=False), PolymarketUS.from_env(authenticated=False)
    last_reason = None
    deadline = time.time() + a.minutes * 60 if a.minutes else None
    while True:
        if deadline is not None and time.time() >= deadline:
            log.info("Run length reached; stopping")
            return
        try:
            pair, reason = current_window(kalshi, us, spec, datetime.now(UTC))
        except Exception as exc:
            log.debug("Window discovery failed", exc_info=True)
            pair, reason = None, f"discovery_failed:{type(exc).__name__}"
        if pair is None:
            if reason != last_reason:
                log.info("Waiting for a tradable window: %s", reason)
                last_reason = reason
            time.sleep(5)
            continue
        last_reason = None
        closes = when(pair["resolves_at"])
        store = Store()
        try:
            prior = settling(store, data["portfolio"], pair, spec)
        finally:
            store.close()
        cfg = build(data, pair, closes, prior, portfolio_id=portfolio_id)
        log.info("Window %s / %s until %s (start %s); %d earlier market(s) awaiting payout",
                 pair["outcomes"][0]["kalshi"], pair["polymarket_market"], closes.isoformat(),
                 pair["evidence"]["start_price"], len(prior))
        try:
            engine = Engine(cfg)
            try:
                # The engine's deadline counts from run(); start-up can wait on the ledger lock.
                engine.cfg.duration_minutes = remaining_minutes(closes, spec)
                if deadline is not None:
                    engine.cfg.duration_minutes = min(engine.cfg.duration_minutes, (deadline - time.time()) / 60)
                if engine.cfg.duration_minutes > 0:
                    engine.run()
            finally:
                engine.store.close()
        except KeyboardInterrupt:
            return
        except Exception:
            log.exception("Window run failed")
            if data["mode"] == "live":
                raise  # A live failure needs an operator, not another window.
            time.sleep(30)
        if deadline is not None and time.time() >= deadline:
            log.info("Run length reached; stopping")
            return
        # Never start a second run on the same window.
        time.sleep(max(0.0, min(closes.timestamp() + 1, deadline or float("inf")) - time.time()))


if __name__ == "__main__":
    main()
