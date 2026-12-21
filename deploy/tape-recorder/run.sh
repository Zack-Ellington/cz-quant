#!/usr/bin/env bash
# Kalshi order-book tape recorder on the cloud VM. Read-only: places no orders.
# Started by tape-recorder.service through ~/tape-recorder/cz-quant -> checkouts/<sha>.
# Extra arguments go to record.py (e.g. --series KXFED --keep-days 60).
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)
APP=$(cd "$REPO/../.." && pwd -P)          # ~/tape-recorder
PROJ=$REPO/research/tape
export TAPE_ROOT=${TAPE_ROOT:-$APP/tape}

# The websocket needs a Kalshi key. Only KALSHI_* lines are read, from $APP/kalshi.env or
# else the VM's existing cross-market .env (same lookup as deploy/sum-unwind/run.sh).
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
cd "$PROJ"

# Run only committed, pushed code; record which commit ran. Exit 2 = do not restart.
if [[ -n $(git -C "$REPO" status --porcelain) ]]; then
  echo "$(date -u +%FT%TZ) $REPO has uncommitted changes; not starting" >&2; exit 2
fi
SHA=$(git -C "$REPO" rev-parse HEAD)
if [[ -z $(git -C "$REPO" branch -r --contains "$SHA") ]]; then
  echo "$(date -u +%FT%TZ) $SHA is on no branch of origin; not starting" >&2; exit 2
fi
mkdir -p "$TAPE_ROOT" "$APP/logs"
echo "$(date -u +%FT%TZ) $SHA $*" >> "$APP/commits.log"
echo "$(date -u +%FT%TZ) starting tape recorder at commit $SHA into $TAPE_ROOT"
if ! .venv/bin/python -c 'import _strategy_path, sys; from kalshi_client import load_credentials; sys.exit(0 if load_credentials()[1] else 1)'; then
  echo "$(date -u +%FT%TZ) no Kalshi key for the websocket; not starting" >&2; exit 2
fi
exec .venv/bin/python record.py --root "$TAPE_ROOT" "$@"
