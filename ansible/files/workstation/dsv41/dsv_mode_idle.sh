#!/usr/bin/env bash
# Idle watcher of dsv-mode (runs as the transient user unit dsv-mode-idle): hands the Studios back to the Qwen4 lanes after IDLE_MIN minutes without a
# chat request, or when the DeepSeek lane has died (three failed checks in a row), whichever comes first.
#   dsv_mode_idle.sh IDLE_MIN [POLL_SECONDS=60]
set -u
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
source "$HERE/m0/r1_env.sh"
IDLE_MIN=${1:-30}; POLL=${2:-60}
log "DSV-IDLE start: back to Qwen4 after ${IDLE_MIN} min without a chat request (poll ${POLL}s)"
dead=0
while :; do
  up=$(s1 'lsof -nP -iTCP:52415 -sTCP:LISTEN >/dev/null 2>&1 && echo up || echo down' 2>/dev/null | tail -1)
  case "$up" in
    up) dead=0 ;;
    down) dead=$((dead + 1)) ;;
    *) : ;;   # ssh hiccup: neither up nor down
  esac
  if [ "$dead" -ge 3 ]; then
    log "DSV-IDLE: the DeepSeek lane is gone (3 checks); returning the Studios to Qwen4"
    DSV_FROM_WATCHER=1 bash "$HERE/dsv_mode.sh" off
    exit 0
  fi
  if [ "$up" = up ]; then
    idle=$(s1 'bash ~/exo-r1-traces/bin/api_idle.sh' 2>/dev/null | tail -1)
    case "$idle" in
      ''|*[!0-9]*) : ;;
      *)
        if [ "$idle" -ge $((IDLE_MIN * 60)) ]; then
          log "DSV-IDLE: no chat request for ${idle}s (limit $((IDLE_MIN * 60))s); returning the Studios to Qwen4"
          DSV_FROM_WATCHER=1 bash "$HERE/dsv_mode.sh" off
          exit 0
        fi ;;
    esac
  fi
  sleep "$POLL"
done
