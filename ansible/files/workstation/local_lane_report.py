#!/usr/bin/env python3
"""Local-lane report: fetches each Studio's server log + stamp, combines it with Hermes state.db, and writes
  (a) a human summary for the PRIMARY node (stdout, and ~/.hermes/cache/local-lane-server-summary.txt with ALERT lines for the health cron)
  (b) Prometheus textfile metrics (one file, every node-scoped series carries node="studio-N") for Grafana, per the standing rule that
      alerts originate in Grafana.
Read-only. Bars are the multi-day acceptance bars agreed with Adam/Fable; every bar prints PASS / FAIL / NO-DATA.

Nodes: studio-1 (macstudio-m4-1, the production lane) and studio-2 (macstudio-m4-2, behind the rig-first guard: it is DELIBERATELY down while a
game rig runs, so its bars never go in the summary file the health cron greps). A node that cannot be read emits NO series, so its
report_timestamp_seconds goes stale and its own report_stale alert fires; it never blanks the other node.

Liveness lives elsewhere (ansible/files/workstation/studio-llm-probe.py, every minute); this report is the slow, heavy one: latency, cache,
errors, disk, swap.
Usage: local_lane_report.py [--hours 24] [--prom /path/to/file.prom] [--host macstudio-m4-1]"""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter

NODES = [
    # node label, ssh host, tailnet address
    ("studio-1", "macstudio-m4-1", "100.91.246.26"),
    ("studio-2", "macstudio-m4-2", "100.66.38.13"),
]

ap = argparse.ArgumentParser()
ap.add_argument("--hours", type=float, default=24)
ap.add_argument(
    "--prom", default="/var/lib/prometheus/node-exporter/hermes_local_lane.prom"
)  # node_exporter textfile dir -> VictoriaMetrics -> Grafana
ap.add_argument("--host", default="macstudio-m4-1", help="the primary node: its bars form the human summary")
args = ap.parse_args()
H = args.hours
now = time.time()
since = now - H * 3600
RS = (
    now - 6 * 3600
)  # 'recent' window for alerting: the 24 h counters keep already-fixed history (e.g. this morning's 500s) alive for a day

ts_re = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
started_re = re.compile(r"Prefill started: .*?class=(interactive|background) queue_wait=([\d.]+)s")
prefill = re.compile(r"Prefill completed: .*?prompt_tokens=(\d+)\s+cached_tokens=(\d+)\s+elapsed=([\d.]+)s")
decode = re.compile(r"Decode completed: .*?generated_tokens=(\d+)\s+elapsed=([\d.]+)s\s+rate=([\d.]+) tok/s")


def ts(line):
    m = ts_re.match(line)
    return time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) if m else None


def pct(vals, p):
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(len(vals) * p))] if vals else None


