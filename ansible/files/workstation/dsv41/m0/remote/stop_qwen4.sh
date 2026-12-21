#!/bin/bash
# Stop the Qwen4 lane's server on this Studio (pid-based; the pgrep pattern is bracketed so it cannot match itself).
# SIGTERM, wait up to 40 s for the exit, then SIGKILL. Prints what happened.
pat='[m]lx_vlm.server.*52600'
pids=$(pgrep -f "$pat")
[ -z "$pids" ] && { echo "qwen4: not running"; exit 0; }
kill -TERM $pids
for i in $(seq 1 40); do
  sleep 1
  pgrep -f "$pat" >/dev/null || { echo "qwen4: stopped after ${i}s"; exit 0; }
done
kill -KILL $(pgrep -f "$pat") 2>/dev/null
sleep 2
pgrep -f "$pat" >/dev/null && { echo "qwen4: STILL RUNNING after SIGKILL"; exit 1; }
echo "qwen4: killed"
