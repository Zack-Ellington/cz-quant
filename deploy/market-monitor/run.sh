#!/usr/bin/env bash
# Kalshi market monitor on the cloud VM: `czquant monitor market --record`. Places no orders.
# Started by market-monitor.service through ~/market-monitor/cz-quant -> checkouts/<sha>.
# Each start records one session in $CAPTURE_ROOT/<UTC start>/ and ends at the next UTC
# midnight, so a day can be verified and replayed on its own. systemd then starts the next.
# Records every book change (--tick-ms 0). Extra arguments go to czquant and win over these.
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)
APP=$(cd "$REPO/../.." && pwd -P)          # ~/market-monitor
export CAPTURE_ROOT=${CAPTURE_ROOT:-$APP/captures}
export STRATEGY_RUNS_DIR=${STRATEGY_RUNS_DIR:-$APP/runs}   # rate limiter state only, no ledger
KEEP_DAYS=${KEEP_DAYS:-30}
MIN_FREE_GB=${MIN_FREE_GB:-20}             # the recording stops below 5 GB
MAX_BYTES=${MAX_BYTES:-300000000000}       # raw payload per session; a day is about 90 GB
refuse() { echo "$(date -u +%FT%TZ) $*; not starting" >&2; exit 78; }

if [[ -r $APP/kalshi.env ]]; then
  set -a
  # shellcheck disable=SC1090,SC1091
  source <(grep -E '^(export[[:space:]]+)?KALSHI_[A-Z0-9_]+=' "$APP/kalshi.env")
  set +a
fi
[[ -n ${KALSHI_API_KEY_ID:-} && -r ${KALSHI_PRIVATE_KEY_PATH:-} ]] || refuse "no Kalshi key in $APP/kalshi.env"

# Run only committed, pushed code, and record which commit ran (AGENTS.md "Cloud VMs").
[[ -z $(git -C "$REPO" status --porcelain) ]] || refuse "$REPO has uncommitted changes"
SHA=$(git -C "$REPO" rev-parse HEAD)
[[ -n $(git -C "$REPO" branch -r --contains "$SHA") ]] || refuse "$SHA is on no branch of origin"
[[ -d $CAPTURE_ROOT ]] || refuse "$CAPTURE_ROOT is missing (data disk not mounted?)"
mkdir -p "$STRATEGY_RUNS_DIR"

# Retention: whole sessions, oldest first. Only this kit's own session directories match.
free_gb() { df --output=avail -B1000000000 "$CAPTURE_ROOT" | tail -1 | tr -d ' '; }
cutoff=$(date -u -d "-$KEEP_DAYS days" +%Y%m%dT%H%M%SZ)
for d in "$CAPTURE_ROOT"/20??????T??????Z; do
  [[ -d $d ]] || continue
  if [[ ${d##*/} < $cutoff ]] || (( $(free_gb) < MIN_FREE_GB )); then
    echo "$(date -u +%FT%TZ) retention: removing $d"
    rm -rf -- "$d"
  fi
done

START=$(date -u +%Y%m%dT%H%M%SZ)
STOP=$(date -u -d "tomorrow 00:00" +%FT%TZ)
echo "$START $SHA $*" >> "$APP/commits.log"
echo "$(date -u +%FT%TZ) recording $CAPTURE_ROOT/$START until $STOP at commit $SHA"
cd "$REPO/packages/czquant"
exec .venv/bin/czquant monitor market --record "$CAPTURE_ROOT/$START" --stop "$STOP" --tick-ms 0 \
  --chunk-seconds 300 --min-free-bytes 5000000000 --max-bytes "$MAX_BYTES" "$@"
