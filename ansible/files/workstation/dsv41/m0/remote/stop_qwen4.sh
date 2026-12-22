#!/bin/bash
# Stop this node's Qwen4 home-cluster server on this Studio (pid-based; the pgrep patterns are bracketed so they cannot match
# themselves). Handles both backends on :52600: the fork's mlx_vlm.server and the exo cluster node (python -m exo ...
# --api-port 52600; the Studio 1 master runs the API, the Studio 2 worker has --no-api but keeps --api-port in argv so
# the pattern matches it too). On the master: ask the API to delete resident instances first (clean unload), then SIGTERM,
# wait up to 40 s, then SIGKILL. Never touches the DeepSeek cluster lane (python -m exo on :52415, which has no --api-port
# 52600). Prints what happened.
pat_fork='[m]lx_vlm.server.*52600'
pat_exo='[-]m exo .*--api-port 52600'
API=http://127.0.0.1:52600

alive() {
  kill -0 "$1" 2>/dev/null || return 1
  case "$(ps -o stat= -p "$1" 2>/dev/null | tr -d ' ')" in
    Z*) return 1 ;;
  esac
  return 0
}

# exo: unload resident instances through the API first (best effort; the fork has no /state endpoint)
ids=$(curl -s -m 5 "$API/state" 2>/dev/null | /usr/bin/python3 -c 'import json,sys
try: d=json.load(sys.stdin)
except Exception: sys.exit(0)
for iid in (d.get("instances") or {}): print(iid)' 2>/dev/null || true)
for iid in $ids; do
  curl -s -m 30 -X DELETE "$API/instance/$iid" >/dev/null 2>&1 || true
done
if [ -n "$ids" ]; then
  for i in $(seq 1 20); do
    n=$(curl -s -m 5 "$API/state" 2>/dev/null | /usr/bin/python3 -c 'import json,sys
try: print(len(json.load(sys.stdin).get("instances") or {}))
except Exception: print("x")' 2>/dev/null || echo x)
    [ "$n" = 0 ] && break
    sleep 1
  done
fi

pids=$( { pgrep -f "$pat_fork" || true; pgrep -f "$pat_exo" || true; } | sort -u )
if [ -z "$pids" ]; then
  echo "qwen4: not running"
  exit 0
fi
kids=""
for p in $pids; do
  kids="$kids $(pgrep -P "$p" 2>/dev/null || true)"
done
kill -TERM $pids 2>/dev/null || true
for i in $(seq 1 40); do
  sleep 1
  still=""
  for p in $pids $kids; do
    alive "$p" && still="$still $p"
  done
  if [ -z "$still" ]; then
    echo "qwen4: stopped after ${i}s"
    exit 0
  fi
done
kill -KILL $pids $kids 2>/dev/null || true
sleep 2
still=""
for p in $pids $kids; do
  alive "$p" && still="$still $p"
done
if [ -z "$still" ]; then
  echo "qwen4: killed"
  exit 0
fi
echo "qwen4: STILL RUNNING after SIGKILL:$still"
exit 1
