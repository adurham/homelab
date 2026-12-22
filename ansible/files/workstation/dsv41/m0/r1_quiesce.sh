#!/usr/bin/env bash
# Pause the Qwen4 home cluster (both nodes: studio-1 master, studio-2 worker) for the R1 window. Order matters:
#   0. record the "before" state so the restore can be compared against it
#   1. the Studio-local guard goes in FIRST (one cron line per Studio, every minute): it restores its own Studio when the hold
#      outlives the limit or, on Studio 2, when a game rig appears, with no help from this workstation
#   2. hold files (the 5-minute canary cron cannot restart a lane mid-window), 3. drain, 4. stop each server by pid,
#   5. wait for the memory to come back, 6. start the memory sampler.
#   r1_quiesce.sh [max_hold_seconds]
set -u
source "$(dirname "$0")/r1_env.sh"
DRAIN_MAX=${DRAIN_MAX:-480}
MAXAGE=${1:-${R1_MAX_AGE:-14700}}
log "QUIESCE start (drain max ${DRAIN_MAX}s, local guard hold limit ${MAXAGE}s)"

for n in 1 2; do on "$n" 'mkdir -p ~/exo-r1-traces/bin' || { log "ABORT: cannot reach Studio $n"; exit 2; }; done
{ for n in 1 2; do echo "### Studio $n before $(date '+%F %T')"; on "$n" 'bash ~/exo-r1-traces/bin/capture_env.sh' 2>&1; done; } > "$R1_VAULT/env_before.txt"
log "before-state recorded: $R1_VAULT/env_before.txt"

for n in 1 2; do
  out=$(on "$n" "bash ~/exo-r1-traces/bin/install_guard.sh $n $MAXAGE" 2>&1 | tail -1)
  log "  Studio $n guard: $out"
  case "$out" in *"guard_lines=1"*) : ;; *) log "ABORT: the Studio-local guard is not installed on Studio $n; nothing has been paused"; exit 2;; esac
done
log "Studio-local guards installed on both Studios"

for n in 1 2; do on "$n" 'touch ~/.exo/hold-local-llm' || { log "ABORT: cannot set hold on Studio $n"; exit 2; }; done
log "hold files set on both Studios"

t0=$(date +%s)
while :; do
  a1=$(on 1 'bash ~/exo-r1-traces/bin/idle_age.sh'); a2=$(on 2 'bash ~/exo-r1-traces/bin/idle_age.sh')
  log "  Qwen4 idle for S1=${a1:-?}s S2=${a2:-?}s"
  if [ "${a1:-0}" -ge 90 ] && [ "${a2:-0}" -ge 90 ]; then break; fi
  if [ $(( $(date +%s) - t0 )) -ge "$DRAIN_MAX" ]; then log "  drain limit reached; proceeding (the window was approved)"; break; fi
  sleep 15
done

for n in 1 2; do
  for try in 1 2 3; do
    log "  Studio $n: $(on "$n" 'bash ~/exo-r1-traces/bin/stop_qwen4.sh' 2>&1 | tail -1)"
    left=$(on "$n" '{ pgrep -f "[m]lx_vlm.server.*52600" || true; pgrep -f "[-]m exo .*--api-port 52600" || true; } | wc -l | tr -d " "')
    [ "${left:-1}" = 0 ] && break      # empty answer (ssh failed) counts as "still running": try again
    log "  Studio $n: the Qwen4 server is still there after attempt $try; retrying"; sleep 5
  done
  [ "${left:-1}" = 0 ] || { log "ABORT: could not stop the Qwen4 server on Studio $n"; exit 2; }
done

avail() { on "$1" "vm_stat | awk '/page size of/{ps=\$8} /^Pages free/{f=\$3} /^Pages inactive/{i=\$3} /^Pages speculative/{s=\$3} END{printf \"%.0f\", (f+i+s)*ps/1073741824}'"; }
for _ in $(seq 1 30); do
  m1=$(avail 1); m2=$(avail 2)
  log "  reclaimable memory S1=${m1:-?} GiB S2=${m2:-?} GiB"
  if [ "${m1:-0}" -ge 100 ] && [ "${m2:-0}" -ge 100 ]; then break; fi
  sleep 6
done

for n in 1 2; do
  on "$n" 'pkill -f "[m]emwatch.sh" 2>/dev/null; nohup bash ~/exo-r1-traces/bin/memwatch.sh ~/exo-r1-traces/mem_window.csv 5 > /dev/null 2>&1 < /dev/null &' || log "WARN: memwatch did not start on Studio $n"
done
log "QUIESCE done"
