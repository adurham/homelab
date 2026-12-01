#!/usr/bin/env bash
# Managed by Ansible — roles/media_ingest. Do not edit by hand.
#
# The source client can hang inside a dead upstream connection while the
# process — and systemd's "active" — stay up: the poll loop keeps ticking and
# writes a fresh heartbeat, so heartbeat age alone misses it. The collector now
# exports media_ingest_collector_connected (1 only when catch_up succeeded and
# the client is attached), and that is the primary signal here.
set -uo pipefail

UNIT=media-ingest-collector.service
PROM=/var/lib/media-ingest-metrics/media_ingest_collector.prom
LOG=/var/log/media-ingest/watchdog.log
STRIKE=/run/media-ingest-collector-watchdog.strikes
STALE_S=240   # heartbeat is written every ~60s; 4x that is unambiguously dead

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >>"$LOG"; }

metric() { awk -v k="$1" '$1==k {print $2}' "$PROM" 2>/dev/null; }

hb=$(metric media_ingest_collector_heartbeat_timestamp_seconds)
conn=$(metric media_ingest_collector_connected)
now=$(date +%s)

if [ -z "${hb:-}" ]; then
  log "no heartbeat metric at $PROM — restarting $UNIT"
  systemctl restart "$UNIT"
  rm -f "$STRIKE"
  exit 0
fi

age=$(( now - hb ))
if [ "$age" -gt "$STALE_S" ]; then
  log "heartbeat stale ${age}s (> ${STALE_S}s) — restarting $UNIT"
  systemctl restart "$UNIT"
  rm -f "$STRIKE"
  exit 0
fi

# A restart in progress writes no gauge yet: give it one cycle before judging.
if [ "${conn:-1}" = "0" ]; then
  n=$(cat "$STRIKE" 2>/dev/null || echo 0)
  n=$(( n + 1 ))
  echo "$n" >"$STRIKE"
  if [ "$n" -ge 2 ]; then
    log "client not attached on two consecutive checks (heartbeat ${age}s) — restarting $UNIT"
    systemctl restart "$UNIT"
    rm -f "$STRIKE"
  else
    log "client not attached (check ${n}/2, heartbeat ${age}s) — watching"
  fi
  exit 0
fi

rm -f "$STRIKE"
