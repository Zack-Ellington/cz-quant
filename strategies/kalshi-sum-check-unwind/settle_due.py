"""Book finished paper baskets: run one Kalshi market monitor pass, only when one is due.

The trader leaves settlement to `czquant monitor market`. That pass also snapshots every
pool (about 1 MB here), so running it blindly every few minutes would bloat the ledger.
This asks Kalshi for the status of every held market first, in batches, and runs the pass
only if one is final. Nothing is written otherwise. Run from a timer.
"""

import logging
import os

from czquant.accounting import replay
from czquant.kalshi import Kalshi
from czquant.monitor import market_pass
from czquant.store import Store

log = logging.getLogger("settle_due")
FINAL = ("finalized", "settled")


def held(store) -> set[str]:
    pools = [p["id"] for p in store.pools("kalshi") if p["mode"] == "paper"]
    return {lot["market"] for pool in pools
            for lot in replay(store.events(pool, kinds=("transaction", "correction"))).lots.values()}


def due(api, tickers: set[str], batch: int = 50) -> set[str]:
    """Held markets that are final, plus any the listing omits (the pass reads those singly)."""
    ordered, found = sorted(tickers), {}
    for i in range(0, len(ordered), batch):
        chunk = ordered[i:i + batch]
        rows = api.get("/markets", {"tickers": ",".join(chunk), "limit": len(chunk)}).get("markets", [])
        found.update({m["ticker"]: m.get("status") for m in rows})
    return {t for t in ordered if t not in found or found[t] in FINAL}


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    store, api = Store(os.environ["STRATEGY_RUNS_DIR"]), Kalshi(authenticated=False)
    try:
        tickers = held(store)
        ready = due(api, tickers)
        if not ready:
            log.info("%d held markets, none final", len(tickers))
            return 0
        status = market_pass(store, api)
        left = held(store)
        log.info("%d final, %d settled, errors %s", len(ready), len(tickers - left), status["errors"])
        return 1 if status["errors"] else 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
