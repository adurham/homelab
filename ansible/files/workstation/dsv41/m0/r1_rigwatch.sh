#!/usr/bin/env bash
# Studio 2 is also the game-rig box and the rigs always win. The Qwen4 rig guard only stops mlx_vlm servers, so it would
# not stop the cluster lane: while the window runs, poll the same rig check the guard uses and, if a rig appears
# (twice in a row), restore both Studios immediately.
#   r1_rigwatch.sh [poll_seconds]      runs until killed; exits after triggering a restore
set -u
source "$(dirname "$0")/r1_env.sh"
POLL=${1:-20}
log "RIGWATCH start (poll ${POLL}s)"
bad=0
while :; do
  out=$(s2 '$HOME/bin/studio-llm-rig-check.sh 2>&1; echo "rc=$?"' 2>/dev/null | tr '\n' ' ')
  case "$out" in
    *"rc=0"*) bad=0 ;;
    *"rc=1"*|*"rc=2"*) bad=$((bad + 1)); log "RIGWATCH: rig signal on Studio 2 ($bad/2): $out" ;;
    *) : ;;   # ssh hiccup: unknown, neither clear nor present
  esac
  if [ "$bad" -ge 2 ]; then
    log "RIGWATCH: a game rig is active on Studio 2 -> restoring both Studios now"
    touch "$R1_VAULT/RIG_ABORT"
    bash "$R1_BIN/r1_restore.sh"
    exit 0
  fi
  sleep "$POLL"
done
