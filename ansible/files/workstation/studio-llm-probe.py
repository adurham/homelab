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
S="$HOME/.exo"; L="$HOME/Library/Logs/studio-llm.log"; now=$(date +%s)
age() { m=$(stat -f %m "$1" 2>/dev/null) && echo $((now - m)) || echo -1; }
echo "hold_age=$(age "$S/rig-hold")"
echo "tick_age=$(age "$S/rig-guard-tick")"
echo "hold_local=$([ -f "$S/hold-local-llm" ] && echo 1 || echo 0)"
echo "lock=$([ -d "$S/studio-llm.lock" ] && echo 1 || echo 0)"
pid=$(pgrep -f 'mlx_vlm.server.*52600' | head -1)
echo "procs=$(pgrep -f 'mlx_vlm.server.*52600' | wc -l | tr -d ' ')"
cap=$([ -n "$pid" ] && ps -wwE -p "$pid" 2>/dev/null | tr ' ' '\n' | sed -n 's/^MLX_VLM_ADMISSION_MAX_INFLIGHT=//p' | head -1 || true)
echo "cap=${cap:-0}"
pstart=$([ -n "$pid" ] && ps -o lstart= -p "$pid" 2>/dev/null | tr -s ' ' '_' | sed 's/^_//;s/_$//' || true)
echo "proc_start=${pstart:-none}"
rline=$(grep -aE 'Loading model:|Admission refused:' "$L" 2>/dev/null | tail -1 || true)
if printf '%s' "$rline" | grep -q 'Admission refused:'; then
  rtot=$(printf '%s' "$rline" | sed -n 's/.*refused_total=\([0-9][0-9]*\).*/\1/p')
  echo "refused_total=${rtot:-0}"
  echo "refused_seen=1"
elif printf '%s' "$rline" | grep -q 'Loading model:'; then
  echo "refused_total=0"
  echo "refused_seen=1"
else
  echo "refused_total=-1"
  echo "refused_seen=0"
fi
ifline=$(grep -aE 'Loading model:|Request started:|Request completed:|Request failed:' "$L" 2>/dev/null | tail -1 || true)
infl=$(printf '%s' "$ifline" | sed -n 's/.*in_flight=\([0-9][0-9]*\).*/\1/p')
echo "in_flight=${infl:-0}"
cline=$(grep -a 'Request completed:' "$L" 2>/dev/null | tail -1 | cut -c1-19 || true)
cts=$([ -n "$cline" ] && date -j -f '%Y-%m-%d %H:%M:%S' "$cline" '+%s' 2>/dev/null || echo -1)
if [ "$cts" -ge 0 ] 2>/dev/null; then
  echo "last_completed_age=$((now - cts))"
else
  echo "last_completed_age=-1"
fi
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
    str_state = {}
    for line in out.stdout.splitlines():
        key, _, val = line.partition("=")
        k = key.strip()
        v = val.strip()
        if k == "proc_start":
            str_state[k] = v
        elif k and v.lstrip("-").isdigit():
            state[k] = int(v)
    if not ({"hold_age", "tick_age", "hold_local", "lock", "procs"} <= state.keys()):
        return None
    state.update(str_state)
    return state


def _state_cache_path():
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    return os.path.join(home, "cache", "studio_llm_probe_state.json")


