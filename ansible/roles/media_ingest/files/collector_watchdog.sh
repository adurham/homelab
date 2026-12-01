#!/usr/bin/env bash
# Managed by Ansible — roles/media_ingest. Do not edit by hand.
#
# The source client can hang inside a dead upstream connection while the
# process — and systemd's idea of "active" — stay put. Delivery then stops
# silently: no log lines, no updates, no restart. The heartbeat metric is only
# written after a successful catch_up, so a stale heartbeat (or a lost socket)
# means the live path is dead even though the unit looks fine.
set -uo pipefail

UNIT=media-ingest-collector.service
PROM=/var/lib/media-ingest-metrics/media_ingest_collector.prom
LOG=/var/log/media-ingest/watchdog.log
STRIKE=/run/media-ingest-collector-watchdog.strikes
STALE_S=240   # heartbeat is written every ~60s; 4x that is unambiguously dead

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >>"$LOG"; }

hb=$(awk '/media_ingest_collector_heartbeat_timestamp_seconds/ {print int($2)}' "$PROM" 2>/dev/null)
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

pid=$(systemctl show -p MainPID --value "$UNIT" 2>/dev/null)
sock=0
if [ -n "${pid:-}" ] && [ "${pid:-0}" != "0" ]; then
  sock=$(ss -tnp state established 2>/dev/null | grep -c "pid=$pid,")
fi

if [ "$sock" -eq 0 ]; then
  n=$(cat "$STRIKE" 2>/dev/null || echo 0)
  n=$(( n + 1 ))
  echo "$n" >"$STRIKE"
  if [ "$n" -ge 2 ]; then
    log "no upstream socket on two consecutive checks (heartbeat ${age}s) — restarting $UNIT"
    systemctl restart "$UNIT"
    rm -f "$STRIKE"
  else
    log "no upstream socket (check ${n}/2, heartbeat ${age}s) — watching"
  fi
  exit 0
fi

rm -f "$STRIKE"
