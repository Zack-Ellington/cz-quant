#!/usr/bin/env bash
# Runs on the cloud VM, from a clean clone of the repo at the commit to deploy:
#   <run dir>/checkouts/<sha>/deploy/sum-unwind/remote-setup.sh --run paper|live [options]
# deploy.sh on the PC makes that clone over ssh and starts this script; see README.md.
#
# Two runs, each in its own directory with its own checkout (AGENTS.md "Cloud VMs"):
#   paper  ~/sum-unwind-paper/{checkouts/<sha>, cz-quant -> checkouts/<sha>, runs, exports}
#          ledger ~/sum-unwind-paper/runs (pool kalshi-sum-check-unwind-v3)
#   live   ~/sum-unwind/{checkouts/<sha>, cz-quant -> checkouts/<sha>, live.env}
#          ledger ~/runs (pool live-sum-check-kalshi, shared with the VM's other live pools)
# The new checkout is installed and tested before the symlink moves, so a failed deploy
# leaves the run on its old commit.
#
# Options:
#   --run paper|live            which run to deploy (default paper)
#   --retire-bundle-checkout    move a pre-git checkout directory at <run dir>/cz-quant aside
#   --move-paper-runs           paper, once: move ~/sum-unwind/{runs,exports} to ~/sum-unwind-paper
set -euo pipefail
exec </dev/null

RUN=paper; RETIRE_BUNDLE=0; MOVE_PAPER_RUNS=0
while [[ $# -gt 0 ]]; do
  case $1 in
    --run) RUN=${2:-}; shift 2 ;;
    --run=*) RUN=${1#--run=}; shift ;;
    --retire-bundle-checkout) RETIRE_BUNDLE=1; shift ;;
    --move-paper-runs) MOVE_PAPER_RUNS=1; shift ;;
    *) echo "unknown option: $1" >&2; exit 64 ;;
  esac
done

KIT=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
CHECKOUT=$(cd "$KIT/../.." && pwd -P)
STRAT_REL=strategies/kalshi-sum-check-unwind
UNITS_DIR=$HOME/.config/systemd/user
die() { echo "STOP: $*" >&2; exit 1; }

case $RUN in
  paper)
    APP=$HOME/sum-unwind-paper
    RUNS=$APP/runs
    UNITS=(sum-unwind.service sum-unwind-export.service sum-unwind-export.timer
      sum-unwind-settle.service sum-unwind-settle.timer sum-unwind-survival.service sum-unwind-survival.timer)
    TIMERS=(sum-unwind-export.timer sum-unwind-settle.timer sum-unwind-survival.timer)
    SERVICES=(sum-unwind.service) ;;
  live)
    APP=$HOME/sum-unwind
    RUNS=$HOME/runs
    UNITS=(sum-live.service sum-live-monitor.service)
    TIMERS=()
    SERVICES=(sum-live.service sum-live-monitor.service) ;;
  *) die "--run must be paper or live, not '$RUN'" ;;
esac
LINK=$APP/cz-quant

case $CHECKOUT in "$APP/checkouts/"*) ;; *) die "a $RUN deploy runs from a clone under $APP/checkouts/, not $CHECKOUT" ;; esac
mkdir -p "$UNITS_DIR"

echo "== $RUN: commit"
cd "$CHECKOUT"
[[ -z $(git status --porcelain) ]] || { git status --short; die "$CHECKOUT has uncommitted changes; left as they are"; }
SHA=$(git rev-parse HEAD)
[[ $(basename "$CHECKOUT") == "$SHA" ]] || die "checkout directory is not named after HEAD ($SHA)"
[[ -n $(git branch -r --contains "$SHA") ]] || die "$SHA is on no branch of origin; deploy only pushed commits"
git log -1 --format='  %H %cs %s'

echo "== user services on this VM"
systemctl --user list-units 'czq-*' 'sum-*' --type=service --state=running --no-legend 2>/dev/null || true

# Which of this run's services were running, so only those are restarted.
WAS_ACTIVE=()
for u in "${SERVICES[@]}"; do systemctl --user is-active --quiet "$u" && WAS_ACTIVE+=("$u"); done