def ssh(host, cmd, timeout=60):
    try:
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def collect(host, ip):
    """Everything the server side can tell about one node, or None when the node cannot be read at all."""
    log_text = ssh(host, "tail -n 60000 ~/Library/Logs/studio-llm.log", 90)
    if (
        not log_text.strip()
    ):  # one missed ssh would leave this node's timestamp 12 h old (reports run every 6 h; the alert fires at 9 h)
        time.sleep(5)
        log_text = ssh(host, "tail -n 60000 ~/Library/Logs/studio-llm.log", 90)
    if not log_text.strip():
        return None
    d = {"host": host}
    stamp = {}
    try:
        stamp = json.loads(ssh(host, "cat ~/llm/run/stamp.json 2>/dev/null"))
    except ValueError:
        pass
    d["stamp"] = stamp
    health = {}
    try:
        health = json.loads(
            subprocess.run(
                ["curl", "-s", "-m", "10", f"http://{ip}:52600/health"], capture_output=True, text=True
            ).stdout
        )
    except (OSError, ValueError):
        pass
    d["health"] = health
    sysinfo = ssh(
        host,
        "sysctl -n iogpu.wired_limit_mb; sysctl -n vm.swapusage | sed 's/.*used = \\([0-9.]*\\)M.*/\\1/'; df -g /Users | awk 'NR==2{print $4}'; "
        "ps -o rss= -p $(pgrep -f 'mlx_vlm.server.*52600' | head -1)",
    ).split()
    d["wired"], d["swap_mb"], d["free_gb"], d["rss_kb"] = (sysinfo + ["", "", "", ""])[:4]

    iwait_6h, bwait_6h = [], []  # queue waits (s) of interactive / background requests in the last 6 h
    rows_p, rows_d = [], []
    errs = Counter()
    n404 = n500 = n503 = loads = req = 0
    n404r = n500r = n503r = loadsr = 0
    for line in log_text.split("\n"):
        t = ts(line)
        if "Loading model:" in line:
            loads += 1
            if t is not None and t >= RS:
                loadsr += 1
        if t is not None and t < since:
            continue
        m = started_re.search(line)
        if m and t and t >= RS:
            (iwait_6h if m.group(1) == "interactive" else bwait_6h).append(float(m.group(2)))
        m = prefill.search(line)
        if m and t:
            rows_p.append((t, int(m.group(1)), int(m.group(2)), float(m.group(3))))
        m = decode.search(line)
        if m and t:
            rows_d.append((t, int(m.group(1)), float(m.group(2)), float(m.group(3))))
        if 'POST /v1/chat/completions HTTP/1.1" 404' in line:
            n404 += 1
            if t is not None and t >= RS:
                n404r += 1
        if 'POST /v1/chat/completions HTTP/1.1" 500' in line:
            n500 += 1
            if t is not None and t >= RS:
                n500r += 1
        if "Admission refused:" in line:
            n503 += 1
            if t is not None and t >= RS:
                n503r += 1
        if "Request completed" in line:
            req += 1
        if "APCAdmissionError" in line or "cannot fit the APC" in line:
            errs["apc_admission"] += 1
        if "Insufficient Memory" in line:
            errs["metal_oom"] += 1
        if "Traceback" in line:
            errs["traceback"] += 1
        if "unsupported reasoning_effort" in line or "Unexpected reasoning effort" in line:
            errs["bad_effort"] += 1

    big = [r for r in rows_p if r[1] >= 4000]
    # continuation = a big request whose prompt is only slightly larger than one of the last 12 big requests
    cont = []
    recent = []
    for r in big:
        hit = None
        for prev in reversed(recent[-12:]):
            if 0 < r[1] - prev[1] <= 3000:
                hit = prev
                break
        if hit:
            cont.append((r, hit))
        recent.append(r)
    cont_r = [(r, prev) for r, prev in cont if r[0] >= RS]
    d.update(
        req=req,
        n404=n404,
        n500=n500,
        n503=n503,
        loads=loads,
        n404r=n404r,
        n500r=n500r,
        n503r=n503r,
        loadsr=loadsr,
        errs=errs,
        iwait_6h=iwait_6h,
        bwait_6h=bwait_6h,
        cont=cont,
        cont_r=cont_r,
        served=sum(1 for r, prev in cont if r[2] >= 0.8 * prev[1]),
        cache_hit=(sum(1 for r, prev in cont if r[2] >= 0.8 * prev[1]) / len(cont)) if cont else None,
        cache_hit_r=(sum(1 for r, prev in cont_r if r[2] >= 0.8 * prev[1]) / len(cont_r)) if cont_r else None,
        decode_long=[x[3] for x in rows_d if x[1] >= 150],  # ignore tiny completions
        prefill_cold=[(p[1] / p[3]) for p in rows_p if p[2] < 100 and p[1] >= 4000 and p[3] > 0],
        ttft_big=[r[3] for r in big],
    )
    return d


results = {}
for node, host, ip in NODES:
    results[node] = collect(host, ip)
primary_node = next((n for n, h, _ in NODES if h == args.host), NODES[0][0])
P = results[primary_node]
if P is None:
    print(f"LOCAL LANE REPORT: cannot read the primary node {args.host}; nothing written", file=sys.stderr)
    sys.exit(1)

# ---------- client side (Hermes state.db): not node-scoped, both Studios count as local (:52600) ----------
db = os.path.expanduser("~/.hermes/state.db")
con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
LOCAL = "(billing_provider IN ('studio-mlx', 'studio-mlx-2') OR billing_base_url LIKE '%:52600%')"
per_task = {}
for task, loc, tot in con.execute(
    # LOCAL is a module constant (no input reaches the SQL text); the only variable, `since`, is bound as a parameter
    f"SELECT COALESCE(task,'(main)'), SUM(CASE WHEN {LOCAL} THEN api_call_count ELSE 0 END), SUM(api_call_count) "  # noqa: S608
    "FROM session_model_usage WHERE last_seen >= ? GROUP BY 1",
    (since,),
):
    per_task[task] = (loc or 0, tot or 0)
lane_tasks = ("background_review", "memory_extraction", "session_search")

# ---------- bars (primary node only) ----------
bars = []


def bar(name, ok, detail):
    bars.append((name, "NO-DATA" if ok is None else ("PASS" if ok else "FAIL"), detail))


P_wired, P_swap, P_free = P["wired"], P["swap_mb"], P["free_gb"]
for t in lane_tasks:
    loc, tot = per_task.get(t, (0, 0))
    bar(
        f"{t}: local share >= 90% and >= 1 call", (None if tot == 0 else (loc / tot >= 0.9)), f"{loc}/{tot} calls local"
    )
