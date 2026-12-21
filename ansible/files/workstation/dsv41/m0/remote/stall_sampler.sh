#!/bin/bash
# Diagnostic (runs on a Studio): when the DSv4.1 engine reaches its construction-time coordination collective (the log line
# "loop-guard env"), sample the runner's native stacks for ~6 s while it is blocked there, and keep the result.
#   stall_sampler.sh [max_minutes]
# Output: ~/exo-r1-traces/stall_sample_<HHMMSS>.txt (one per occurrence). Read-only on everything else.
D="$HOME/exo-r1-traces"
end=$(( $(date +%s) + ${1:-40} * 60 ))
seen=""
while [ "$(date +%s)" -lt "$end" ]; do
  line=$(grep -a "loop-guard env (rank" "$HOME/exo.log" 2>/dev/null | tail -1)
  ts=$(echo "$line" | sed 's/^\[ *\([0-9-]* [0-9:.]*\).*/\1/')
  if [ -n "$ts" ] && [ "$ts" != "$seen" ]; then
    # only react to a line written in the last 30 s
    age=$(( $(date +%s) - $(date -j -f '%Y-%m-%d %H:%M:%S' "${ts%.*}" +%s 2>/dev/null || echo 0) ))
    if [ "$age" -le 30 ]; then
      seen="$ts"
      pid=$(ps -axo pid,rss,command | grep -E "[s]pawn_main|multiprocessing.spawn" | sort -k2 -n -r | head -1 | awk '{print $1}')
      out="$D/stall_sample_$(date +%H%M%S).txt"
      { echo "# line: $line"; echo "# runner pid: $pid at $(date '+%F %T') (age of line ${age}s)"; ps -o pid,etime,rss,command -p "$pid" | cut -c1-200; } > "$out"
      [ -n "$pid" ] && sample "$pid" 6 -mayDie >> "$out" 2>&1
      echo "# done $(date '+%F %T')" >> "$out"
    fi
  fi
  sleep 1
done
