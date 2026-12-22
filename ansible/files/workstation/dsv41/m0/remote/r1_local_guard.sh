#!/bin/bash
# Studio-local dead-man for the R1 window. Installed as a cron line (every minute) for the duration of the window and
# removed by the restore. It survives a dead workstation, a dropped Tailscale link and a reboot, and it does NOTHING
# unless the Qwen4 hold file exists.
#
# It restores THIS Studio when either
#   * the hold file is older than R1_MAX_AGE seconds (the window overran or the controller died), or
#   * (Studio 2 only, marker file IS_STUDIO2) a game rig is present on two consecutive checks. The rigs always win and the
#     Qwen4 rig guard only stops mlx_vlm servers, so it would not stop the cluster lane.
# Restore = stop the launcher and its children, stop exo (graceful, then by pid), wired collector back to 0, remove the
# hold, start the Qwen4 lane. R1_DRYRUN=1 only logs what it would do. R1_HOLD_FILE overrides the hold path (tests).
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
D="$HOME/exo-r1-traces"
HOLD="${R1_HOLD_FILE:-$HOME/.exo/hold-local-llm}"
MAXAGE="${R1_MAX_AGE:-14700}"
DRY="${R1_DRYRUN:-0}"
LOG="$D/local_guard.log"
mkdir -p "$D"
[ -f "$HOLD" ] || { rm -f "$D/rigcount"; exit 0; }

say() { echo "$(date '+%F %T') [guard] $*" >> "$LOG"; }
# shellcheck disable=SC2294  # the command strings are built by the callers and must be word-split here
act() { if [ "$DRY" = 1 ]; then say "DRY: $*"; else say "do: $*"; eval "$@" >> "$LOG" 2>&1; fi; }

now=$(date +%s); mt=$(stat -f %m "$HOLD" 2>/dev/null || echo "$now"); age=$((now - mt))
reason=""
if [ "$age" -gt "$MAXAGE" ]; then reason="hold file is ${age}s old (limit ${MAXAGE}s)"; fi

RIGCHECK="${R1_RIGCHECK:-$HOME/bin/studio-llm-rig-check.sh}"
if [ -z "$reason" ] && [ -f "$D/IS_STUDIO2" ] && [ -x "$RIGCHECK" ]; then
  "$RIGCHECK" > "$D/rigcheck.out" 2>&1; rc=$?
  if [ "$rc" -ne 0 ]; then
    c=$(( $(cat "$D/rigcount" 2>/dev/null || echo 0) + 1 )); echo "$c" > "$D/rigcount"
    say "rig check rc=$rc ($(tr '\n' ' ' < "$D/rigcheck.out")) count=$c"
    [ "$c" -ge 2 ] && reason="a game rig is present on this Studio"
  else
    rm -f "$D/rigcount"
  fi
fi
[ -n "$reason" ] || exit 0

say "FIRING: $reason"
echo "$(date '+%F %T') $reason" > "$D/guard_fired"
# 1. nothing may keep deploying or booting the cluster lane
for p in "[s]tart_cluster.sh" "[m]aturin develop" "[u]v sync" "[n]pm run build"; do act "pkill -TERM -f '$p'"; done
sleep 2
# 2. the cluster lane itself: only if it is really there (the Qwen4 home lane is also `python -m exo`, on :52600:
#    never match it, or stopping the cluster lane would take the home lane down too)
exo_up() {
  lsof -nP -iTCP:52415 -sTCP:LISTEN >/dev/null 2>&1 && return 0
  for p in $(pgrep -f "[v]env/bin/python -m exo" 2>/dev/null); do
    ps -o command= -p "$p" 2>/dev/null | grep -q -- '--api-port 52600' || return 0
  done
  return 1
}
if exo_up; then
  if [ -f "$D/bin/exo_graceful_shutdown.sh" ]; then act "bash '$D/bin/exo_graceful_shutdown.sh' 20 | tail -2"; fi
  if exo_up; then
    act "kill -KILL \$(lsof -ti:52415,52416 2>/dev/null) 2>/dev/null; for p in \$(pgrep -f '[v]env/bin/python -m exo'); do ps -o command= -p \"\$p\" | grep -q -- '--api-port 52600' || kill -KILL \"\$p\" 2>/dev/null; done; screen -S exorun -X quit 2>/dev/null; sleep 5"
  fi
fi
# 3. put the machine back
act "sudo -n /usr/sbin/sysctl iogpu.disable_wired_collector=0"
act "rm -f '$D/ENABLE' '$D/HOOK' '$HOLD'"
act "pkill -f '[b]urner.py'"
act "pkill -f '[b]allast.py'"
if [ "$DRY" != 1 ]; then
  nohup bash "$HOME/bin/studio-llm.sh" >> "$HOME/Library/Logs/studio-llm.cron.log" 2>&1 < /dev/null &
  say "Qwen4 start issued"
fi