bar(
    "real big-prompt cache hit on tool-loop continuations >= 80% (n>=20)",
    (None if len(P["cont"]) < 20 else P["cache_hit"] >= 0.8),
    f"{P['served']}/{len(P['cont'])} continuations served from cache" if P["cont"] else "no continuations in window",
)
dl, pc = P["decode_long"], P["prefill_cold"]
bar(
    "decode p5 >= 30 tok/s on completions >= 150 tokens",
    (None if len(dl) < 10 else pct(dl, 0.05) >= 30),
    f"p5={pct(dl, 0.05):.1f} p50={pct(dl, 0.5):.1f} n={len(dl)}" if dl else "no long completions",
)
bar(
    "cold big-prompt prefill p50 >= 400 tok/s",
    (None if len(pc) < 5 else pct(pc, 0.5) >= 400),
    f"p50={pct(pc, 0.5):.0f} p5={pct(pc, 0.05):.0f} n={len(pc)}" if pc else "no cold big prompts",
)
bar("no refused model names (HTTP 404)", P["n404"] == 0, f"{P['n404']} x 404")
bar(
    "no server errors (500s, APC admission, Metal OOM, bad effort)",
    (P["n500"] == 0 and not P["errs"]),
    f"500s={P['n500']} {dict(P['errs'])}",
)
bar("no unplanned model reloads", P["loads"] <= 1, f"{P['loads']} 'Loading model' lines in the log tail")
bar(
    "model loaded and ready",
    bool(P["health"].get("model_ready")),
    str(P["health"].get("loaded_model", "?")).split("--")[-1],
)
bar("wired limit is 120000", (P_wired == "120000") if P_wired else None, f"wired={P_wired or '?'}")
bar("disk free >= 40 GB", (int(P_free) >= 40) if P_free.isdigit() else None, f"{P_free or '?'} GB free")
bar(
    "swap in use < 2 GB",
    (float(P_swap) < 2048) if P_swap.replace(".", "", 1).isdigit() else None,
    f"{P_swap or '?'} MB",
)
bar(
    "runtime stamp present",
    bool(P["stamp"]),
    f"fork {P['stamp'].get('fork_version', '?')} started {P['stamp'].get('started', '?')}",
)

lines = [f"LOCAL LANE REPORT  window={H:g}h  host={args.host}  requests_completed={P['req']}"]
lines += [f"  [{s:7s}] {n}: {d}" for n, s, d in bars]
alerts = [f"ALERT {n}: {d}" for n, s, d in bars if s == "FAIL"]
summary = "\n".join(lines + alerts)
print(summary)
for node, _host, _ip in NODES:
    if node != primary_node:
        r = results[node]
        print(
            f"  ({node}: {'unreadable' if r is None else str(r['req']) + ' requests, ready=' + str(bool(r['health'].get('model_ready')))})"
        )
open(os.path.expanduser("~/.hermes/cache/local-lane-server-summary.txt"), "w").write(summary + "\n")

# ---------- prometheus textfile ----------
_types = {}


def m(name, val, labels=""):
    # exposition format: no empty '{}', one # HELP and one # TYPE per metric name, samples grouped under them
    if val is None:
        return
    _types.setdefault(name, []).append(f"hermes_local_lane_{name}" + (f"{{{labels}}}" if labels else "") + f" {val}")


def lab(node, extra=""):
    return f'node="{node}"' + (f",{extra}" if extra else "")