def _load_cache():
    try:
        with open(_state_cache_path(), encoding="utf-8") as fh:
            d = json.load(fh)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(cache):
    path = _state_cache_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cache, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def probe_hermes_local_health(window_s=900):
    """Count recent broken-fallback warnings in agent.log and terminal at_capacity child failures."""
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    now = time.time()
    cutoff = now - window_s
    broken_warnings = 0
    for suffix in ("", ".1"):
        log_path = os.path.join(home, "logs", "agent.log" + suffix)
        if not os.path.isfile(log_path):
            continue
        try:
            with open(log_path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "fallback_providers has no usable routes" not in line:
                        continue
                    ts_str = line[:19]
                    try:
                        ts = time.mktime(time.strptime(ts_str, "%Y-%m-%d %H:%M:%S"))
                    except ValueError:
                        continue
                    if ts >= cutoff:
                        broken_warnings += 1
        except OSError:
            continue

    at_cap_failures = 0
    deleg_dir = os.path.join(home, "cache", "delegation", "live")
    if os.path.isdir(deleg_dir):
        try:
            with os.scandir(deleg_dir) as it:
                for entry in it:
                    if not entry.is_dir():
                        continue
                    try:
                        if entry.stat().st_mtime < cutoff:
                            continue
                    except OSError:
                        continue
                    mpath = os.path.join(entry.path, "manifest.json")
                    if not os.path.isfile(mpath):
                        continue
                    try:
                        manifest = json.load(open(mpath, encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    for task in manifest.get("tasks") or []:
                        if task.get("status") != "failed":
                            continue
                        tlog = task.get("log")
                        if not tlog or not os.path.isfile(tlog):
                            continue
                        try:
                            with open(tlog, encoding="utf-8", errors="replace") as tfh:
                                tfh.seek(max(0, os.path.getsize(tlog) - 4096))
                                tail = tfh.read()
                            if "at_capacity" in tail or "lane at capacity" in tail:
                                at_cap_failures += 1
                        except OSError:
                            continue
        except OSError:
            pass
    return broken_warnings, at_cap_failures


def probe(node, prev_cache=None):
    name, host, ip, guard = node
    http_ok, up = read_health(ip)
    state = read_state(host)
    rows = [("http_ok", http_ok), ("up", up), ("ssh_ok", 0 if state is None else 1), ("guard_expected", guard)]
    cache_entry = dict((prev_cache or {}).get(name) or {})
    if state is not None:
        held = 1 if state["hold_age"] >= 0 else 0
        local = state["hold_local"]
        pstart = str(state.get("proc_start") or "none")
        refused_seen = state.get("refused_seen", 0)
        refused_raw = state.get("refused_total", -1)
        if refused_seen and refused_raw >= 0:
            refused_total = refused_raw
        elif (
            pstart != "none"
            and cache_entry.get("proc_start") == pstart
            and isinstance(cache_entry.get("refused_total"), int)
        ):
            refused_total = cache_entry["refused_total"]
        else:
            refused_total = 0
        if pstart != "none":
            cache_entry = {"proc_start": pstart, "refused_total": refused_total}
        rows += [
            ("rig_hold", held),
            ("hold_local", local),
            ("lane_held", 1 if (held or local) else 0),
            ("server_procs", state["procs"]),
            ("lock_present", state["lock"]),
            ("timestamp_seconds", int(time.time())),
            ("admission_cap", max(0, state.get("cap", 0))),
            ("admission_refused_total", refused_total),
            ("in_flight", max(0, state.get("in_flight", 0))),
        ]
        if state.get("last_completed_age", -1) >= 0:
            rows.append(("last_completed_age_seconds", state["last_completed_age"]))
        if held:
            rows.append(("rig_signal_age_seconds", state["hold_age"]))
        if guard:
            rows.append(("guard_tick_age_seconds", MISSING if state["tick_age"] < 0 else state["tick_age"]))
    return name, rows, cache_entry


HELP = {
    "http_ok": ("gauge", "1 when /health answered 200 (10 s per try, one retry) from the workstation."),
    "up": ("gauge", "1 when /health reports a loaded, ready model."),
    "ssh_ok": (
        "gauge",
        "1 when the Mac's rig/guard state could be read over ssh (0: the Mac is unreachable, which is not the same as the server being down).",
    ),
    "guard_expected": ("gauge", "1 when a rig-first guard runs on this node and its heartbeat must be fresh."),
    "rig_hold": ("gauge", "1 while rig-hold exists: a game rig keeps the lane off on purpose."),
    "hold_local": ("gauge", "1 while hold-local-llm exists: the lane is switched off by hand/ansible."),
    "lane_held": (
        "gauge",
        "1 when the lane is intentionally off (a rig hold or a manual hold); 'down' is then expected.",
    ),
    "server_procs": ("gauge", "Processes matching the mlx_vlm server on :52600."),
    "lock_present": ("gauge", "1 while the launcher's single-flight lock directory exists."),
    "timestamp_seconds": ("gauge", "Unix time of this node's last successful state read (alert when stale)."),
    "admission_cap": ("gauge", "Configured MLX_VLM_ADMISSION_MAX_INFLIGHT on the running server (0 = cap off)."),
    "admission_refused_total": (
        "counter",
        "Monotonic AdmissionMiddleware refusal count since server start (preserved across log rotation).",
    ),
    "in_flight": ("gauge", "Latest in_flight count logged by the server."),
    "last_completed_age_seconds": ("gauge", "Seconds since the last Request completed line in the server log."),
    "rig_signal_age_seconds": (
        "gauge",
        "Seconds since the guard last saw a rig signal (rig-hold mtime); the guard clears the hold after 600 s of quiet.",
    ),
    "guard_tick_age_seconds": (
        "gauge",
        f"Seconds since the rig guard's last completed poll; {MISSING} when its heartbeat file is missing.",
    ),
    "broken_fallback_warnings_15m": (
        "gauge",
        "Count of 'fallback_providers has no usable routes' warnings in agent.log in the last 15 minutes.",
    ),
    "at_capacity_failures_15m": (
        "gauge",
        "Count of delegated child failures ending on HTTP 503 at_capacity in the last 15 minutes.",
    ),
}


def render(results, fleet_rows=()):
    by_metric = {}
    for name, rows in results:
        for metric, val in rows:
            by_metric.setdefault(metric, []).append(f'hermes_lane_probe_{metric}{{node="{name}"}} {val}')
    for metric, val in fleet_rows:
        by_metric.setdefault(metric, []).append(f"hermes_lane_probe_{metric} {val}")
    out = []
    for metric, (mtype, help_text) in HELP.items():
        if metric in by_metric:
            out += [
                f"# HELP hermes_lane_probe_{metric} {help_text}",
                f"# TYPE hermes_lane_probe_{metric} {mtype}",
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
    cache = _load_cache()
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(nodes)) as pool:
        raw_results = list(pool.map(lambda n: probe(n, cache), nodes))
    results = []
    new_cache = dict(cache)
    for name, rows, centry in raw_results:
        results.append((name, rows))
        if centry:
            new_cache[name] = centry
    if not args.print:
        _save_cache(new_cache)
    broken_warnings, at_cap_failures = probe_hermes_local_health()
    fleet_rows = [
        ("broken_fallback_warnings_15m", broken_warnings),
        ("at_capacity_failures_15m", at_cap_failures),
    ]
    text = render(results, fleet_rows)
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
