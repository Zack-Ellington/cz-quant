#!/usr/bin/env bash
# Install or roll back the market monitor on the VM. Touches only market-monitor.service.
#
#   install.sh <sha>        check out <sha> (a pushed commit), install, test, switch, (re)start
#   install.sh --rollback   point back to the previous checkout and restart
#   install.sh --status
set -euo pipefail
exec </dev/null
APP=$HOME/market-monitor
LINK=$APP/cz-quant
UNIT=market-monitor.service
UNITS_DIR=$HOME/.config/systemd/user
export PATH=$HOME/.local/bin:$PATH
die() { echo "STOP: $*" >&2; exit 1; }
mkdir -p "$APP/checkouts" "$APP/logs" "$APP/runs" "$UNITS_DIR"
previous() { tail -1 "$APP/deploys.log" 2>/dev/null | sed -E 's/.*\(was (.*)\)$/\1/'; }

switch_to() {  # <checkout dir>
  local new=$1 prev
  prev=$(readlink "$LINK" 2>/dev/null || true)
  ln -sfn "$new" "$LINK.tmp" && mv -T "$LINK.tmp" "$LINK"
  install -m 644 "$new/deploy/market-monitor/$UNIT" "$UNITS_DIR/$UNIT"
  systemctl --user daemon-reload
  systemctl --user enable "$UNIT" >/dev/null
  systemctl --user restart "$UNIT"
  echo "$(date -u +%FT%TZ) ${new##*/} (was ${prev##*/})" >> "$APP/deploys.log"
  echo "== $UNIT running ${new##*/}"
}

case ${1:-} in
  --status)
    readlink "$LINK" || true
    systemctl --user status "$UNIT" --no-pager | head -8 || true
    tail -3 "$APP/logs/market-monitor.log" || true
    du -sh "$APP/captures/" || true
    exit 0 ;;
  --rollback)
    prev=$(previous)
    [[ -n $prev && -d $APP/checkouts/$prev ]] || die "no previous checkout recorded"
    switch_to "$APP/checkouts/$prev"
    exit 0 ;;
  ""|-*) die "usage: install.sh <sha> | --rollback | --status" ;;
esac

SHA=$1
[[ $SHA =~ ^[0-9a-f]{40}$ ]] || die "give the full commit SHA"
[[ -d $APP/captures ]] || die "create $APP/captures first (a directory, or a link to the data disk)"
[[ -r $APP/kalshi.env ]] || die "$APP/kalshi.env is missing"
DIR=$APP/checkouts/$SHA
[[ -d $DIR ]] || git clone -q https://github.com/Zack-Ellington/cz-quant.git "$DIR"
cd "$DIR"
[[ -z $(git status --porcelain) ]] || die "$DIR has uncommitted changes; left as they are"
git fetch -q origin
git switch -q --detach "$SHA"
[[ -n $(git branch -r --contains "$SHA") ]] || die "$SHA is on no branch of origin"

echo "== install and test $SHA"
cd packages/czquant
uv sync --locked -q
uv run --locked pytest -q
[[ -z $(git status --porcelain) ]] || die "install or tests changed tracked files"
[[ $(loginctl show-user "$USER" -p Linger --value) == yes ]] || echo "WARNING: linger is off; the recording stops at logout"
switch_to "$DIR"