for node, _, _ in NODES:
    r = results[node]
    if r is None:
        continue  # no series at all: this node's report_timestamp goes stale and its report_stale alert fires
    dl, pc = r["decode_long"], r["prefill_cold"]
    ttft = r["ttft_big"]
    iw = r["iwait_6h"]
    free, swap = r["free_gb"], r["swap_mb"]
    m("up", 1 if r["health"].get("model_ready") else 0, lab(node))
    m("requests_completed", r["req"], lab(node, f'window_hours="{H:g}"'))
    m("cache_hit_ratio", None if r["cache_hit"] is None else round(r["cache_hit"], 4), lab(node))
    m("cache_continuations", len(r["cont"]), lab(node))
    m("cache_hit_ratio_6h", None if r["cache_hit_r"] is None else round(r["cache_hit_r"], 4), lab(node))
    m("cache_continuations_6h", len(r["cont_r"]), lab(node))
    m("decode_tok_s", None if not dl else round(pct(dl, 0.05), 2), lab(node, 'quantile="0.05"'))
    m("decode_tok_s", None if not dl else round(pct(dl, 0.5), 2), lab(node, 'quantile="0.5"'))
    m("prefill_cold_tok_s", None if not pc else round(pct(pc, 0.5), 1), lab(node, 'quantile="0.5"'))
    m("prefill_big_seconds", None if not ttft else round(pct(ttft, 0.95), 2), lab(node, 'quantile="0.95"'))
    m("http_404", r["n404"], lab(node))
    m("http_500", r["n500"], lab(node))
    m("model_reloads", r["loads"], lab(node))
    m("interactive_wait_seconds_6h", None if not iw else round(pct(iw, 0.9), 1), lab(node, 'quantile="0.9"'))
    m("interactive_wait_seconds_6h", None if not iw else round(max(iw), 1), lab(node, 'quantile="1"'))
    m("interactive_requests_6h", len(iw), lab(node))
    m("background_requests_6h", len(r["bwait_6h"]), lab(node))
    m("http_404_6h", r["n404r"], lab(node))
    m("http_500_6h", r["n500r"], lab(node))
    m("admission_refused", r["n503"], lab(node))
    m("admission_refused_6h", r["n503r"], lab(node))
    m("model_reloads_6h", r["loadsr"], lab(node))
    m("disk_free_gb", int(free) if free.isdigit() else None, lab(node))
    m("swap_used_mb", float(swap) if swap.replace(".", "", 1).isdigit() else None, lab(node))
    m("report_timestamp_seconds", int(now), lab(node))
for t in lane_tasks:  # Hermes client side: not a property of one Studio
    loc, tot = per_task.get(t, (0, 0))
    m("task_calls", loc, f'task="{t}",where="local"')
    m("task_calls", tot - loc, f'task="{t}",where="cloud"')
m("bars_failed", sum(1 for _, s, _ in bars if s == "FAIL"), lab(primary_node))
m("bars_no_data", sum(1 for _, s, _ in bars if s == "NO-DATA"), lab(primary_node))
HELP = {
    "up": "1 when the Studio local lane reports a loaded, ready model (6-hourly sample; liveness alerts use hermes_lane_probe_up).",
    "requests_completed": "Chat requests completed in the report window.",
    "cache_hit_ratio": "Share of tool-loop continuation requests served from the prefix cache (>=80% of the earlier prompt cached).",
    "cache_continuations": "Tool-loop continuation requests seen in the window (the denominator of cache_hit_ratio).",
    "decode_tok_s": "Decode speed of completions >=150 tokens, by quantile.",
    "prefill_cold_tok_s": "Prefill speed of uncached prompts >=4000 tokens, by quantile.",
    "prefill_big_seconds": "Prefill time of prompts >=4000 tokens, by quantile.",
    "cache_hit_ratio_6h": "Same as cache_hit_ratio over the last 6 hours (used for alerting).",
    "cache_continuations_6h": "Tool-loop continuations in the last 6 hours.",
    "http_404_6h": "HTTP 404 model_not_found in the last 6 hours.",
    "http_500_6h": "HTTP 500 in the last 6 hours.",
    "admission_refused": "Admission cap refusals (HTTP 503 at_capacity) in the report window.",
    "admission_refused_6h": "Admission cap refusals (HTTP 503 at_capacity) in the last 6 hours.",
    "model_reloads_6h": "Model loads in the last 6 hours (a planned deploy is one; every rig stop/start on Studio 2 is one).",
    "interactive_wait_seconds_6h": "Time a user's streaming request waited for a slot before its prefill started, last 6 h, by quantile.",
    "interactive_requests_6h": "Streaming (interactive) requests started in the last 6 hours.",
    "background_requests_6h": "Non-streaming (background) requests started in the last 6 hours.",
    "http_404": "Chat requests refused because they named a model other than the pinned one.",
    "http_500": "Chat requests that failed with a server error.",
    "model_reloads": "'Loading model' lines in the log tail (more than one means an unplanned reload).",
    "task_calls": "Hermes aux/agent calls by task and where they were served.",
    "disk_free_gb": "Free disk on the Studio models volume.",
    "swap_used_mb": "Swap in use on the Studio.",
    "bars_failed": "Acceptance bars currently FAILing (primary node).",
    "bars_no_data": "Acceptance bars with not enough data to judge (primary node).",
    "report_timestamp_seconds": "Unix time this node's report was generated (alert when stale).",
}
out = []
for name, samples in _types.items():
    out.append(f"# HELP hermes_local_lane_{name} {HELP.get(name, name)}")
    out.append(f"# TYPE hermes_local_lane_{name} gauge")
    out.extend(samples)
tmp = args.prom + ".tmp"
with open(tmp, "w") as fh:
    fh.write("\n".join(out) + "\n")
os.chmod(tmp, 0o644)
os.replace(tmp, args.prom)
sys.exit(0)
