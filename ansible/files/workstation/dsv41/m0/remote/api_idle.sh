#!/bin/bash
# Seconds since the DeepSeek cluster lane last received a chat request (runs on Studio 1; the API log is ~/exo.log, local time).
# Falls back to the age of ~/exo-r1-traces/DSV_READY (touched when dsv-mode brought the lane up) while no request was logged yet; 99999 when neither exists.
LOG="$HOME/exo.log"
last=$(grep -a "API request: POST /v1/chat/completions" "$LOG" 2>/dev/null | tail -1 | sed 's/^\[ //; s/ |.*//' | cut -c1-19)
if [ -n "$last" ]; then
  a=$(date -j -f '%Y-%m-%d %H:%M:%S' "$last" '+%s' 2>/dev/null) && { echo $(( $(date +%s) - a )); exit 0; }
fi
f="$HOME/exo-r1-traces/DSV_READY"
if [ -f "$f" ]; then echo $(( $(date +%s) - $(stat -f %m "$f") )); exit 0; fi
echo 99999
