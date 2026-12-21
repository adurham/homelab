#!/usr/bin/env bash
# Start (or restart) the DSv4.1 cluster lane from Studio 1 and wait until both runners are ready and answering.
#   r1_launch.sh <tag> [VAR=VAL ...]
# The launcher deploys Studio 1's tree to both Studios, stops whatever exo runs (gracefully), and boots the lane.
# Instrumentation is installed but dormant: nothing records or applies until the flag files exist.
#
# Control channel (jaccl's TCP side channel; RDMA always carries the tensors), chosen per attempt:
#   ts  Tailscale (relayed, ~70 ms RTT): exo under detached `screen`. Works, but every decode round pays the latency, so decode
#       tok/s reads ~3x low. This was the only stable path on 2026-12-15, when every TCP connection a Studio started over the
#       home LAN stalled for 30+ s.
#   tb  Thunderbolt (0.1 ms): exo is started as the child of a live ssh session that start_cluster.sh holds open
#       (EXO_LAUNCH_HOLD_SESSION=1), because macOS lets interactive sessions, not detached processes, use that subnet.
# Tags starting with B try `tb` first and fall back to `ts`; everything else uses `ts`. Override with R1_CHANNELS="tb ts".
set -u
source "$(dirname "$0")/r1_env.sh"
TAG=${1:?usage: r1_launch.sh <tag> [VAR=VAL ...]}; shift
EXTRA=("$@")
TIMEOUT=${LAUNCH_TIMEOUT:-2400}
case "$TAG" in B*) CHANNELS="${R1_CHANNELS:-tb ts}"; [ "$TIMEOUT" -gt 720 ] && TIMEOUT=720;; *) CHANNELS="${R1_CHANNELS:-ts}";; esac
# (a healthy launch reached READY in 5.6-6 min; pass B tries two channels, so each gets at most 12 min)

# stop a launcher (and the build tools it spawned) that may still be running on Studio 1: two launchers must never overlap
kill_launcher() { s1 'for p in "[s]tart_cluster.sh" "[u]v sync" "[u]v run" "[m]aturin develop" "[n]pm run build" "[n]pm install"; do pkill -TERM -f "$p" 2>/dev/null; done; sleep 3; for p in "[s]tart_cluster.sh" "[u]v sync" "[m]aturin develop"; do pkill -KILL -f "$p" 2>/dev/null; done; true'; }

