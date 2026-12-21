#!/usr/bin/env bash
# Runs on the cloud VM, from a clean clone of the repo at the commit to deploy:
#   ~/sum-unwind/checkouts/<sha>/deploy/sum-unwind/remote-setup.sh [--retire-bundle-checkout]
# deploy.sh on the PC makes that clone over ssh and starts this script; see README.md.
#
# Layout (one directory per run, AGENTS.md "Cloud VMs"):
#   ~/sum-unwind/checkouts/<sha>   one clean clone per deployed commit, with its own venv
#   ~/sum-unwind/cz-quant          symlink to the checkout in use; units run through it
#   ~/sum-unwind/runs              ledger, logs, deploys.log, commit.txt (never in git)
#   ~/sum-unwind/exports           ledger exports waiting for the PC
# The new checkout is installed and tested before the symlink moves, so a failed deploy
# leaves the running service on the old commit.
set -euo pipefail
exec </dev/null

RETIRE_BUNDLE=0
for a in "$@"; do
  case $a in
    --retire-bundle-checkout) RETIRE_BUNDLE=1 ;;
    *) echo "unknown option: $a" >&2; exit 64 ;;
  esac
done

KIT=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
CHECKOUT=$(cd "$KIT/../.." && pwd -P)
APP=$HOME/sum-unwind
LINK=$APP/cz-quant
RUNS=$APP/runs
STRAT_REL=strategies/kalshi-sum-check-unwind
UNITS_DIR=$HOME/.config/systemd/user
# Paper units installed and enabled by this script. The live units in this folder
# (sum-live*.service) are never installed or started here: that step is the operator's.
PAPER_UNITS=(sum-unwind.service sum-unwind-export.service sum-unwind-export.timer
  sum-unwind-settle.service sum-unwind-settle.timer sum-unwind-survival.service sum-unwind-survival.timer)
TIMERS=(sum-unwind-export.timer sum-unwind-settle.timer sum-unwind-survival.timer)
die() { echo "STOP: $*" >&2; exit 1; }

case $CHECKOUT in "$APP/checkouts/"*) ;; *) die "run this from a clone under $APP/checkouts/, not $CHECKOUT" ;; esac
mkdir -p "$RUNS/logs" "$APP/exports" "$UNITS_DIR"

echo "== commit"
cd "$CHECKOUT"
[[ -z $(git status --porcelain) ]] || { git status --short; die "$CHECKOUT has uncommitted changes; left as they are"; }
SHA=$(git rev-parse HEAD)
[[ $(basename "$CHECKOUT") == "$SHA" ]] || die "checkout directory is not named after HEAD ($SHA)"
[[ -n $(git branch -r --contains "$SHA") ]] || die "$SHA is on no branch of origin; deploy only pushed commits"
git log -1 --format='  %H %cs %s'

echo "== other user services on this VM (left as they are)"
systemctl --user list-units 'czq-*' 'sum-*' --type=service --state=running --no-legend 2>/dev/null || true

# sum-live and sum-live-monitor run from the same checkout. Moving it would change the code
# under a live service, which only the operator may do; stop here and say so.
for u in sum-live.service sum-live-monitor.service; do
  if systemctl --user is-active --quiet "$u"; then
    die "$u is running from $LINK; moving the checkout would change its code. Stop it first (operator's call)."
  fi
done

echo "== old checkout"
if [[ -e $LINK && ! -L $LINK ]]; then
  # The pre-git layout: a directory unpacked from a bundle plus uncommitted files.
  if [[ $RETIRE_BUNDLE == 1 ]]; then
    systemctl --user stop sum-unwind.service 2>/dev/null || true
    OLD=$APP/cz-quant.bundle-$(date -u +%Y%m%dT%H%M%SZ)
    mv "$LINK" "$OLD"
    echo "  moved the bundle checkout to $OLD (kept; delete it by hand once this deploy is good)"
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

echo "== paper pool"
export STRATEGY_RUNS_DIR=$RUNS
if .venv/bin/python -c "import sys; from czquant import Store; sys.exit(0 if any(p['id']=='kalshi-sum-check-unwind-v2' for p in Store().pools()) else 1)"; then
  echo "  kalshi-sum-check-unwind-v2 exists"
else
  .venv/bin/czquant pool kalshi-sum-check-unwind-v2 --venue kalshi --cash 1000 --label "paper sum check unwind, websocket, cloud"
fi

echo "== switch to $SHA"
PREV=$(readlink "$LINK" 2>/dev/null || true)
ln -sfn "$CHECKOUT" "$LINK.tmp" && mv -T "$LINK.tmp" "$LINK"
echo "$(date -u +%FT%TZ) $SHA (was ${PREV##*/})" >> "$RUNS/deploys.log"
echo "  $LINK -> $CHECKOUT"

echo "== units"
for u in "${PAPER_UNITS[@]}"; do install -m 644 "$KIT/$u" "$UNITS_DIR/$u"; done
systemctl --user daemon-reload

echo "== services survive logout and reboot"
if [[ $(loginctl show-user "$USER" -p Linger --value 2>/dev/null) != yes ]]; then
  sudo -n loginctl enable-linger "$USER" && echo "  linger enabled" || echo "  WARNING: could not enable linger; services stop at logout"
else echo "  linger already on"; fi

systemctl --user enable --now "${TIMERS[@]}"
if "$KIT/run.sh" --check-key; then
  systemctl --user enable sum-unwind.service
  systemctl --user restart sum-unwind.service
  echo "== sum-unwind restarted on $SHA"
else
  systemctl --user disable --now sum-unwind.service 2>/dev/null || true
  echo "== sum-unwind NOT started: no Kalshi key found (see run.sh)"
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
echo "== done: $SHA"
