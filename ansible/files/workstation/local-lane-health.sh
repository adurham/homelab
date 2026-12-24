#!/bin/sh
# Daily check that the local aux lanes still run on the Studio, and that delegation has not drifted to cloud.
# Silent when everything is fine; prints one line per problem.
#
# Fixed 2026-12-05: background_review does NOT log billing_provider 'studio-mlx' (it inherits the parent runtime and
# logs as 'custom'), so the old grep could never pass. A call is "local" when its billing_base_url points at the
# Studio lane (:52600) OR its provider is studio-mlx. A task with ZERO calls in the window is reported as "no traffic",
# never as a pass, and a window with too little traffic is not judged.
#
# Since exo loads its models on request, DeepSeek has both Studios while it is used, and these calls go to the cloud then, as they should. AWAY is how
# much of the last 24 h that was, in per cent (from exo's own journal on Studio 1; 0 on the lane before it, or if it can't be read). Only the rest of the
# day is judged. For trying it out: LANE_JOURNAL=FILE
set -eu
AWAY=$({ if [ -n "${LANE_JOURNAL:-}" ]; then cat "$LANE_JOURNAL"; else ssh -n -o BatchMode=yes -o ConnectTimeout=10 macstudio-m4-1 'tail -n 2000 ~/.exo/exo_log/residency.jsonl' 2>/dev/null; fi || true; } | python3 -c '
import json, sys, time
from datetime import datetime
now = time.time()
begun, away = None, 0.0
for line in sys.stdin:
    try:
        entry = json.loads(line)
        at = datetime.fromisoformat(entry["at"].replace("Z", "+00:00")).timestamp()
    except (ValueError, KeyError):
        continue
    kind = (entry.get("event"), entry.get("to"), entry.get("kind"))
    # From when Qwen4 takes no more requests until it is there again; exo itself starts with Qwen4
    if kind == ("begin", "guest", "load"):
        begun = begun or at
    elif begun and (kind == ("end", "home", "load") or entry.get("event") == "started"):
        away += max(0.0, at - max(begun, now - 86400))
        begun = None
if begun:
    away += now - max(begun, now - 86400)
print(min(100, round(away / 864)))
') || AWAY=0
ROW=$(python3 - <<'PY'
import glob, os, re, sqlite3, time
home = os.path.expanduser("~")
db = os.path.join(home, ".hermes", "state" + ".db")
day = time.time() - 86400
con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
LOCAL = "(billing_provider IN ('studio-mlx', 'studio-mlx-2') OR billing_base_url LIKE '%:52600%')"
out = []
for task in ("background_review", "memory_extraction", "session_search"):
    loc, tot = con.execute(
        "SELECT COALESCE(SUM(CASE WHEN %s THEN api_call_count ELSE 0 END),0), COALESCE(SUM(api_call_count),0) "
        "FROM session_model_usage WHERE task = ? AND last_seen >= ?" % LOCAL, (task, day)).fetchone()
    out.append("%s=%d/%d" % (task, loc, tot))

# Exclude sessions whose fallback to cloud was triggered by admission control (503 at_capacity).
cap_overflow_sids = set()
cap_re = re.compile(r"\[([A-Za-z0-9_.-]+)\].*(?:lane at capacity|at_capacity)")
for logp in glob.glob(os.path.join(home, ".hermes", "logs", "agent.log*")):
    try:
        if os.stat(logp).st_mtime < day:
            continue
        with open(logp, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "at_capacity" not in line and "lane at capacity" not in line:
                    continue
                m = cap_re.search(line)
                if m:
                    cap_overflow_sids.add(m.group(1))
    except OSError:
        continue

sess = con.execute(
    "SELECT session_id, SUM(CASE WHEN %s THEN 1 ELSE 0 END), COUNT(*) FROM session_model_usage "
    "WHERE last_seen >= ? GROUP BY session_id" % LOCAL, (day,)).fetchall()
touched = [s for s in sess if s[1] > 0]
mixed = [s for s in touched if s[2] > s[1] and s[0] not in cap_overflow_sids]
out.append("delegation=%d/%d" % (len(mixed), len(touched)))
print(" ".join(out))
PY
)
echo "$ROW" | tr ' ' '\n' | while IFS= read -r kv; do
  case "$kv" in
    background_review=*|memory_extraction=*|session_search=*)
      name=${kv%%=*}; frac=${kv#*=}; loc=${frac%%/*}; tot=${frac#*/}
      if [ "$tot" -eq 0 ]; then
        echo "AUX WATCH: $name had no calls in the last 24h (no traffic: not a pass, not a fail)"
      elif [ $((loc * 100 / tot)) -lt $((80 * (100 - AWAY) / 100)) ]; then
        echo "AUX WATCH: $name served locally $loc/$tot (<$((80 * (100 - AWAY) / 100))%, DeepSeek had the Studios $AWAY% of the time) in the last 24h"
      fi;;
    delegation=*)
      frac=${kv#*=}; fb=${frac%%/*}; tot=${frac#*/}
      if [ "$tot" -ge 5 ] && [ $((fb * 100 / tot)) -gt $((40 + 60 * AWAY / 100)) ]; then
        echo "AUX WATCH: delegation fell back to cloud in $fb/$tot local-touching sessions (>$((40 + 60 * AWAY / 100))%, DeepSeek had the Studios $AWAY% of the time)"
      fi;;
  esac
done
# server-side: errors and refusals on the lane itself (the client-side table cannot see these)
LOGF="$HOME/.hermes/cache/local-lane-server-summary.txt"
if [ -f "$LOGF" ]; then
  grep -E "^ALERT" "$LOGF" || true
fi
exit 0