launch_once() {   # $1 = channel (ts|tb) ; returns 0 ok, 8 ok-without-instrumentation, 3..7 failures
  local ch=$1 OUT envs hold=0
  OUT="$R1_VAULT/launch_${TAG}_$ch"; mkdir -p "$OUT"
  # EXO_UV_FROZEN=1: the dependency set is unchanged since the last deploy; without it `uv sync` re-resolves the lockfile and
  # downloads GB of Linux CUDA wheels from GitHub (measured 2026-12-15: >10 min per node at ~1.3 MB/s, past the old 25 min timeout).
  envs=("EXO_TARGET_BRANCH=$BRANCH" "QWEN36_ENABLED=0" "EXO_UV_FROZEN=1" "EXO_ROUTER_TRACE=1" "EXO_ROUTER_TRACE_DIR=$TRACE_DIR"
        "EXO_UNCENSOR_HOOK=$TRACE_DIR/abliteration-edit.npz" "DSV4_MODEL_ID=$MODEL"
        # Session persistence (numerics-neutral; the soak lane ran with these and 174/174 probes stayed bit-identical):
        # park the full conversation state to ~/.exo/dsv41_park on each Studio (idle checkpoint 20 s after a turn,
        # and a forced checkpoint on the graceful SIGTERM of `dsv-mode off`) so the reload restores it from SSD and
        # prefills only new rows instead of a ~22 min cold prefill at 480K. A later VAR=VAL in EXTRA overrides.
        # EXO_SHUTDOWN_TASK_TIMEOUT_SECONDS=60: the worker waits this long for the runner's Shutdown task when an
        # instance is deleted (DELETE /instance -> park-on-delete, M1 2026-12-21), so the park gets a real budget.
        "EXO_DSV41_CKPT=1" "EXO_DSV41_CKPT_IDLE_S=20" "EXO_DSV41_SHUTDOWN_PARK=1" "EXO_SHUTDOWN_TASK_TIMEOUT_SECONDS=60"
        # EXO_RUNNER_HANG_TIMEOUT_SECONDS=180: 45 s (default) is shorter than a cold-cache weight-load liveness gap
        # (70 s seen 2026-12-21) -> the supervisor SIGKILLed a healthy loading runner and reloaded from scratch.
        "EXO_RUNNER_HANG_TIMEOUT_SECONDS=180"
        # EXO_RUNNER_CONNECT_TIMEOUT_SECONDS=1200: default 180 s kills a runner "stuck in bring-up" during a slow
        # cold-cache load (liveness fences pause after the last fence ~440 s; 185 s silence -> SIGKILL, seen twice 2026-12-21).
        "EXO_RUNNER_CONNECT_TIMEOUT_SECONDS=1200")
  if [ "$ch" = tb ]; then hold=1; envs+=("EXO_JACCL_COORD_IP_PREFIX=192.168.201." "EXO_JACCL_COORD_FROM_IFACES=1" "EXO_LAUNCH_HOLD_SESSION=1")
  else envs+=("EXO_JACCL_COORD_IP_PREFIX=100."); fi
  envs+=("${EXTRA[@]}")
  log "LAUNCH $TAG [$ch]: ${envs[*]}"

  local n
  if [ "${R1_BESIDE:-0}" != 1 ]; then   # R1_BESIDE=1: the lane is started NEXT TO the live Qwen4 lanes (the streaming window's --beside mode)
    for n in 1 2; do
      if [ "$(q4_up "$n")" = 200 ]; then log "ABORT: Qwen4 still answers on Studio $n (run r1_quiesce.sh first)"; return 3; fi
    done
  fi
  if s1 'pgrep -f "[s]tart_cluster.sh" >/dev/null' 2>/dev/null; then log "a launcher is already running on Studio 1: stopping it first (clean slate)"; kill_launcher; fi
  # earlier passes' trace files move aside (the new runner processes create fresh, empty ones; the old ones are never written again)
  for n in 1 2; do on "$n" 'cd ~/exo-r1-traces && for f in trace_rank*.bin tap_rank*.bin; do [ -f "$f" ] && mv "$f" "$f.prev-$(date +%H%M%S)"; done; rm -f ENABLE HOOK TAP; true' 2>/dev/null; done
  local before1 before2 after1 after2
  before1=$(s1 'grep -c "\[R1\] instrumentation installed" ~/exo.log 2>/dev/null || echo 0' | tail -1)
  before2=$(s2 'grep -c "\[R1\] instrumentation installed" ~/exo.log 2>/dev/null || echo 0' | tail -1)

  s1 "rm -f ~/r1_launch.log; cd ~/repos/exo && nohup env ${envs[*]} ./start_cluster.sh > ~/r1_launch.log 2>&1 < /dev/null &" || { log "ABORT: could not start the launcher"; return 4; }
  local t0 el running last state=starting
  t0=$(date +%s)
  while :; do
    sleep 20
    el=$(( $(date +%s) - t0 ))
    running=$(s1 'pgrep -f "[s]tart_cluster.sh" >/dev/null && echo yes || echo no' 2>/dev/null)
    last=$(s1 'tail -1 ~/r1_launch.log 2>/dev/null | cut -c1-140' 2>/dev/null)
    log "  [${el}s] launcher running=$running | ${last}"
    # a held launcher never exits (it keeps exo's ssh sessions open), so READY in its log is the signal
    if [ "$hold" = 1 ] && s1 'grep -q "READY (2/2)" ~/r1_launch.log' 2>/dev/null; then state=ready; break; fi
    if [ "$running" = no ]; then state=finished; break; fi
    if [ "$el" -ge "$TIMEOUT" ]; then state=timeout; break; fi
  done
  s1 'cat ~/r1_launch.log' > "$OUT/launcher.log" 2>/dev/null
  local ready
  ready=$(grep -c "READY (2/2)" "$OUT/launcher.log" 2>/dev/null); ready=${ready:-0}
  log "launcher $state after $(( $(date +%s) - t0 ))s; READY (2/2) lines: $ready"
  if [ "$state" = timeout ] || [ "$ready" -lt 1 ]; then
    if [ "$state" = timeout ]; then log "launcher timed out: stopping it so a retry cannot overlap with it"; kill_launcher; fi
    log "LAUNCH FAILED [$ch]: tail of launcher log:"; tail -25 "$OUT/launcher.log" | while IFS= read -r l; do log "   | $l"; done
    s1 'tail -60 ~/exo.log' > "$OUT/exo_s1_tail.log" 2>/dev/null; s2 'tail -60 ~/exo.log' > "$OUT/exo_s2_tail.log" 2>/dev/null
    return 5
  fi

  # which address answers? LAN first (fast); the Tailscale IP is a DERP-relayed fallback (a few MB/s, fine for chat requests)
  local API_FOUND="" cand
  for cand in "http://$S1_IP:52415" "http://100.91.246.26:52415"; do
    if curl -s -m 8 -o /dev/null -w '%{http_code}' "$cand/state" 2>/dev/null | grep -q 200; then API_FOUND="$cand"; break; fi
  done
  if [ -z "$API_FOUND" ]; then log "LAUNCH FAILED [$ch]: the exo API answers on neither the LAN address nor the Tailscale IP"; return 6; fi
  API="$API_FOUND"; echo "$API" > "$R1_VAULT/api_url"; log "exo API reachable at $API"

  # the API must show two ready runners and must answer a generation
  python3 - "$API" <<'PY' || { log "LAUNCH FAILED [$ch]: /state shows fewer than 2 ready runners"; return 6; }
import json, sys, urllib.request
st = json.load(urllib.request.urlopen(sys.argv[1] + "/state", timeout=20))
ready = sum(1 for v in (st.get("runners") or {}).values() if "RunnerReady" in v or "RunnerRunning" in v)
print("ready runners:", ready)
sys.exit(0 if ready >= 2 else 1)
PY
  python3 "$R1_BIN/r1_ping.py" "$API" "$MODEL" 2>&1 | while IFS= read -r l; do log "  $l"; done
  [ "${PIPESTATUS[0]}" = 0 ] || { log "LAUNCH FAILED [$ch]: ping did not answer"; return 7; }

  # the instrumentation line must have appeared on BOTH ranks since this launch
  after1=$(s1 'grep -c "\[R1\] instrumentation installed" ~/exo.log 2>/dev/null || echo 0' | tail -1)
  after2=$(s2 'grep -c "\[R1\] instrumentation installed" ~/exo.log 2>/dev/null || echo 0' | tail -1)
  log "instrumentation installs: S1 $before1 -> $after1, S2 $before2 -> $after2"
  s1 'grep "\[R1\]" ~/exo.log | tail -2' >> "$OUT/r1_install.txt" 2>/dev/null; s2 'grep "\[R1\]" ~/exo.log | tail -2' >> "$OUT/r1_install.txt" 2>/dev/null
  echo "$ch" > "$R1_VAULT/channel_$TAG"
  if [ "${after1:-0}" -le "${before1:-0}" ] || [ "${after2:-0}" -le "${before2:-0}" ]; then log "WARN: instrumentation install line not seen on both ranks (trace/hook phases will be skipped)"; return 8; fi
  log "LAUNCH $TAG OK [$ch]"
  return 0
}

rc=5
for ch in $CHANNELS; do
  launch_once "$ch"; rc=$?
  if [ "$rc" = 0 ] || [ "$rc" = 8 ]; then exit "$rc"; fi
  log "launch $TAG over channel $ch failed (rc=$rc)"
  [ "$rc" = 3 ] && exit 3                     # Qwen4 still up: never keep trying
  kill_launcher                                # a held or half-started launcher must not overlap the next attempt
done
exit "$rc"
