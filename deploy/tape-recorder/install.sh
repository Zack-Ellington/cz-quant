#!/usr/bin/env bash
# Install or roll back the tape recorder on the VM. Touches only tape-recorder.service.
#
#   install:   install.sh <sha>     clone/check out <sha> (a pushed commit), install, test,
#                                   switch ~/tape-recorder/cz-quant to it, (re)start
#   rollback:  install.sh --rollback  point back to the previous checkout and restart
#   status:    install.sh --status
#
# Layout: ~/tape-recorder/{checkouts/<sha>, cz-quant -> checkouts/<sha>, tape/, logs/,
# deploys.log}. The tape itself is never touched by install or rollback.
set -euo pipefail
exec </dev/null
APP=$HOME/tape-recorder
LINK=$APP/cz-quant
UNIT=tape-recorder.service
REPO_URL=https://github.com/Zack-Ellington/cz-quant.git
UNITS_DIR=$HOME/.config/systemd/user
export PATH=$HOME/.local/bin:$PATH
die() { echo "STOP: $*" >&2; exit 1; }
mkdir -p "$APP/checkouts" "$APP/logs" "$APP/tape" "$UNITS_DIR"

switch_to() {  # <checkout dir>
  local new=$1 prev
  prev=$(readlink "$LINK" 2>/dev/null || true)
  ln -sfn "$new" "$LINK.tmp" && mv -T "$LINK.tmp" "$LINK"
  install -m 644 "$new/deploy/tape-recorder/$UNIT" "$UNITS_DIR/$UNIT"
  systemctl --user daemon-reload
  systemctl --user enable "$UNIT" >/dev/null
  systemctl --user restart "$UNIT"
  echo "$(date -u +%FT%TZ) ${new##*/} (was ${prev##*/})" >> "$APP/deploys.log"
  echo "== $UNIT running ${new##*/}"
}

case ${1:-} in
  --status)
    readlink "$LINK" || true; systemctl --user status "$UNIT" --no-pager | head -5 || true
    tail -3 "$APP/deploys.log" 2>/dev/null || true; du -sh "$APP/tape"; exit 0 ;;
  --rollback)
    prev=$(tail -1 "$APP/deploys.log" | sed -E 's/.*\(was (.*)\)$/\1/')
    [[ -n $prev && -d $APP/checkouts/$prev ]] || die "no previous checkout recorded"
    switch_to "$APP/checkouts/$prev"; exit 0 ;;
  ""|-*) die "usage: install.sh <sha> | --rollback | --status" ;;
esac

SHA=$1
DIR=$APP/checkouts/$SHA
if [[ ! -d $DIR ]]; then
  git clone -q "$REPO_URL" "$DIR"
fi
cd "$DIR"
git fetch -q origin
git switch -q --detach "$SHA"
FULL=$(git rev-parse HEAD)
[[ $FULL == "$SHA"* ]] || die "checked out $FULL, not $SHA"
if [[ $(basename "$DIR") != "$FULL" ]]; then mv "$DIR" "$APP/checkouts/$FULL"; DIR=$APP/checkouts/$FULL; cd "$DIR"; fi
[[ -z $(git status --porcelain) ]] || die "$DIR has uncommitted changes; left as they are"
[[ -n $(git branch -r --contains "$FULL") ]] || die "$FULL is on no branch of origin"

command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh
echo "== install and test $FULL"
cd research/tape
uv sync --locked -q
uv run --locked pytest -q
[[ -z $(git -C "$DIR" status --porcelain) ]] || die "install or tests changed tracked files"

if [[ $(loginctl show-user "$USER" -p Linger --value 2>/dev/null) != yes ]]; then
  sudo -n loginctl enable-linger "$USER" || echo "WARNING: linger off; the recorder stops at logout"
fi
switch_to "$DIR"

# Keep the running checkout and the one before it; remove older clean ones.
prev=$(tail -1 "$APP/deploys.log" | sed -E 's/.*\(was (.*)\)$/\1/')
for d in "$APP"/checkouts/*/; do
  d=${d%/}; [[ ${d##*/} == "$FULL" || ${d##*/} == "$prev" ]] && continue
  [[ -z $(git -C "$d" status --porcelain 2>/dev/null) ]] && rm -rf "$d" && echo "  removed ${d##*/}"
done
