#!/usr/bin/env bash
# Kalshi sum check with unwind on the cloud VM, streamed order books.
# Paper by default. With --live (sum-live.service only) it sends real orders to the pool
# named by CZQUANT_PORTFOLIO; that unit and its arguments are the operator's.
# Started by sum-unwind.service through ~/sum-unwind-paper/cz-quant (paper) and by
# sum-live.service through ~/sum-unwind/cz-quant (live), each its own deployed checkout.
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)
# The checkout is <run dir>/checkouts/<sha>: ~/sum-unwind-paper for paper, ~/sum-unwind for live.
APP=$(cd "$REPO/../.." && pwd -P)
STRAT=$REPO/strategies/kalshi-sum-check-unwind
export STRATEGY_RUNS_DIR=${STRATEGY_RUNS_DIR:-$APP/runs}
export CZQUANT_PORTFOLIO=${CZQUANT_PORTFOLIO:-kalshi-sum-check-unwind-v3}

# The orderbook websocket needs a Kalshi key: KALSHI_API_KEY_ID plus KALSHI_PRIVATE_KEY_PATH.
# Taken from $APP/kalshi.env if present, otherwise only the KALSHI_* lines of the VM's
# existing cross-market .env (its key paths already point at ~/keys on this VM).
load_key() {
  local f
  for f in "$APP/kalshi.env" "$HOME/cz-quant/strategies/cross-market-polymarket/.env"; do
    if [[ -r $f ]]; then
      set -a
      # shellcheck disable=SC1090
      source <(grep -E '^(export[[:space:]]+)?KALSHI_[A-Z0-9_]+=' "$f")
      set +a
    fi
    [[ -n ${KALSHI_API_KEY_ID:-} ]] && return 0
  done
  return 1
}
load_key || true
cd "$STRAT"
if [[ ${1:-} == --check-key ]]; then
  exec .venv/bin/python -c 'import sys; from kalshi_client import load_credentials
k, p = load_credentials(); print("  key found" if p else "  no usable key"); sys.exit(0 if p else 1)'
fi

# Run only committed, pushed code, and record which commit ran (AGENTS.md "Cloud VMs").
# Exit 2 stops systemd from restarting (RestartPreventExitStatus=2).
if [[ -n $(git -C "$REPO" status --porcelain) ]]; then
  echo "$(date -u +%FT%TZ) $REPO has uncommitted changes; not starting" >&2
  git -C "$REPO" status --short >&2
  exit 2
fi
SHA=$(git -C "$REPO" rev-parse HEAD)
if [[ -z $(git -C "$REPO" branch -r --contains "$SHA") ]]; then
  echo "$(date -u +%FT%TZ) $SHA is on no branch of origin; not starting" >&2
  exit 2
fi
mkdir -p "$STRATEGY_RUNS_DIR"
echo "$SHA" > "$STRATEGY_RUNS_DIR/commit.txt"
echo "$(date -u +%FT%TZ) $SHA $CZQUANT_PORTFOLIO $*" >> "$STRATEGY_RUNS_DIR/commits.log"
echo "$(date -u +%FT%TZ) starting $CZQUANT_PORTFOLIO at commit $SHA"

if ! .venv/bin/python -c 'import sys; from kalshi_client import load_credentials; sys.exit(0 if load_credentials()[1] else 1)'; then
  echo "$(date -u +%FT%TZ) no Kalshi key for the websocket; not starting" >&2
  exit 2
fi
# --latency 0.02: a Kalshi request from this VM takes 21 ms there and back (signed and public
# reads, 2026-12-18), so an order reaches the matching engine about 10-20 ms after it leaves.
# (The earlier 0.2 came from Polymarket US order answers.)
# --confirm 0: re-check on the current books instead of waiting ~20 ms for the next message;
# most gaps that close do so within 50 ms of being seen.
# Entry gates (2026-12-19): a gap must be 50 ms old before ordering (new gaps lasted
# another 150 ms 32% of the time, 50 ms-old ones 83%); the stream must be under 0.5 s
# behind; and with the nightly survival table each series must pay after expected
# misses (missed baskets lost 2.4% of their capital on average, Dec 16-19).
exec .venv/bin/python unwind.py --preset low --feed ws --latency 0.02 --confirm 0 \
  --min-gap-age 0.05 --max-feed-lag 0.5 --survival-table "$STRATEGY_RUNS_DIR/survival.json" --miss-loss-frac 0.024 "$@"
