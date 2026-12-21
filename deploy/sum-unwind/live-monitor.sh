#!/usr/bin/env bash
# Books live Kalshi fills, cash and settlements in ~/runs (czquant monitor account).
# Started by sum-live-monitor.service, which remote-setup.sh never installs or starts.
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
set -a
source <(grep -E '^(export[[:space:]]+)?KALSHI_[A-Z0-9_]+=' "$HOME/cz-quant/strategies/cross-market-polymarket/.env")
set +a
export STRATEGY_RUNS_DIR=$HOME/runs
cd "$REPO/strategies/kalshi-sum-check-unwind"
exec .venv/bin/czquant monitor account --interval 30
