#!/bin/bash
# Seconds since the Qwen4 lane last finished a request (runs on a Studio); 99999 when the log has none.
# Same signal the lane's own canary uses (a 'Request completed' line in studio-llm.log, local time).
LOG=/Users/adam.durham/Library/Logs/studio-llm.log
last=$(grep 'Request completed' "$LOG" 2>/dev/null | tail -1 | cut -c1-19)
[ -z "$last" ] && { echo 99999; exit 0; }
a=$(date -j -f '%Y-%m-%d %H:%M:%S' "$last" '+%s' 2>/dev/null) || { echo 99999; exit 0; }
echo $(( $(date +%s) - a ))
