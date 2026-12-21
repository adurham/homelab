#!/usr/bin/env bash
# install.sh [--check]
# Deploy the workstation-side dsv-mode ops layer from this repo directory to its live paths under $HOME:
#   ~/.hermes/scripts/dsv41/{dsv_mode.sh,dsv_mode_idle.sh,extend_deadman.sh,aux_pin.py,m0/,depth/,ops/}
#   ~/.hermes/bin/s1, ~/.hermes/bin/dsv-mode -> ~/.hermes/scripts/dsv41/dsv_mode.sh
#   ~/.config/systemd/user/dsv-mode-keep.{service,timer}
#
# The live copy is a deploy target, never edit it in place: edit here, commit, then run this script.
# m0/, depth/ and ops/ mirror this directory exactly (rsync --delete); the live dir holds nothing else.
# --check prints what would change, touches nothing, exits 1 on any drift.
#
# systemd does not watch these files: after deploying a change to dsv_mode_idle.sh or m0/r1_rigwatch.sh
# (long-running bash watchers that read their script incrementally) re-arm the watchers so they start
# from the new files:  systemctl --user stop dsv-mode-idle.service dsv-mode-rig.service &&
#                     systemctl --user start dsv-mode-keep.service
set -euo pipefail
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
SCRIPTS="$HOME/.hermes/scripts/dsv41"
BIN="$HOME/.hermes/bin"
UNITS="$HOME/.config/systemd/user"
CHECK=0
case "${1:-}" in
  --check) CHECK=1 ;;
  "") ;;
  *) echo "usage: install.sh [--check]" >&2; exit 2 ;;
esac

drift=0
chk() {  # LABEL A B
  if cmp -s "$2" "$3"; then :; else echo "differs: $1"; drift=1; fi
}

if [ "$CHECK" = 1 ]; then
  rsync_opts=(-a --delete --exclude=__pycache__ --itemize-changes --dry-run)
else
  rsync_opts=(-a --delete --exclude=__pycache__ --itemize-changes)
fi
mkdir -p "$SCRIPTS" "$BIN" "$UNITS"
for d in m0 depth ops broker; do
  out=$(rsync "${rsync_opts[@]}" "$HERE/$d/" "$SCRIPTS/$d/")
  if [ "$CHECK" = 1 ]; then out=$(printf '%s\n' "$out" | grep -vE '^\.d' || true); fi   # a bare dir-mtime line (.d..t) is not drift
  if [ -n "$out" ]; then
    echo "$out"
    if [ "$CHECK" = 1 ]; then drift=1; fi
  fi
done

for f in dsv_mode.sh dsv_mode_idle.sh extend_deadman.sh aux_pin.py; do
  if [ "$CHECK" = 1 ]; then chk "$SCRIPTS/$f" "$HERE/$f" "$SCRIPTS/$f"; else install -m 0755 "$HERE/$f" "$SCRIPTS/$f"; fi
done
if [ "$CHECK" = 1 ]; then chk "$BIN/s1" "$HERE/bin/s1" "$BIN/s1"; else install -m 0755 "$HERE/bin/s1" "$BIN/s1"; fi
for f in dsv-mode-keep.service dsv-mode-keep.timer dsv-broker.service; do
  if [ "$CHECK" = 1 ]; then chk "$UNITS/$f" "$HERE/systemd/$f" "$UNITS/$f"; else install -m 0644 "$HERE/systemd/$f" "$UNITS/$f"; fi
done

if [ "$CHECK" = 1 ]; then
  [ "$(readlink "$BIN/dsv-mode" 2>/dev/null)" = "$SCRIPTS/dsv_mode.sh" ] || { echo "differs: $BIN/dsv-mode symlink"; drift=1; }
  if [ "$drift" = 0 ]; then echo "in sync"; else echo "drift found (nothing changed)"; fi
  exit "$drift"
fi

ln -sfn "$SCRIPTS/dsv_mode.sh" "$BIN/dsv-mode"
# v2 broker needs a bearer credential file; never overwrite an existing one (clients hold it)
AUTHFILE="$HOME/.hermes/dsv-mode/broker.token"
if [ ! -s "$AUTHFILE" ]; then
  umask 077
  openssl rand -hex 24 > "$AUTHFILE"
  chmod 600 "$AUTHFILE"
  echo "generated broker auth file: $AUTHFILE (0600)"
fi
systemctl --user daemon-reload
systemctl --user enable --now dsv-mode-keep.timer >/dev/null
systemctl --user start dsv-mode-keep.service
systemctl --user enable dsv-broker.service >/dev/null
systemctl --user restart dsv-broker.service
echo "installed; dsv-mode-keep.timer $(systemctl --user is-active dsv-mode-keep.timer); watchers: $(systemctl --user is-active dsv-mode-idle.service dsv-mode-rig.service dsv-mode-deadman.timer | tr '\n' ' '); dsv-broker: $(systemctl --user is-active dsv-broker.service)"
