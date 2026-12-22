#!/usr/bin/env bash
# Common definitions for the DSv4.1 R1 window scripts. Source me; do not execute.
# The workstation drives everything; the Studios are only reached over ssh.
# shellcheck disable=SC2034,SC2088
# SC2034: sourced library, the variables are read by the scripts that source it.
# SC2088: VENV_PY's tilde is expanded on the Studio, where the command string runs.

R1_VAULT=/mnt/vault/dsv41-1214-m0/window
R1_BIN="$HOME/.hermes/scripts/dsv41/m0"
S1_IP=192.168.86.77                       # Studio 1 on the LAN (fast, 0.5 s ssh)
SSH_BASE=(-o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=20 -o ServerAliveCountMax=3)
s1() { ssh "${SSH_BASE[@]}" -o HostKeyAlias=macstudio-m4-1 -o IdentitiesOnly=yes -i "$HOME/.ssh/id_mac_fleet" "adam.durham@$S1_IP" "$@"; }
# Studio 2: Tailscale alias (its LAN address is not reachable from here). That path is DERP-relayed and timed out twice on 2026-12-15, so on an
# ssh-level failure (rc 255) the same command is retried through Studio 1 over the Thunderbolt bridge (command passed base64, run by bash).
S1_TO_S2_TB='ssh -i ~/.ssh/id_ed25519_exo_automation -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR 192.168.201.2'
s2() {
  local out rc b64
  out=$(ssh "${SSH_BASE[@]}" macstudio-m4-2 "$@"); rc=$?
  if [ "$rc" -eq 255 ]; then
    b64=$(printf '%s' "$*" | base64 | tr -d '\n')
    out=$(s1 "$S1_TO_S2_TB 'echo $b64 | base64 -d | bash'"); rc=$?
  fi
  [ -n "$out" ] && printf '%s\n' "$out"
  return $rc
}
S1_SSH="ssh -o BatchMode=yes -o ConnectTimeout=10 -o HostKeyAlias=macstudio-m4-1 -o IdentitiesOnly=yes -i $HOME/.ssh/id_mac_fleet adam.durham@$S1_IP"
S2_SSH="ssh -o BatchMode=yes -o ConnectTimeout=10 macstudio-m4-2"
API="http://$S1_IP:52415"                  # the cluster lane
Q4_PORT=52600                              # the Qwen4 lanes
MODEL="LibertAIDAI/DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw"
TRACE_DIR=/Users/adam.durham/exo-r1-traces
BRANCH=${R1_BRANCH:-m0/tap-20261216}      # the streaming window sets R1_BRANCH=stream/engine-20261217
VENV_PY='~/repos/exo/.venv/bin/python'

log() { mkdir -p "$R1_VAULT"; echo "$(date '+%F %T') $*" | tee -a "$R1_VAULT/window.log" >&2; }

# run a command on Studio N (1|2)
on() { local n=$1; shift; if [ "$n" = 1 ]; then s1 "$@"; else s2 "$@"; fi; }

# true when the exo cluster lane is up on Studio N. NOT a bare 'python.*exo' match: the home Qwen4 lane is also
# `venv/bin/python -m exo` (on :52600) and its command line contains '.exo/models', so that pattern matches it and
# the shutdown helper would kill it. The cluster lane is the process listening on 52415 or an exo without --api-port 52600.
exo_running() { on "$1" 'lsof -nP -iTCP:52415 -sTCP:LISTEN >/dev/null 2>&1 || for p in $(pgrep -f "[v]env/bin/python -m exo" 2>/dev/null); do ps -o command= -p "$p" 2>/dev/null | grep -q -- "--api-port 52600" || exit 0; done; exit 1'; }

q4_state() { # print the home lane's /state JSON (exo); empty when the fork lane answers (404) or the lane is down
  if [ "$1" = 1 ]; then curl -s -m 6 "http://$S1_IP:$Q4_PORT/state" 2>/dev/null
  else s2 "curl -s -m 6 http://127.0.0.1:$Q4_PORT/state" 2>/dev/null; fi
}

q4_up() { # HTTP 200 iff the Qwen4 lane answers AND (exo) has a Ready/Running resident runner; fork has no /state so /v1/models is the signal
  local n=$1 code st verdict
  if [ "$n" = 1 ]; then
    code=$(curl -s -m 6 -o /dev/null -w '%{http_code}' "http://$S1_IP:$Q4_PORT/v1/models" 2>/dev/null)
  else
    code=$(s2 "curl -s -m 6 -o /dev/null -w '%{http_code}' http://127.0.0.1:$Q4_PORT/v1/models" 2>/dev/null)
  fi
  code=${code:-000}
  [ "$code" = 200 ] || { echo "$code"; return; }
  st=$(q4_state "$n")
  verdict=$(printf '%s' "$st" | python3 "$R1_BIN/q4_state.py" verdict 2>/dev/null)
  case "$verdict" in
    ready) echo 200 ;;
    loading|noinstance) echo 503 ;;   # exo API is up but the model is not placed/ready yet
    *) echo 200 ;;                    # fork lane (no /state endpoint): /v1/models 200 is its health signal
  esac
}

q4_model_id() { # model id the home lane serves (exo: resident instance's modelId; fork: /v1/models data[0].id)
  local n=$1 st mid
  st=$(q4_state "$n")
  mid=$(printf '%s' "$st" | python3 "$R1_BIN/q4_state.py" model 2>/dev/null)
  if [ -n "$mid" ]; then printf '%s\n' "$mid"; return 0; fi
  if [ "$n" = 1 ]; then curl -s -m 6 "http://$S1_IP:$Q4_PORT/v1/models" 2>/dev/null
  else s2 "curl -s -m 6 http://127.0.0.1:$Q4_PORT/v1/models" 2>/dev/null; fi | python3 -c 'import json,sys
try: print(json.load(sys.stdin)["data"][0]["id"])
except Exception: pass'
}
