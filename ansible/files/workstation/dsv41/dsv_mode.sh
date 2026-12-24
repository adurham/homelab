#!/usr/bin/env bash
# dsv-mode: time-share the two Mac Studios between their normal state (the Qwen4 lanes) and the DeepSeek-V4.1-Flash-1214 cluster lane
# (all-resident, both Studios, TP=2 over RDMA, DSpark speculation, uncensor hook ON): 21-22 tok/s on prose, 28-31 on agent traffic, byte-identical to the
# reference runs. Why a switch and not "beside": the resident lane needs ~109 GiB of each Studio's 117 GiB wired budget, and streamed experts beside a live
# Qwen4 measured 12-15 tok/s (BESIDE_RESULT_20261217.md in the vault window dir).
#
#   dsv-mode status                                   what runs now, since when, how long it has been idle
#   dsv-mode on  [--idle MIN=30] [--max-hours H=8] [--step N] [--probe] [--dry-run]
#                pause both Qwen4 lanes (drained, guarded), start the resident lane, enable the hook, arm the watchers
#   dsv-mode off                                      unload the lane (DELETE /instance -> park), restore both Qwen4 lanes and prove they generate
#                                                     (idempotent). Since 2026-12-21 the exo cluster process is left ALIVE and idle (no instance) so the
#                                                     next `on` is a warm POST /instance/swap (~2 min weight load, no cluster launch); cold path unchanged.
#   dsv-mode keep [off]                               make the lane that is up the DEFAULT: the hand-back date is renewed to stay KEEP_AHEAD_H (96) hours ahead, daily at 04:30 and at boot
#                                                     (persistent user timer dsv-mode-keep.timer -> `dsv-mode renew`), so it only ends on `dsv-mode off`, a game rig on Studio 2, a dead lane,
#                                                     or when the workstation has been gone for ~4 days (the Studio-local cron guards then hand back). `on` and `off` reset it.
#   dsv-mode rearm | renew                            (run by the timer) put back any missing watcher; `renew` also extends the cap when keep is on and the API answers
#
# Backstops while the lane is up (each one restores the Qwen4 lanes by itself): the idle watcher (unit dsv-mode-idle: IDLE minutes without a chat request, or the lane
# died), the rig watcher (unit dsv-mode-rig: a game rig on Studio 2 always wins), a workstation dead-man (unit dsv-mode-deadman: MAX-HOURS), and the Studio-local cron
# guard installed by r1_quiesce.sh (survives a dead workstation; MAX-HOURS + 1 h).
set -u
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
R1="$HERE/m0"
export R1_BRANCH="${DSV_BRANCH:-stream/engine-20261217}"
source "$R1/r1_env.sh"
STATE="$HOME/.hermes/dsv-mode"
mkdir -p "$STATE"
NEEDED_GIB=95   # reclaimable memory (free + inactive + speculative) required on BOTH Studios before the lane may start

die() { echo "dsv-mode: $*" >&2; exit 1; }
note() { echo "$(date '+%F %T') [dsv-mode] $*" | tee -a "$STATE/dsv-mode.log" >&2; mkdir -p "$R1_VAULT" && echo "$(date '+%F %T') [dsv-mode] $*" >> "$R1_VAULT/window.log"; }

scp_to() {   # N LOCAL REMOTE   (same options as m0_window.scp_to)
  if [ "$1" = 1 ]; then scp -q -o BatchMode=yes -o HostKeyAlias=macstudio-m4-1 -o IdentitiesOnly=yes -i "$HOME/.ssh/id_mac_fleet" "$2" "adam.durham@$S1_IP:$3"
  else scp -q -o BatchMode=yes "$2" "macstudio-m4-2:$3"; fi
}

write_state() {   # MODE
  printf '{"mode":"%s","since":"%s","idle_min":%s,"max_hours":%s,"api":"%s","model":"%s","branch":"%s"}\n' \
    "$1" "$(date '+%F %T')" "${IDLE_MIN:-0}" "${MAX_HOURS:-0}" "${API_URL:-}" "$MODEL" "$BRANCH" > "$STATE/mode.json"
}

