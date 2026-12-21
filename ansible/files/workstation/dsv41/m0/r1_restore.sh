#!/usr/bin/env bash
# Put both Studios back to their normal state and PROVE the Qwen4 lanes generate. Idempotent and safe at any time
# (also when nothing was paused: then it only verifies). Callers: the window's exit trap, the rig watcher and the dead-man timer;
# a lock serialises them so a late graceful shutdown can never kill a freshly restarted Qwen4 server.
#   r1_restore.sh [--no-wait]
# Per Studio, in this order:
#   1. stop any launcher still deploying (a running start_cluster.sh would SIGTERM the restored Qwen4: its shutdown pattern matches '.exo/models')
#   2. stop the cluster lane (graceful helper, then by pid, then the screen session) -- only if it is really up
#   3. wired collector back to 0 (the launcher leaves it at 1), flags/burner/sampler gone, the guard's cron line removed
#   4. hold file removed, Qwen4 started; re-issued every minute until it answers
set -u
source "$(dirname "$0")/r1_env.sh"
WAIT=1; KEEP_EXO=0
for a in "$@"; do case "$a" in --no-wait) WAIT=0;; --keep-exo) KEEP_EXO=1;; esac; done

exec 9> /tmp/r1_restore.lock
if ! flock -w 1500 9; then log "RESTORE: could not take the lock within 25 min"; exit 3; fi
log "RESTORE start (wait=$WAIT)"

# --keep-exo MUST leave start_cluster.sh alive: with EXO_LAUNCH_HOLD_SESSION=1 it holds the ssh sessions that the
# cluster's Thunderbolt (192.168.201.x) channel needs -- killing it left exo alive but unable to jaccl-connect.
stop_helpers() {
  if [ "$KEEP_EXO" = 1 ]; then
    on "$1" 'for p in "[m]aturin develop" "[u]v sync" "[n]pm run build" "[b]urner.py" "[b]allast.py" "[m]emwatch.sh"; do pkill -TERM -f "$p" 2>/dev/null; done; rm -f ~/exo-r1-traces/ENABLE ~/exo-r1-traces/HOOK; sleep 1; true'
  else
    on "$1" 'for p in "[s]tart_cluster.sh" "[m]aturin develop" "[u]v sync" "[n]pm run build" "[b]urner.py" "[b]allast.py" "[m]emwatch.sh"; do pkill -TERM -f "$p" 2>/dev/null; done; rm -f ~/exo-r1-traces/ENABLE ~/exo-r1-traces/HOOK; sleep 1; true'
  fi
}
for n in 1 2; do stop_helpers "$n" || log "WARN: could not stop helpers on Studio $n"; done

if [ "$KEEP_EXO" = 1 ]; then
  log "KEEP_EXO: leaving the cluster lane process running (idle: no instance; the next window uses POST /instance/swap)"
else
for n in 1 2; do
  if exo_running "$n"; then
    log "Studio $n: cluster lane is running; graceful shutdown (helper shipped over stdin, no pattern text in argv)"
    # the helper sits on each Studio (copied there by the preflight); run from a file so the call also works through the Studio 2 fallback.
    # Its patterns cannot match this argv (no 'python', no 'exo.main'); the stdin variant stays the documented form for the launcher itself.
    on "$n" 'bash ~/exo-r1-traces/bin/exo_graceful_shutdown.sh 20' 2>&1 | tail -3 | while read -r l; do log "  S$n: $l"; done
    sleep 2
    if exo_running "$n"; then
      log "Studio $n: STILL RUNNING after the graceful stop; escalating by pid and the screen session"
      on "$n" 'kill -KILL $(lsof -ti:52415,52416 2>/dev/null) 2>/dev/null; pkill -KILL -f "[v]env/bin/python -m exo" 2>/dev/null; screen -S exorun -X quit 2>/dev/null; sleep 6; true'
      if exo_running "$n"; then log "Studio $n: CLUSTER LANE SURVIVED SIGKILL; the node is wedged and needs a reboot (sudo fdesetup authrestart is allowed)"; else log "Studio $n: cluster lane gone after escalation"; fi
    fi
  else
    log "Studio $n: cluster lane not running (nothing to stop)"
  fi
done
fi

for n in 1 2; do
  log "Studio $n: $(on "$n" 'sudo -n /usr/sbin/sysctl iogpu.disable_wired_collector=0 >/dev/null 2>&1; echo "iogpu.disable_wired_collector=$(sysctl -n iogpu.disable_wired_collector) wired_limit_mb=$(sysctl -n iogpu.wired_limit_mb)"')"
  on "$n" 'crontab -l 2>/dev/null | grep -v R1-LOCAL-GUARD > /tmp/r1_cron_new; if [ -s /tmp/r1_cron_new ]; then crontab /tmp/r1_cron_new; else crontab -r 2>/dev/null; fi; rm -f /tmp/r1_cron_new; echo "guard cron lines left: $(crontab -l 2>/dev/null | grep -c R1-LOCAL-GUARD)"' | while read -r l; do log "  S$n: $l"; done
  on "$n" 'rm -f ~/.exo/hold-local-llm' || log "WARN: could not remove the hold on Studio $n"