if [[ $RUN == live ]]; then
  # Never change the code under a running live service: the operator stops it first.
  [[ ${#WAS_ACTIVE[@]} -eq 0 ]] || die "${WAS_ACTIVE[*]} running; stop them first (operator's call), then deploy"
  [[ -f $APP/live.env ]] || die "$APP/live.env is missing (SUM_LIVE_BANKROLL, SUM_LIVE_ARGS); copy it with deploy.sh --secret"
  [[ $(stat -c %a "$APP/live.env") == 600 ]] || die "$APP/live.env must be mode 600"
  grep -qE '^SUM_LIVE_BANKROLL=[0-9.]+$' "$APP/live.env" || die "$APP/live.env sets no SUM_LIVE_BANKROLL"
  [[ -f $RUNS/accounting.sqlite3 ]] || die "live ledger $RUNS/accounting.sqlite3 not found"
fi

if [[ $RUN == paper ]]; then
  echo "== paper run directory"
  OLD=$HOME/sum-unwind
  if [[ ! -d $RUNS && -d $OLD/runs ]]; then
    [[ $MOVE_PAPER_RUNS == 1 ]] || die "the paper ledger is still in $OLD/runs. Rerun with --move-paper-runs to move it (and $OLD/exports) to $APP."
    systemctl --user stop "${TIMERS[@]}" sum-unwind.service 2>/dev/null || true
    mkdir -p "$APP"
    mv "$OLD/runs" "$RUNS" && echo "  moved $OLD/runs -> $RUNS"
    if [[ -d $OLD/exports ]]; then mv "$OLD/exports" "$APP/exports" && echo "  moved $OLD/exports -> $APP/exports"; fi
  else
    echo "  $RUNS"
  fi
  mkdir -p "$RUNS/logs" "$APP/exports"
fi

echo "== old checkout"
if [[ -e $LINK && ! -L $LINK ]]; then
  # The pre-git layout: a directory unpacked from a bundle plus uncommitted files.
  if [[ $RETIRE_BUNDLE == 1 ]]; then
    OLD_CHECKOUT=$APP/cz-quant.bundle-$(date -u +%Y%m%dT%H%M%SZ)
    mv "$LINK" "$OLD_CHECKOUT"
    echo "  moved the bundle checkout to $OLD_CHECKOUT (kept; delete it by hand once this deploy is good)"
  else
    die "$LINK is a directory from the old bundle deploy. Rerun with --retire-bundle-checkout to move it aside (it is kept, not deleted)."
  fi
elif [[ -L $LINK ]]; then
  echo "  current: $(readlink "$LINK")"
else
  echo "  none"
fi

echo "== uv"
export PATH=$HOME/.local/bin:$PATH
if ! command -v uv >/dev/null; then
  # Official installer; pin a version with UV_VERSION=0.x.y if needed.
  url=https://astral.sh/uv/install.sh
  [[ -n ${UV_VERSION:-} ]] && url=https://astral.sh/uv/$UV_VERSION/install.sh
  curl -LsSf "$url" | env UV_NO_MODIFY_PATH=1 sh
fi
uv --version

echo "== install and test $SHA"
cd "$CHECKOUT/$STRAT_REL"
uv sync --locked -q
uv run --locked pytest -q
[[ -z $(git -C "$CHECKOUT" status --porcelain) ]] || { git -C "$CHECKOUT" status --short; die "install or tests changed tracked files"; }

if [[ $RUN == paper ]]; then
  echo "== paper pool"
  export STRATEGY_RUNS_DIR=$RUNS
  if .venv/bin/python -c "import sys; from czquant import Store; sys.exit(0 if any(p['id']=='kalshi-sum-check-unwind-v3' for p in Store().pools()) else 1)"; then
    echo "  kalshi-sum-check-unwind-v3 exists"
  else
    .venv/bin/czquant pool kalshi-sum-check-unwind-v3 --venue kalshi --cash 1000 --label "paper sum check unwind, websocket, cloud"
  fi
fi

echo "== switch to $SHA"
PREV=$(readlink "$LINK" 2>/dev/null || true)
ln -sfn "$CHECKOUT" "$LINK.tmp" && mv -T "$LINK.tmp" "$LINK"
mkdir -p "$APP"
echo "$(date -u +%FT%TZ) $RUN $SHA (was ${PREV##*/})" >> "$APP/deploys.log"
echo "  $LINK -> $CHECKOUT"

echo "== units"
for u in "${UNITS[@]}"; do install -m 644 "$KIT/$u" "$UNITS_DIR/$u"; done
systemctl --user daemon-reload

echo "== services survive logout and reboot"
if [[ $(loginctl show-user "$USER" -p Linger --value 2>/dev/null) != yes ]]; then
  sudo -n loginctl enable-linger "$USER" && echo "  linger enabled" || echo "  WARNING: could not enable linger; services stop at logout"
else echo "  linger already on"; fi

if [[ $RUN == paper ]]; then
  systemctl --user enable --now "${TIMERS[@]}"
  if [[ ${#WAS_ACTIVE[@]} -gt 0 ]]; then
    if "$KIT/run.sh" --check-key; then
      systemctl --user restart sum-unwind.service
      echo "== sum-unwind restarted on $SHA"
    else
      systemctl --user stop sum-unwind.service 2>/dev/null || true
      echo "== sum-unwind NOT restarted: no Kalshi key found (see run.sh)"
    fi
  else
    echo "== sum-unwind was not running and is left stopped; start it with: systemctl --user start sum-unwind"
  fi
else
  echo "== live units installed, not started (operator's step):"
  echo "   systemctl --user start sum-live-monitor sum-live"
fi

echo "== old checkouts"
# Keep the one in use and the one before it (for rollback); delete older clean ones.
for d in "$APP"/checkouts/*/; do
  d=${d%/}
  [[ $d == "$CHECKOUT" || $d == "$PREV" ]] && continue
  if [[ -z $(git -C "$d" status --porcelain 2>/dev/null) ]] && git -C "$d" rev-parse -q --verify HEAD >/dev/null 2>&1; then
    rm -rf "$d" && echo "  removed ${d##*/}"
  else
    echo "  WARNING: ${d##*/} has uncommitted changes or is broken; left as it is"
  fi
done
echo "== done: $RUN at $SHA"