state_field() { jq -r ".$1 // empty" "$STATE/mode.json" 2>/dev/null; }      # was a sed on one-line JSON: broke as soon as extend_deadman.sh rewrote the file with jq (pretty-printed)
state_num() { jq -r ".$1 // empty" "$STATE/mode.json" 2>/dev/null; }          # numeric / boolean fields
state_keep() { jq -r '.keep // false' "$STATE/mode.json" 2>/dev/null || echo false; }
KEEP_AHEAD_H=${KEEP_AHEAD_H:-96}

live_mode() {   # deepseek | qwen | both | exo-idle | down
  local e q1 q2 inst
  e=$(s1 'lsof -nP -iTCP:52415 -sTCP:LISTEN >/dev/null 2>&1 && echo up || echo down' 2>/dev/null | tail -1)
  q1=$(q4_up 1); q2=$(q4_up 2)
  if [ "$e" = up ]; then
    inst=$(curl -s -m 5 "http://$S1_IP:52415/state" 2>/dev/null | python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("instances",{})))' 2>/dev/null)
    if [ "${inst:-0}" -ge 1 ] 2>/dev/null; then
      if [ "$q1" = 200 ] || [ "$q2" = 200 ]; then echo both; else echo deepseek; fi
    elif [ "$q1" = 200 ] && [ "$q2" = 200 ]; then echo exo-idle
    else echo down; fi
  elif [ "$q1" = 200 ] && [ "$q2" = 200 ]; then echo qwen
  else echo down; fi
}

avail_gib() { on "$1" "vm_stat | awk '/page size of/{ps=\$8} /^Pages free/{f=\$3} /^Pages inactive/{i=\$3} /^Pages speculative/{s=\$3} END{printf \"%.0f\", (f+i+s)*ps/1073741824}'"; }

preflight() {   # read-only; prints what is wrong, returns non-zero on any problem
  local ok=0 u rig g h1 h2 rest n mod rd free
  for u in dsv41-stream-window dsv41-m0-window dsv41-stream-beside dsv41-stream-beside2; do
    if systemctl --user is-active --quiet "$u.service" 2>/dev/null; then note "preflight: $u.service is running (a window holds the Studios)"; ok=1; fi
  done
  rig=$(s2 '$HOME/bin/studio-llm-rig-check.sh 2>&1; echo rc=$?' 2>/dev/null | tr '\n' ' ')
  case "$rig" in *"rc=0"*) ;; *) note "preflight: a game rig or a console session is present on Studio 2 ($rig)"; ok=1;; esac
  g=$(s1 "cd ~/repos/exo && git fetch -q origin && echo \$(git rev-parse HEAD) \$(git rev-parse origin/$BRANCH) && grep -q EXPERTS_FACTORY mlx-lm/mlx_lm/models/deepseek_v41/exl3_build.py && echo hook-ok && test -f resources/inference_model_cards/LibertAIDAI--DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw.toml && echo card-ok" 2>/dev/null | tr '\n' ' ')
  read -r h1 h2 rest <<< "$g"
  if [ -z "$h1" ] || [ "$h1" != "$h2" ]; then note "preflight: Studio 1 is not on the pushed $BRANCH ($g)"; ok=1; fi
  case "$g" in *hook-ok*card-ok*) ;; *) note "preflight: the loader hook or the model card is missing on Studio 1"; ok=1;; esac
  for n in 1 2; do
    mod=$(on "$n" "ls ~/.exo/models/LibertAIDAI--DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw/model.safetensors.index.json ~/.exo/models/deepseek-ai--DeepSeek-V4.1-Flash-engram/model-00047-of-00048.safetensors 2>&1 | wc -l")
    [ "$(echo "$mod" | tr -d ' ')" = 2 ] || { note "preflight: Studio $n is missing model files ($mod)"; ok=1; }
    rd=$(on "$n" 'for d in rdma_en1 rdma_en2 rdma_en3 rdma_en4 rdma_en5; do ibv_devinfo -d $d 2>/dev/null | grep -c PORT_ACTIVE; done | paste -sd+ - | bc')
    case "$(echo "$rd" | tr -d ' ')" in ''|0) note "preflight: Studio $n has no active RDMA port"; ok=1;; esac
    free=$(on "$n" "df -g / | awk 'NR==2{print \$4}'" | tr -d ' ')
    [ "${free:-0}" -ge 12 ] 2>/dev/null || { note "preflight: Studio $n has only ${free:-?} GiB free on /"; ok=1; }
  done
  return $ok
}

