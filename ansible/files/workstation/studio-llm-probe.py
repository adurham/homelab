#!/usr/bin/env python3
"""Studio local-LLM lane probe: a COLLECTOR, not an alerter (alerts live in Grafana). Runs every minute on amd-workstation, the only box that
can reach the Studios' tailnet addresses (vm-01 cannot), and writes one node_exporter textfile for VictoriaMetrics.

Per node it takes ONE ssh state read plus ONE direct /health request (the path Hermes itself uses) and reports:
  up / http_ok            does the server answer and is its model ready
  ssh_ok                  could the Mac be read at all (an unreachable Mac is not the same thing as a down server)
  rig_hold / lane_held    a rig (or a manual hold) intentionally keeps the lane off: "down" is then correct, not an outage
  rig_signal_age_seconds  age of rig-hold's mtime = time since the guard last saw a rig signal; the guard clears the hold after 600 s of quiet,
                          so a hold older than that means the guard is not clearing it
  guard_tick_age_seconds  age of rig-guard-tick (the guard's per-poll heartbeat); 999999 when the file is missing, never "no series"
  server_procs / lock_present / timestamp_seconds (written only when that node's state read succeeded)

Owns its own metric names (hermes_lane_probe_*): the 6-hourly local_lane_report.py file must never emit the same name, or the textfile collector
sees a duplicate and can drop both files. Atomic write (tmp + rename). One node failing never blanks another.

Usage: studio-llm-probe.py [--prom FILE] [--print]      env LANE_PROBE_NODES='[["name","ssh-host","ip",guard_expected], ...]' overrides NODES (tests)
"""

import argparse
import concurrent.futures
import http.client
import json
import os
import subprocess
import sys
import time

PROM = "/var/lib/prometheus/node-exporter/hermes_lane_probe.prom"
PORT = 52600
# name, ssh host, tailnet address, guard_expected (1 = a rig-first guard runs there and its heartbeat must be fresh)
NODES = [
    ("studio-1", "macstudio-m4-1", "100.91.246.26", 0),
    ("studio-2", "macstudio-m4-2", "100.66.38.13", 1),
]
MISSING = 999999

# Runs on the Mac (BSD stat/pgrep). Prints key=value lines; nothing here can change state.
REMOTE = r"""
S="$HOME/.exo"; now=$(date +%s)
age() { m=$(stat -f %m "$1" 2>/dev/null) && echo $((now - m)) || echo -1; }
echo "hold_age=$(age "$S/rig-hold")"
echo "tick_age=$(age "$S/rig-guard-tick")"
echo "hold_local=$([ -f "$S/hold-local-llm" ] && echo 1 || echo 0)"
echo "lock=$([ -d "$S/studio-llm.lock" ] && echo 1 || echo 0)"
echo "procs=$(pgrep -f 'mlx_vlm.server.*52600' | wc -l | tr -d ' ')"
"""


def read_health(ip):
    """(http_ok, model_ready) from /health. Studio 2's /health sometimes answers in 9 s while the server is busy (measured: 1 request in 30,
    median 0.18 s; Studio 1 never), so a 4 s budget reported a healthy node as down. 10 s per try, one retry on a hard failure."""
    for attempt in (1, 2):
        try:
            conn = http.client.HTTPConnection(ip, PORT, timeout=10)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            body = resp.read(65536)
            conn.close()
            if resp.status != 200:
                return 1, 0
            return 1, 1 if json.loads(body).get("model_ready") else 0
        except (OSError, ValueError, http.client.HTTPException):
            if attempt == 2:
                return 0, 0
            time.sleep(1)
    return 0, 0


def read_state(host):
    """dict of the remote key=value lines, or None when the Mac cannot be read."""
    try:
        out = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                "-o",
                "ServerAliveInterval=5",
                "-o",
                "ServerAliveCountMax=2",
                host,
                REMOTE,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    state = {}
    for line in out.stdout.splitlines():
        key, _, val = line.partition("=")
        if key and val.lstrip("-").isdigit():
            state[key.strip()] = int(val)
    return state if {"hold_age", "tick_age", "hold_local", "lock", "procs"} <= state.keys() else None


def probe(node):
    name, host, ip, guard = node
    http_ok, up = read_health(ip)
    state = read_state(host)
    rows = [("http_ok", http_ok), ("up", up), ("ssh_ok", 0 if state is None else 1), ("guard_expected", guard)]
    if state is not None:
        held = 1 if state["hold_age"] >= 0 else 0
        local = state["hold_local"]
        rows += [
            ("rig_hold", held),
            ("hold_local", local),
            ("lane_held", 1 if (held or local) else 0),
            ("server_procs", state["procs"]),
            ("lock_present", state["lock"]),
            ("timestamp_seconds", int(time.time())),
        ]
        if held:
            rows.append(("rig_signal_age_seconds", state["hold_age"]))
        if guard:
            rows.append(("guard_tick_age_seconds", MISSING if state["tick_age"] < 0 else state["tick_age"]))
    return name, rows


HELP = {
    "http_ok": "1 when /health answered 200 (10 s per try, one retry) from the workstation.",
    "up": "1 when /health reports a loaded, ready model.",
    "ssh_ok": "1 when the Mac's rig/guard state could be read over ssh (0: the Mac is unreachable, which is not the same as the server being down).",
    "guard_expected": "1 when a rig-first guard runs on this node and its heartbeat must be fresh.",
    "rig_hold": "1 while rig-hold exists: a game rig keeps the lane off on purpose.",
    "hold_local": "1 while hold-local-llm exists: the lane is switched off by hand/ansible.",
    "lane_held": "1 when the lane is intentionally off (a rig hold or a manual hold); 'down' is then expected.",
    "server_procs": "Processes matching the mlx_vlm server on :52600.",
    "lock_present": "1 while the launcher's single-flight lock directory exists.",
    "timestamp_seconds": "Unix time of this node's last successful state read (alert when stale).",
    "rig_signal_age_seconds": "Seconds since the guard last saw a rig signal (rig-hold mtime); the guard clears the hold after 600 s of quiet.",
    "guard_tick_age_seconds": f"Seconds since the rig guard's last completed poll; {MISSING} when its heartbeat file is missing.",
}


def render(results):
    by_metric = {}
    for name, rows in results:
        for metric, val in rows:
            by_metric.setdefault(metric, []).append(f'hermes_lane_probe_{metric}{{node="{name}"}} {val}')
    out = []
    for metric in HELP:
        if metric in by_metric:
            out += [
                f"# HELP hermes_lane_probe_{metric} {HELP[metric]}",
                f"# TYPE hermes_lane_probe_{metric} gauge",
                *by_metric[metric],
            ]
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prom", default=PROM)
    ap.add_argument("--print", action="store_true", help="print the metrics instead of writing the file")
    args = ap.parse_args()
    nodes = (
        [tuple(n) for n in json.loads(os.environ["LANE_PROBE_NODES"])] if os.environ.get("LANE_PROBE_NODES") else NODES
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(nodes)) as pool:
        results = list(pool.map(probe, nodes))
    text = render(results)
    if args.print:
        sys.stdout.write(text)
        return 0
    tmp = args.prom + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, args.prom)
    return 0


if __name__ == "__main__":
    sys.exit(main())
