#!/bin/bash
# Seconds since the Qwen4 home lane last finished a request (runs on a Studio); 99999 when the log has none.
# Works for both backends that log to studio-llm.log:
#   fork: a 'Request completed' line (local time, no leading bracket)
#   exo:  the runner transitions '] runner running' (busy) -> '] runner ready' (all active tasks drained)
# When the newest event is exo's 'runner running', a request is in flight right now: report 0.
LOG=${STUDIO_LLM_LOG:-/Users/adam.durham/Library/Logs/studio-llm.log}
[ -f "$LOG" ] || { echo 99999; exit 0; }
fork_line=$(grep -a 'Request completed' "$LOG" 2>/dev/null | tail -1)
# exo colours its log, so ANSI codes sit between '] ' and the message. The message must end the line: the master also
# logs request contents, and a chat that merely mentions these words is not a runner transition.
esc=$(printf '\033')
ansi="(${esc}\[[0-9;]*m)*"
exo_line=$(grep -aE "\] ${ansi}runner (running|ready)${ansi}\$" "$LOG" 2>/dev/null | tail -1)

ts_of() {
  printf '%s' "$1" | grep -oE '[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}' | head -1
}
to_epoch() {
  [ -n "$1" ] || { echo 0; return; }
  date -j -f '%Y-%m-%d %H:%M:%S' "$1" '+%s' 2>/dev/null || echo 0
}
now=$(date +%s)
f_ep=$(to_epoch "$(ts_of "$fork_line")")
e_ep=$(to_epoch "$(ts_of "$exo_line")")
if [ "$e_ep" -gt 0 ] && [ "$e_ep" -ge "$f_ep" ]; then
  case "$exo_line" in
    *'runner running'*) echo 0; exit 0 ;;
  esac
  echo $((now - e_ep))
  exit 0
fi
if [ "$f_ep" -gt 0 ]; then
  echo $((now - f_ep))
  exit 0
fi
echo 99999