push_helpers() {
  local n f
  for n in 1 2; do
    on "$n" 'mkdir -p ~/exo-r1-traces/bin'
    scp_to "$n" "$R1/piecrust_edit.npz" exo-r1-traces/abliteration-edit.npz
    for f in "$R1"/remote/*; do scp_to "$n" "$f" "exo-r1-traces/bin/$(basename "$f")"; done
    on "$n" 'chmod +x ~/exo-r1-traces/bin/*.sh'
  done
}

enable_hook() {   # the uncensor hook applies while ~/exo-r1-traces/HOOK exists; prove it ran on both ranks
  local n c1 c2
  for n in 1 2; do on "$n" 'rm -f ~/exo-r1-traces/hook_calls_rank*.txt; touch ~/exo-r1-traces/HOOK'; done
  sleep 1
  python3 "$R1/r1_ping.py" "$API_URL" "$MODEL" >/dev/null 2>&1 || { note "hook check: the ping failed"; return 1; }
  sleep 1
  c1=$(s1 'cat ~/exo-r1-traces/hook_calls_rank*.txt 2>/dev/null | awk "{print \$1}" | head -1')
  c2=$(s2 'cat ~/exo-r1-traces/hook_calls_rank*.txt 2>/dev/null | awk "{print \$1}" | head -1')
  note "hook check: applied calls Studio 1 = ${c1:-none}, Studio 2 = ${c2:-none}"
  [ "${c1:-0}" -ge 1 ] 2>/dev/null && [ "${c2:-0}" -ge 1 ] 2>/dev/null
}

arm_watchers() {
  local t_dead
  systemctl --user reset-failed 'dsv-mode-*' 2>/dev/null
  systemd-run --user --unit=dsv-mode-idle --collect --description="dsv-mode: back to Qwen4 after ${IDLE_MIN} idle minutes" \
    -p StandardOutput=append:"$STATE/idle.out" -p StandardError=append:"$STATE/idle.out" -p WorkingDirectory="$HOME" \
    /usr/bin/bash "$HERE/dsv_mode_idle.sh" "$IDLE_MIN" 60 >/dev/null || note "WARNING: the idle watcher did not start"
  systemd-run --user --unit=dsv-mode-rig --collect --description="dsv-mode: a game rig on Studio 2 wins" \
    -p StandardOutput=append:"$STATE/rig.out" -p StandardError=append:"$STATE/rig.out" -p WorkingDirectory="$HOME" \
    /usr/bin/bash "$R1/r1_rigwatch.sh" 20 >/dev/null || note "WARNING: the rig watcher did not start"
  t_dead=$(( $(date +%s) + MAX_HOURS * 3600 ))
  systemd-run --user --unit=dsv-mode-deadman --collect --description="dsv-mode dead-man: restore the Qwen4 lanes" \
    --on-calendar="$(date -d "@$t_dead" '+%F %T')" --timer-property=AccuracySec=1s \
    -p StandardOutput=append:"$STATE/deadman.out" -p StandardError=append:"$STATE/deadman.out" -p WorkingDirectory="$HOME" \
    /usr/bin/bash "$R1/r1_restore.sh" >/dev/null || note "WARNING: the dead-man timer did not start"
  note "watchers armed: idle ${IDLE_MIN} min, rig watch, dead-man at $(date -d "@$t_dead" '+%F %T')"
}

disarm_watchers() {
  systemctl --user stop dsv-mode-rig.service dsv-mode-deadman.timer dsv-mode-deadman.service 2>/dev/null
  # the idle watcher calls `off` itself and exits afterwards: never stop the caller
  [ -n "${DSV_FROM_WATCHER:-}" ] || systemctl --user stop dsv-mode-idle.service 2>/dev/null
  systemctl --user reset-failed 'dsv-mode-*' 2>/dev/null
  return 0
}

take_lock() { exec 8> "$STATE/lock"; flock -n 8 || die "another dsv-mode command is running"; }

cmd_status() {
  local lm since idle q1 q2 mx
  if exo_decides; then   # one Qwen4 is the state of rest there, which the count of two below would call down
    curl -s -m 5 "http://$S1_IP:52600/residency" | jq -r '"now: exo decides (\(.state)). Loaded: \(if .resident == "home" then "Qwen4 x\(.models.home.instances | length)" elif .resident == "guest" then "DeepSeek" else .resident // "nothing" end). Alerts: \(.alerts)"'
    return
  fi
  lm=$(live_mode); since=$(state_field since)
  q1=$(q4_up 1); q2=$(q4_up 2)
  echo "now: $lm   (state file: $(state_field mode) since ${since:-?})"
  echo "Qwen4 lanes answering: Studio 1 = ${q1:-?}, Studio 2 = ${q2:-?}"
  [ "$lm" = exo-idle ] && echo "exo: API answering on :52415 with NO resident instance (idle; the next window is POST /instance/swap ~2 min)"
  if [ "$lm" = deepseek ] || [ "$lm" = both ]; then
    idle=$(s1 'bash ~/exo-r1-traces/bin/api_idle.sh' 2>/dev/null | tail -1)
    echo "DeepSeek endpoint: $(state_field api)/v1/chat/completions   model: $MODEL"
    echo "idle: $(( ${idle:-0} / 60 )) min (the lane hands back to Qwen4 at $(state_num idle_min) min); watchers: $(systemctl --user is-active dsv-mode-idle.service dsv-mode-rig.service dsv-mode-deadman.timer 2>/dev/null | tr '\n' ' ')"
    mx=$(state_num max_hours)
    if [ -n "$since" ] && [ -n "$mx" ]; then
      echo "hand-back: $(date -d "@$(( $(date -d "$since" +%s) + mx * 3600 ))" '+%a %F %T') (cap ${mx} h); keep: $(state_keep)$([ "$(state_keep)" = true ] && echo " -- renewed to stay ${KEEP_AHEAD_H} h ahead by dsv-mode-keep.timer ($(systemctl --user is-active dsv-mode-keep.timer 2>/dev/null))")"
    fi
  fi
}

# ---- M2 warm path (2026-12-21): the exo cluster API stays alive (idle, no instance) between DeepSeek windows; a window
# opens with POST /instance/swap (place DeepSeek on the already-running cluster: ~2 min weight load, no cluster launch),
# closes with DELETE /instance (park) + r1_restore.sh --keep-exo (Qwen4 back, exo left idle). -------------------------------------
warm_place() {   # place the DeepSeek instance on the running idle cluster via POST /instance/swap
  local api="http://$S1_IP:52415" payload out code
  payload=$(jq -nc --arg m "$MODEL" '{to_model_id:$m, sharding:"Tensor", instance_meta:"MlxJaccl", min_nodes:2, settings:{maxKvTokens:1048576, maxPrefixSessions:4, kvCacheBits:0, maxPrefixBytes:12884901888, defaultRepetitionPenalty:1.0}, wait_unload_s:180, wait_reclaim_s:60, wait_ready_s:1800}')
  out="$STATE/swap_out.json"
  code=$(curl -s -m 1900 -X POST "$api/instance/swap" -H 'Content-Type: application/json' -d "$payload" -o "$out" -w '%{http_code}' 2>/dev/null)
  note "warm place: HTTP ${code:-?} $(jq -c '{ok, seconds, placed: (.placed // {} | {instance_id, seconds}), unload: (.unload // {} | {seconds, reclaim_seconds})}' "$out" 2>/dev/null | head -c 400)"
  [ "${code:-0}" = 200 ] && [ "$(jq -r '.ok // false' "$out" 2>/dev/null)" = true ]
}

warm_unload() {   # DELETE every resident instance via the API, wait until instances=0 and min ram_available >= 60 GiB
  local api="http://$S1_IP:52415" st iid n ram
  st=$(curl -s -m 10 "$api/state" 2>/dev/null) || return 1
  for iid in $(echo "$st" | jq -r '.instances | keys[]' 2>/dev/null); do
    note "unload instance $iid (DELETE /instance/$iid -> park-on-delete)"
    curl -s -m 30 -X DELETE "$api/instance/$iid" -o /dev/null -w '%{http_code}' 2>/dev/null | while read -r c; do note "  DELETE HTTP $c"; done
  done
  local tries=0
  while [ "$tries" -lt 120 ]; do
    tries=$((tries + 1))
    st=$(curl -s -m 5 "$api/state" 2>/dev/null)
    n=$(echo "$st" | jq -r '[.instances | keys[]] | length' 2>/dev/null); n=${n:-1}
    ram=$(echo "$st" | jq -r '[.nodeMemory[].ramAvailable.inBytes] | min // 0' 2>/dev/null | awk '{printf "%d", $1/1073741824}')
    if [ "$n" = 0 ] && [ "${ram:-0}" -ge 60 ]; then note "unloaded: instances=0, min ram_available ${ram} GiB"; return 0; fi
    sleep 1
  done
  note "WARNING: unload wait timed out (instances=${n:-?} ram=${ram:-?} GiB)"
  return 1
}

cmd_on() {
  IDLE_MIN=30; MAX_HOURS=8; STEP=""; PROBE=0; DRY=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --idle) IDLE_MIN=${2:?--idle MIN}; shift 2;;
      --max-hours) MAX_HOURS=${2:?--max-hours H}; shift 2;;
      --step) STEP=${2:?--step N}; shift 2;;
      --probe) PROBE=1; shift;;
      --dry-run) DRY=1; shift;;
      *) die "unknown option $1";;
    esac
  done
  case "$IDLE_MIN$MAX_HOURS" in *[!0-9]*|'') die "--idle and --max-hours take whole numbers";; esac
  take_lock
  local lm rc m1 m2 maxage WARM=0
  lm=$(live_mode)
  if [ "$lm" = deepseek ]; then echo "already on"; cmd_status; return 0; fi
  [ "$lm" = both ] && die "the cluster lane is up next to the Qwen4 lanes (a --beside window?): not touching it"
  # Warm swap (POST /instance/swap onto the idle-warm cluster) is OFF by default: drilled 2026-12-21, the swap
  # stalled at the end of the weight load (jaccl retransmit crawl after fence ~55-60) in 6 of 8 cold-cache tries,
  # costing ~13 min before the watchdog kill; the cold r1_launch path was 7/7. Set DSV_WARM_SWAP=1 to try it.
  [ "$lm" = exo-idle ] && [ "${DSV_WARM_SWAP:-0}" = 1 ] && WARM=1
  note "ON requested: idle ${IDLE_MIN} min, cap ${MAX_HOURS} h, prefill step ${STEP:-default}, branch $BRANCH (live: $lm; path: $([ $WARM = 1 ] && echo warm/swap || echo cold/launch))"
  preflight || die "preflight failed; nothing was paused or changed"
  if [ "$DRY" = 1 ]; then
    echo "dry run: preflight is clean. It would pause both Qwen4 lanes (drain up to 8 min), start the resident lane on $BRANCH, enable the hook, arm idle ${IDLE_MIN} min / cap ${MAX_HOURS} h."
    return 0
  fi
  push_helpers
  write_state switching
  maxage=$(( MAX_HOURS * 3600 + 3600 ))
  if ! bash "$R1/r1_quiesce.sh" "$maxage"; then note "quiesce failed: restoring"; bash "$R1/r1_restore.sh"; write_state qwen; die "could not pause the Qwen4 lanes"; fi
  m1=$(avail_gib 1); m2=$(avail_gib 2)
  note "reclaimable memory after the pause: Studio 1 ${m1:-?} GiB, Studio 2 ${m2:-?} GiB (need ${NEEDED_GIB})"
  if [ "${m1:-0}" -lt "$NEEDED_GIB" ] || [ "${m2:-0}" -lt "$NEEDED_GIB" ]; then
    note "not enough memory came back: restoring"; bash "$R1/r1_restore.sh"; write_state qwen; die "memory did not come back after stopping Qwen4"
  fi
  local envs=() LAUNCHED=0
  [ -n "$STEP" ] && envs+=("EXO_PREFILL_STEP_SIZE=$STEP")
  if [ "$WARM" = 1 ]; then
    if warm_place; then
      LAUNCHED=1
    else
      # A warm swap sometimes stalls at the end of the weight load (jaccl retransmit crawl after fence ~60, then the
      # hang watchdog kills the runner): do not give up -- unload and take the cold r1_launch path instead.
      note "the warm placement failed: unloading the instance and falling back to a cold launch"
      warm_unload || true
      # do NOT run r1_restore here: it brings Qwen4 back and r1_launch refuses to start next to it (rc=3).
      # r1_launch stops any existing launcher/exo itself; Qwen4 is still down from the quiesce above.
    fi
  fi
  if [ "$LAUNCHED" = 0 ]; then
    bash "$R1/r1_launch.sh" BDSV "${envs[@]+"${envs[@]}"}"; rc=$?
    if [ "$rc" != 0 ] && [ "$rc" != 8 ]; then note "the lane did not come up (rc=$rc): restoring"; bash "$R1/r1_restore.sh"; write_state qwen; die "launch failed"; fi
  fi
  API_URL=$(cat "$R1_VAULT/api_url" 2>/dev/null)
  [ -n "$API_URL" ] || API_URL="http://$S1_IP:52415"
  if ! enable_hook; then note "the uncensor hook is not proven on both ranks: restoring"; bash "$R1/r1_restore.sh"; write_state qwen; die "hook not proven"; fi
  s1 'touch ~/exo-r1-traces/DSV_READY'
  arm_watchers
  write_state deepseek
  note "DeepSeek lane is UP at $API_URL (model $MODEL)"
  if [ "$PROBE" = 1 ]; then
    python3 "$R1/stream_probe.py" --api "$API_URL" --model "$MODEL" --out "$STATE/probe" --label serve --salt serve --only prose2,agent1k --timeout 600 2>&1 | tail -4
  fi
  echo "UP: $API_URL/v1/chat/completions  model $MODEL  (returns to Qwen4 after ${IDLE_MIN} idle minutes or ${MAX_HOURS} h; 'dsv-mode off' returns now)"
}

cmd_off() {
  take_lock
  local lm rc=0
  lm=$(live_mode)
  note "OFF requested (live before: $lm)"
  disarm_watchers
  case "$lm" in
    deepseek|both)   # DELETE the instance first (park-on-delete via the API), then the full restore (stops exo, Qwen4 back)
      warm_unload || rc=1
      bash "$R1/r1_restore.sh"; rc=$? ;;
    *)
      bash "$R1/r1_restore.sh"; rc=$? ;;
  esac
  s1 'rm -f ~/exo-r1-traces/DSV_READY ~/exo-r1-traces/HOOK' >/dev/null 2>&1
  write_state qwen
  note "OFF done (restore rc=$rc)"
  return $rc
}

# ---- keep: DeepSeek as the DEFAULT lane (added 2026-12-20) ---------------------------------------------------------------------------------------------------------------
# The watchers are transient user units and vanish when the workstation reboots; the cap would end the lane on a date. `keep` marks the lane as the default (mode.json "keep": true) and a
# persistent user timer (dsv-mode-keep.timer, daily 04:30 + 3 min after boot) runs `dsv-mode renew`: it puts back any missing watcher and, while the API answers, extends the cap so the hand-back
# date stays KEEP_AHEAD_H hours ahead (extend_deadman.sh moves all three places: mode.json, the dead-man timer, the Studio cron guards). If the workstation is gone for ~4 days the Studio-local guards
# hand back by themselves, so the dead-man still means something. `dsv-mode on` and `dsv-mode off` rewrite mode.json, which clears keep: a time-boxed window stays time-boxed.
rearm_body() {   # same units and options as arm_watchers, but timed from the lane's `since` + cap, and only for the ones that are missing
  local idle since max t_dead now
  idle=$(state_num idle_min); idle=${idle:-30}; since=$(state_field since); max=$(state_num max_hours); max=${max:-8}
  t_dead=$(( $(date -d "$since" +%s) + max * 3600 )); now=$(date +%s)
  systemctl --user reset-failed 'dsv-mode-*' 2>/dev/null
  if ! systemctl --user is-active --quiet dsv-mode-idle.service; then
    systemd-run --user --unit=dsv-mode-idle --collect --description="dsv-mode: back to Qwen4 after ${idle} idle minutes" \
      -p StandardOutput=append:"$STATE/idle.out" -p StandardError=append:"$STATE/idle.out" -p WorkingDirectory="$HOME" \
      /usr/bin/bash "$HERE/dsv_mode_idle.sh" "$idle" 60 >/dev/null && note "rearm: idle watcher started" || note "rearm: WARNING: the idle watcher did not start"
  fi
  if ! systemctl --user is-active --quiet dsv-mode-rig.service; then
    systemd-run --user --unit=dsv-mode-rig --collect --description="dsv-mode: a game rig on Studio 2 wins" \
      -p StandardOutput=append:"$STATE/rig.out" -p StandardError=append:"$STATE/rig.out" -p WorkingDirectory="$HOME" \
      /usr/bin/bash "$R1/r1_rigwatch.sh" 20 >/dev/null && note "rearm: rig watcher started" || note "rearm: WARNING: the rig watcher did not start"
  fi
  if ! systemctl --user is-active --quiet dsv-mode-deadman.timer; then
    if [ "$t_dead" -gt $(( now + 120 )) ]; then
      systemd-run --user --unit=dsv-mode-deadman --collect --description="dsv-mode dead-man: restore the Qwen4 lanes" \
        --on-calendar="$(date -d "@$t_dead" '+%F %T')" --timer-property=AccuracySec=1s \
        -p StandardOutput=append:"$STATE/deadman.out" -p StandardError=append:"$STATE/deadman.out" -p WorkingDirectory="$HOME" \
        /usr/bin/bash "$R1/r1_restore.sh" >/dev/null && note "rearm: dead-man timer set for $(date -d "@$t_dead" '+%F %T')" || note "rearm: WARNING: the dead-man timer did not start"
    else
      note "rearm: the cap ran out at $(date -d "@$t_dead" '+%F %T'); the dead-man is not re-armed (the Studio guards own it now)"
    fi
  fi
}

renew_body() {   # caller holds the lock
  local mode lm keep since max age h api
  mode=$(state_field mode)
  [ "$mode" = deepseek ] || { echo "renew: mode is '$mode'; nothing to do"; return 0; }
  lm=$(live_mode)
  if [ "$lm" = qwen ]; then note "renew: the Qwen4 lanes are back (a Studio guard handed back while the workstation was away): state file set to qwen"; write_state qwen; return 0; fi
  [ "$lm" = deepseek ] || { note "renew: the DeepSeek lane is not up (live: $lm); nothing renewed"; return 1; }
  rearm_body
  keep=$(state_keep)
  [ "$keep" = true ] || { echo "renew: keep is off; the cap stands"; return 0; }
  api=$(state_field api); api=${api:-http://$S1_IP:52415}
  [ "$(curl -s -m 30 -o /dev/null -w '%{http_code}' "$api/v1/models" 2>/dev/null)" = 200 ] || { note "renew: the API does not answer 200; the cap is NOT extended"; return 1; }
  since=$(state_field since); max=$(state_num max_hours)
  age=$(( ( $(date +%s) - $(date -d "$since" +%s) + 3599 ) / 3600 ))
  h=$(( age + KEEP_AHEAD_H ))
  if [ "$h" -le "${max:-0}" ]; then echo "renew: the cap (${max} h) already covers the lane's age (${age} h) + ${KEEP_AHEAD_H} h"; return 0; fi
  if [ "${DSV_RENEW_DRY:-0}" = 1 ]; then note "renew (dry run): would extend the cap ${max} h -> ${h} h"; return 0; fi
  note "renew: the lane is ${age} h old; cap ${max} h -> ${h} h"
  bash "$HERE/extend_deadman.sh" "$h" 2>&1 | tail -n 6 | while IFS= read -r l; do note "  $l"; done
  return "${PIPESTATUS[0]}"
}

cmd_keep() {   # dsv-mode keep [on|off]
  local lm
  take_lock
  lm=$(live_mode)
  case "${1:-on}" in
    on)
      [ "$lm" = deepseek ] || die "keep: DeepSeek is not the live mode ($lm); run 'dsv-mode on' first"
      jq '.keep=true' "$STATE/mode.json" > "$STATE/mode.json.new" && mv "$STATE/mode.json.new" "$STATE/mode.json" || die "keep: could not write mode.json"
      note "KEEP on: DeepSeek is the default lane; the hand-back date is renewed to stay ${KEEP_AHEAD_H} h ahead (dsv-mode-keep.timer: daily 04:30 and at boot). 'dsv-mode keep off' or 'dsv-mode off' ends it."
      renew_body ;;
    off)
      jq '.keep=false' "$STATE/mode.json" > "$STATE/mode.json.new" && mv "$STATE/mode.json.new" "$STATE/mode.json" || die "keep: could not write mode.json"
      note "KEEP off: the current cap ($(state_num max_hours) h from the lane's start) stands" ;;
    *) die "usage: dsv-mode keep [on|off]" ;;
  esac
}

cmd_rearm() {
  take_lock
  [ "$(state_field mode)" = deepseek ] || { echo "rearm: mode is not deepseek; nothing to do"; return 0; }
  [ "$(live_mode)" = deepseek ] || die "rearm: the DeepSeek lane is not up"
  rearm_body
  echo "rearm: units: $(systemctl --user is-active dsv-mode-idle.service dsv-mode-rig.service dsv-mode-deadman.timer | tr '\n' ' ')"
}

cmd_renew() {
  [ "$(state_field mode)" = deepseek ] || { echo "renew: mode is not deepseek; nothing to do"; return 0; }
  for _ in 1 2 3 4 5 6 7 8 9 10; do [ "$(live_mode)" = deepseek ] && break; sleep 30; done    # after a boot the network and ssh may need a few minutes; no lock is held while waiting
  take_lock
  renew_body
}

# Since exo loads DeepSeek itself (its residency controller, 2026-12-23) a window would tear down a lane that needs none: `on` stops Qwen4 on both Studios, and
# the restore waits for two Qwen4 instances where one is the state of rest. With the old build nothing answers there, and everything works as before.
exo_decides() { [ "$(curl -s -m 5 -o /dev/null -w '%{http_code}' "http://$S1_IP:52600/residency" 2>/dev/null)" = 200 ]; }
case "${1:-}" in
  on|off|keep|rearm|renew)
    if [ "${DSV_MODE_FORCE:-0}" != 1 ] && exo_decides; then
      case "$1" in renew|rearm) echo "$1: exo loads DeepSeek itself; nothing to do"; exit 0;; esac      # the daily timer
      die "exo on :52600 loads and unloads DeepSeek itself, on request: nothing to do here (now: curl -X POST http://$S1_IP:52600/residency/load/guest, back: .../load/home, see: .../residency)"
    fi;;
esac

case "${1:-}" in
  status) cmd_status;;
  on) shift; cmd_on "$@";;
  off) cmd_off;;
  keep) shift; cmd_keep "$@";;
  rearm) cmd_rearm;;
  renew) cmd_renew;;
  *) sed -n '2,/^set -u$/{/^set -u$/!p}' "$0" | sed 's/^# \{0,1\}//'; exit 1;;
esac