done
log "holds removed on both Studios"
# the vault pulls/archive may have been frozen (SIGSTOP) to keep the link clear for the window: resume them (a no-op when they are running)
systemctl --user kill --signal=SIGCONT dsv41-pull.service dsv41-pull-m0.service dsv41-archive.service >/dev/null 2>&1 || true
log "vault pulls/archive resumed (SIGCONT)"

start_q4() { on "$1" 'nohup bash ~/bin/studio-llm.sh >> ~/Library/Logs/studio-llm.cron.log 2>&1 < /dev/null &' || log "WARN: could not issue the Qwen4 start on Studio $1"; }
for n in 1 2; do start_q4 "$n"; done
[ "$WAIT" = 0 ] && { log "RESTORE issued (not waiting)"; exit 0; }

gen_ok() { # one real 8-token generation on the Qwen4 lane of Studio N, naming the model the lane is pinned to
  # (a wrong name is a logged HTTP 404 that the lane report counts and alerts on: never probe with a placeholder id)
  local mid body
  if [ "$1" = 1 ]; then mid=$(curl -s -m 10 "http://$S1_IP:$Q4_PORT/v1/models" 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"][0]["id"])' 2>/dev/null)
  else mid=$(s2 "curl -s -m 10 http://127.0.0.1:$Q4_PORT/v1/models" 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"][0]["id"])' 2>/dev/null); fi
  [ -n "$mid" ] || return 1
  body="{\"model\":\"$mid\",\"messages\":[{\"role\":\"user\",\"content\":\"Say OK.\"}],\"max_tokens\":8,\"temperature\":0}"
  if [ "$1" = 1 ]; then curl -s -m 90 -H 'Content-Type: application/json' -d "$body" "http://$S1_IP:$Q4_PORT/v1/chat/completions" 2>/dev/null | grep -q '"choices"'
  else s2 "curl -s -m 90 -H 'Content-Type: application/json' -d '$body' http://127.0.0.1:$Q4_PORT/v1/chat/completions 2>/dev/null | grep -q choices"; fi
}
ok1=0; ok2=0; rig2=""; started=$(date +%s)
for i in $(seq 1 60); do   # up to ~10 minutes
  [ "$ok1" = 1 ] || { [ "$(q4_up 1)" = 200 ] && ok1=1; }
  [ "$ok2" = 1 ] || { [ "$(q4_up 2)" = 200 ] && ok2=1; }
  [ "$ok1" = 1 ] && [ "$ok2" = 1 ] && break
  if [ "$ok2" = 0 ]; then   # a game rig on Studio 2 legitimately keeps its lane down: report it, do not fight it
    rig2=$(s2 '$HOME/bin/studio-llm-rig-check.sh 2>&1; echo "rc=$?"' 2>/dev/null | tr '\n' ' ')
    case "$rig2" in *"rc=1"*|*"rc=2"*) [ "$ok1" = 1 ] && break;; *) rig2="";; esac
  fi
  if [ $(( $(date +%s) - started )) -ge 120 ] && [ $(( i % 6 )) = 0 ]; then   # nudge once a minute after the first two
    [ "$ok1" = 1 ] || { log "  Studio 1 lane not answering yet; re-issuing the start"; start_q4 1; }
    [ "$ok2" = 1 ] || [ -n "$rig2" ] || { log "  Studio 2 lane not answering yet; re-issuing the start"; start_q4 2; }
  fi
  sleep 10
done
g1=0; g2=0
# /v1/models answers while the model is still warming, so the generation probe retries for up to 3 minutes before it counts as a failure
for _ in $(seq 1 18); do
  [ "$ok1" = 1 ] && [ "$g1" = 0 ] && gen_ok 1 && g1=1
  [ "$ok2" = 1 ] && [ "$g2" = 0 ] && gen_ok 2 && g2=1
  { [ "$ok1" = 0 ] || [ "$g1" = 1 ]; } && { [ "$ok2" = 0 ] || [ "$g2" = 1 ]; } && break
  sleep 10
done
log "RESTORE result: Studio1 qwen4 up=$ok1 generates=$g1 | Studio2 qwen4 up=$ok2 generates=$g2 (rig check S2: ${rig2:-clear})"
for n in 1 2; do log "  after: Studio $n $(on "$n" 'echo "collector=$(sysctl -n iogpu.disable_wired_collector) holds=$(ls ~/.exo 2>/dev/null | grep -c hold-local) exo_listening=$(lsof -nP -iTCP:52415 -sTCP:LISTEN 2>/dev/null | wc -l | tr -d " ")"')"; done
if [ "$g1" = 1 ] && { [ "$g2" = 1 ] || [ -n "$rig2" ]; }; then exit 0; fi
log "RESTORE INCOMPLETE: a Qwen4 lane is not generating; see ~/Library/Logs/studio-llm.cron.log on the Studio"
exit 1
