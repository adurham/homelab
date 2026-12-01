#!/usr/bin/env bash
# Managed by Ansible — roles/media_ingest_02. Do not edit by hand.
#
# The secondary collector is a timer -> oneshot service. Two ways it stops
# delivering with nothing looking broken: the timer gets stopped (that is what
# the retired shim-era session guard used to do every two hours), or a pass
# hangs in "activating" forever and no further pass is ever scheduled.
#
# Recovery ladder:
#   timer not active                    -> start it (a missing pass is re-armed)
#   service activating for > MAX_ACTIVE -> kill it; the timer re-arms
#   no completed pass in > MAX_IDLE     -> start the timer (OnBootSec fires it now)
set -uo pipefail

TIMER=media-ingest-02.timer
SVC=media-ingest-02.service
LOG=/var/log/media-ingest-02/watchdog.log
STATE=/run/media-ingest-02-watchdog
MAX_ACTIVE=21600   # 6 h: a pass is capped well below this
MAX_IDLE=28800     # 8 h without a completed pass = the schedule is dead

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >>"$LOG"; }
mkdir -p "$(dirname "$LOG")"

if ! systemctl is-active --quiet "$TIMER"; then
  log "timer inactive — starting $TIMER"
  systemctl start "$TIMER"
  exit 0
fi

act=$(systemctl show -p ActiveState --value "$SVC")
sub=$(systemctl show -p SubState --value "$SVC")
if [ "$act" = "activating" ] || [ "$sub" = "start" ]; then
  start_us=$(systemctl show -p InactiveExitTimestampMonotonic --value "$SVC")
  now_us=$(awk '{printf "%d", $1*1000000}' /proc/uptime)
  if [ -n "${start_us:-}" ] && [ "$start_us" != "0" ]; then
    elapsed=$(( (now_us - start_us) / 1000000 ))
    if [ "$elapsed" -gt "$MAX_ACTIVE" ]; then
      log "pass stuck in activating for ${elapsed}s — terminating $SVC"
      systemctl stop "$SVC"
      systemctl start "$TIMER"
      exit 0
    fi
  fi
fi

# Last time the timer actually fired: an active timer that has not fired inside
# MAX_IDLE is a dead schedule (the OnUnitActiveSec chain broke), even though
# systemd still calls it "waiting".
trigger=$(systemctl show -p LastTriggerUSec --value "$TIMER")
now=$(date +%s)
if [ -n "${trigger:-}" ] && [ "$trigger" != "n/a" ]; then
  trig_epoch=$(date -d "$trigger" +%s 2>/dev/null || echo 0)
else
  trig_epoch=0
fi
idle=$(( now - trig_epoch ))

if [ "$trig_epoch" -eq 0 ] || [ "$idle" -gt "$MAX_IDLE" ]; then
  log "timer has not fired for ${idle}s (> ${MAX_IDLE}s) — restarting $TIMER"
  systemctl restart "$TIMER"
  exit 0
fi

rm -f "$STATE"
