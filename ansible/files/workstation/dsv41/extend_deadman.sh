#!/usr/bin/env bash
# extend_deadman.sh TOTAL_HOURS -- lengthen the dsv-mode cap of the DeepSeek lane that is ALREADY up (dsv-mode on only prints 'already on'). TOTAL_HOURS counts from the lane's `since` time, like --max-hours.
# The cap lives in THREE places and all three must move together, or the shortest one still hands the Studios back to Qwen4:
#   1. ~/.hermes/dsv-mode/mode.json     max_hours (read by depth/dsv_deadline.py, which every arm chain checks before a launch)
#   2. the workstation timer            dsv-mode-deadman.timer  (OnCalendar = since + hours)  -> r1_restore.sh
#   3. the Studio-local cron guard      R1_MAX_AGE=<seconds> on BOTH Studios (hold-file age limit = hours*3600 + 3600; it survives a dead workstation)
# Refuses to SHORTEN the cap (use `dsv-mode off` to hand back now) and when the mode is not 'deepseek'.
set -u
H=${1:?usage: extend_deadman.sh TOTAL_HOURS}
case "$H" in *[!0-9]*|'') echo "TOTAL_HOURS must be a whole number" >&2; exit 2;; esac
STATE=$HOME/.hermes/dsv-mode
R1=$HOME/.hermes/scripts/dsv41/m0
MODE=$(jq -r .mode "$STATE/mode.json"); SINCE=$(jq -r .since "$STATE/mode.json"); OLD=$(jq -r .max_hours "$STATE/mode.json")
[ "$MODE" = deepseek ] || { echo "mode is '$MODE', not deepseek: nothing to extend" >&2; exit 3; }
[ "$H" -gt "$OLD" ] || { echo "refusing: $H h is not longer than the current cap ($OLD h)" >&2; exit 4; }
T_DEAD=$(( $(date -d "$SINCE" +%s) + H * 3600 ))
MAXAGE=$(( H * 3600 + 3600 ))
echo "lane since $SINCE: cap $OLD h -> $H h; dead-man at $(date -d "@$T_DEAD" '+%F %T'); Studio guard hold limit ${MAXAGE}s"
# 3. Studio-local guards first (the shortest-lived backstop)
for HOST in "$HOME/.hermes/bin/s1" "ssh -o BatchMode=yes macstudio-m4-2"; do
  OUT=$($HOST "crontab -l | sed 's/R1_MAX_AGE=[0-9]*/R1_MAX_AGE=$MAXAGE/' > /tmp/r1_cron_ext && crontab /tmp/r1_cron_ext && rm -f /tmp/r1_cron_ext; crontab -l | grep R1-LOCAL-GUARD | cut -c1-80" 2>&1 | tail -n 1)
  echo "  guard: $OUT"
  case "$OUT" in *"R1_MAX_AGE=$MAXAGE"*) ;; *) echo "ABORT: the Studio guard was not updated ($HOST)" >&2; exit 5;; esac
done
# 2. workstation timer
systemctl --user stop dsv-mode-deadman.timer dsv-mode-deadman.service 2>/dev/null
systemctl --user reset-failed 'dsv-mode-deadman*' 2>/dev/null
systemd-run --user --unit=dsv-mode-deadman --collect --description="dsv-mode dead-man: restore the Qwen4 lanes" \
  --on-calendar="$(date -d "@$T_DEAD" '+%F %T')" --timer-property=AccuracySec=1s \
  -p StandardOutput=append:"$STATE/deadman.out" -p StandardError=append:"$STATE/deadman.out" -p WorkingDirectory="$HOME" \
  /usr/bin/bash "$R1/r1_restore.sh" >/dev/null || { echo "ABORT: the dead-man timer did not start (the Studio guards now allow ${H} h; re-run to re-arm)" >&2; exit 6; }
# 1. mode.json
jq --argjson h "$H" '.max_hours=$h' "$STATE/mode.json" > "$STATE/mode.json.new" && mv "$STATE/mode.json.new" "$STATE/mode.json"
echo "timer: $(systemctl --user list-timers --no-legend 'dsv-mode-deadman*' | cut -c1-60)"
echo "dsv_deadline.py: $(python3 $HOME/.hermes/scripts/dsv41/depth/dsv_deadline.py) s left"
