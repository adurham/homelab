#!/usr/bin/env python3
"""Local-lane report: fetches each Studio's server log + stamp, combines it with Hermes state.db, and writes
  (a) a human summary for the PRIMARY node (stdout, and ~/.hermes/cache/local-lane-server-summary.txt with ALERT lines for the health cron)
  (b) Prometheus textfile metrics (one file, every node-scoped series carries node="studio-N") for Grafana, per the standing rule that
      alerts originate in Grafana.
Read-only. Bars are the multi-day acceptance bars agreed with Adam/Fable; every bar prints PASS / FAIL / NO-DATA.

Dual backend (the lane on :52600 is either the mlx_vlm fork or the exo CLUSTER; detected over HTTP):
  fork  GET /health (model_ready); latency/cache/error stats parsed from the fork's structured log lines.
  exo   ONE 2-node exo cluster behind the Studio 1 master API (Studio 2 is a --no-api worker): GET /state + /v1/models
        + /metrics are read ONCE from the master (NODES[0] / LOCAL_LANE_MASTER_IP). Cluster ready = the pinned model is
        listed and master /state holds >=2 ready instances (runners Ready/Running) on >=2 distinct nodes. Per node, up =
        cluster ready AND that node's ssh probe shows its exo process running (server_procs > 0): the worker has no API
        of its own, so its up must not go 0 in a healthy cluster. backend/http_ok/exo_* are cluster-wide values from the
        master API repeated per node label (metric names/contract unchanged). Exo stats come from the real exo
        counters/histograms, not log greps:
          exo_generation_requests_total, exo_chunk_events_total{kind=ErrorChunk} (failed generations; the closest
          equivalent of HTTP 500s - exo writes no HTTP access log), exo_tool_call_parse_failures_total,
          exo_prefix_cache_hits_total{hit_kind=none|partial|exact}, exo_generation_tps / exo_prompt_tps histograms.
        exo counters are cumulative since the exo process started. This report stores one /metrics snapshot per run in
        ~/.hermes/cache/local_lane_report_exo.json so the 24 h and 6 h windows are real deltas between snapshots; when no
        snapshot brackets a window and the exo process started inside it, the cumulative counters are used; otherwise the
        windowed series is omitted (no fabricated numbers). exo has no HTTP-404 counter, no per-request queue-wait or
        interactive/background split and no TTFT histogram: http_404*, interactive_wait_seconds_6h,
        interactive_requests_6h, background_requests_6h and prefill_big_seconds are omitted on exo (bars NO-DATA) rather
        than guessed. exo model loads are counted from the 'warming up inference for instance:' log line; in an exo that loads its
        models on request (GET /residency answers, since 2026-12-23) only models that went down by themselves are counted, and it
        is "ready" when its controller works and a model serves or is being loaded: one Qwen4 instance is its state of rest.
        New exo-only metrics: tool_parse_failures[_6h], queue_deferrals[_6h] (log 'deferring task' lines); every node
        now also emits backend (0 unknown, 1 fork, 2 exo).

Nodes: studio-1 (macstudio-m4-1, the production lane) and studio-2 (macstudio-m4-2, behind the rig-first guard: it is DELIBERATELY down while a
game rig runs, so its bars never go in the summary file the health cron greps). A node that cannot be read emits NO series, so its
report_timestamp_seconds goes stale and its own report_stale alert fires; it never blanks the other node.

Liveness lives elsewhere (ansible/files/workstation/studio-llm-probe.py, every minute); this report is the slow, heavy one: latency, cache,
errors, disk, swap.
Usage: local_lane_report.py [--hours 24] [--prom /path/to/file.prom] [--host macstudio-m4-1] [--state-db PATH] [--summary PATH] [--cache PATH]"""

import argparse
import http.client
import json
import math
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
PORT = 52600
EXO_MODEL_ID = os.environ.get("LOCAL_LANE_EXO_MODEL_ID", "mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL")
EXO_MIN_INSTANCES = int(os.environ.get("LOCAL_LANE_EXO_MIN_INSTANCES", "2"))
EXO_MIN_NODES = int(os.environ.get("LOCAL_LANE_EXO_MIN_NODES", "2"))
BACKEND_CODE = {None: 0, "unknown": 0, "fork": 1, "exo": 2}
DEFAULT_STATE_DB = os.path.expanduser("~/.hermes/state.db")
DEFAULT_SUMMARY = os.path.expanduser("~/.hermes/cache/local-lane-server-summary.txt")
DEFAULT_CACHE = os.path.expanduser("~/.hermes/cache/local_lane_report_exo.json")

ts_re = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
exo_ts_re = re.compile(r"^\[\s*(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
ansi_re = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
started_re = re.compile(r"Prefill started: .*?class=(interactive|background) queue_wait=([\d.]+)s")
prefill = re.compile(r"Prefill completed: .*?prompt_tokens=(\d+)\s+cached_tokens=(\d+)\s+elapsed=([\d.]+)s")
decode = re.compile(r"Decode completed: .*?generated_tokens=(\d+)\s+elapsed=([\d.]+)s\s+rate=([\d.]+) tok/s")
launched_re = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) studio-exo-llm: launched exo pid ")
prom_sample_re = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+(\S+)(?:\s+\S+)?$")
prom_label_re = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')


def strip_ansi(line):
    return ansi_re.sub("", line)


def _parse_ts(text):
    try:
        return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None


def ts(line):
    m = ts_re.match(line)
    return _parse_ts(m.group(1)) if m else None


def line_ts(line):
    """Timestamp of a fork line (YYYY-MM-DD ...) or an exo loguru line ([ YYYY-MM-DD ...)."""
    s = strip_ansi(line)
    m = ts_re.match(s)
    if m:
        return _parse_ts(m.group(1))
    m = exo_ts_re.match(s)
    if m:
        return _parse_ts(m.group(1))
    return None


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


def http_get(ip, port, path, timeout=10):
    """(status, body_text) from a GET; (0, '') on connection error."""
    try:
        conn = http.client.HTTPConnection(ip, port, timeout=timeout)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read(2_000_000)
        conn.close()
        return resp.status, body.decode("utf-8", "replace")
    except (OSError, http.client.HTTPException):
        return 0, ""


def _json_dict(text):
    try:
        doc = json.loads(text)
    except (ValueError, TypeError):
        return None
    return doc if isinstance(doc, dict) else None


# ---------- exo /state + /metrics interpretation (shared shape with studio-llm-probe.py) ----------


def exo_instance_infos(inst):
    if not isinstance(inst, dict):
        return
    body = None
    for key in ("MlxRingInstance", "MlxJacclInstance"):
        if isinstance(inst.get(key), dict):
            body = inst[key]
            break
    if body is None and isinstance(inst.get("shardAssignments"), dict):
        body = inst
    if body is None:
        return
    assignments = body.get("shardAssignments") or body.get("shard_assignments") or {}
    if not isinstance(assignments, dict):
        return
    model_id = assignments.get("modelId") or assignments.get("model_id")
    runner_map = assignments.get("runnerToShard") or assignments.get("runner_to_shard") or {}
    runner_ids = list(runner_map.keys()) if isinstance(runner_map, dict) else []
    node_map = assignments.get("nodeToRunner") or assignments.get("node_to_runner") or {}
    node_ids = set(node_map.keys()) if isinstance(node_map, dict) else set()
    yield model_id, runner_ids, node_ids


def runner_up(status):
    return isinstance(status, dict) and ("RunnerReady" in status or "RunnerRunning" in status)


def exo_residency(ip, port=PORT):
    """What an exo that loads its models on request says of itself (GET /residency); None for one that doesn't."""
    status, text = http_get(ip, port, "/residency")
    said = _json_dict(text) if status == 200 else None
    return said if said is not None and "resident" in said and "state" in said else None


def exo_health(state, ip, port=PORT):
    """Synthesize the fork's /health shape from exo /state + /v1/models for the report's health consumers.

    An exo that loads its models on request is ready when its controller works and a model serves or is being loaded.

    Cluster semantics: model_ready requires >=EXO_MIN_INSTANCES (2) ready instances of the pinned model on >=2 distinct
    nodes (nodeToRunner keys; instance ids when node ids are absent).
    """
    status, text = http_get(ip, port, "/v1/models")
    ids = set()
    if status == 200:
        doc = _json_dict(text)
        if doc is not None:
            for entry in doc.get("data") or []:
                if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                    ids.add(entry["id"])
    instances = state.get("instances") or {}
    runners = state.get("runners") or {}
    ready_instances = 0
    ready_nodes = set()
    first_model = ""
    if isinstance(instances, dict) and isinstance(runners, dict):
        for iid, inst in instances.items():
            for model_id, runner_ids, node_ids in exo_instance_infos(inst):
                if model_id and not first_model:
                    first_model = model_id
                if model_id != EXO_MODEL_ID:
                    continue
                if runner_ids and all(runner_up(runners.get(r)) for r in runner_ids):
                    ready_instances += 1
                    ready_nodes |= (node_ids or {"inst:%s" % iid})
    model_listed = EXO_MODEL_ID in ids
    cluster_ready = bool(
        model_listed and ready_instances >= EXO_MIN_INSTANCES and len(ready_nodes) >= EXO_MIN_NODES
    )
    health = {
        "model_ready": cluster_ready,
        "model_listed": model_listed,
        "loaded_model": EXO_MODEL_ID if model_listed else first_model,
    }
    if cluster_ready and not model_listed:
        health["loaded_model"] = EXO_MODEL_ID
    said = exo_residency(ip, port)
    if said is not None:
        busy = said["state"] in ("starting", "moving", "paused")
        health["model_ready"] = said.get("beatSecondsAgo", 0) <= 60 and (bool(said["resident"]) or busy)
        health["loaded_model"] = said["models"][said["resident"]]["modelId"] if said["resident"] else f"none ({said['state']})"
        health["on_request"] = True
        # DeepSeek fills both Studios while it is loaded, and macOS swaps out about 10 GB for it. By design, and gone when it goes
        health["swaps_by_design"] = said["resident"] != "home"
    return health


def parse_prom_text(text):
    """Prometheus text exposition -> {metric_name: [(labels_dict, float_value), ...]}."""
    metrics = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = prom_sample_re.match(line)
        if not m:
            continue
        name, label_str, val_str = m.group(1), m.group(2), m.group(3)
        labels = {}
        if label_str:
            for lm in prom_label_re.finditer(label_str):
                labels[lm.group(1)] = lm.group(2)
        try:
            val = float(val_str)
        except ValueError:
            continue
        metrics.setdefault(name, []).append((labels, val))
    return metrics


def prom_sum(metrics, name, **want_labels):
    total = 0.0
    for labels, val in (metrics.get(name) or []):
        if all(labels.get(k) == v for k, v in want_labels.items()):
            total += val
    return total


def prom_hist(metrics, base, **want_labels):
    """Histogram -> {"buckets": [[le_str, cumulative_count], ...], "count": n, "sum": s} (aggregated over the other labels)."""
    bucket_map = {}
    for labels, val in (metrics.get(base + "_bucket") or []):
        le = labels.get("le")
        if le is None or any(labels.get(k) != v for k, v in want_labels.items()):
            continue
        bucket_map[le] = bucket_map.get(le, 0.0) + val
    buckets = []
    for le, count in sorted(bucket_map.items(), key=lambda kv: _le_value(kv[0])):
        buckets.append([le, count])
    return {
        "buckets": buckets,
        "count": prom_sum(metrics, base + "_count", **want_labels),
        "sum": prom_sum(metrics, base + "_sum", **want_labels),
    }


def _le_value(le):
    try:
        return float(le)
    except ValueError:
        return float("inf")


def hist_quantile(hist, q):
    """Approximate quantile from a Prometheus histogram snapshot (same linear interpolation as histogram_quantile)."""
    if not hist:
        return None
    count = hist.get("count")
    if not isinstance(count, (int, float)) or count <= 0:
        return None
    buckets = hist.get("buckets") or []
    rank = q * count
    prev_le = 0.0
    prev_c = 0.0
    for le_str, c in buckets:
        le = _le_value(le_str)
        if math.isinf(le):
            return prev_le
        if c >= rank:
            if c == prev_c:
                return le
            frac = (rank - prev_c) / (c - prev_c)
            return prev_le + (le - prev_le) * frac
        prev_le, prev_c = le, c
    return prev_le


def exo_make_snapshot(metrics, now, proc_started_ts=None):
    """Extract the scalar counters and histograms the report needs from parsed /metrics."""
    scalars = {
        "requests_total": prom_sum(metrics, "exo_generation_requests_total"),
        "prompt_tokens_total": prom_sum(metrics, "exo_prompt_tokens_total"),
        "generation_tokens_total": prom_sum(metrics, "exo_generation_tokens_total"),
        # speeds and cache hits are Qwen4's alone: DeepSeek, loaded on request in the same exo, has other ones (21-31 tok/s is normal there)
        "cache_none": prom_sum(metrics, "exo_prefix_cache_hits_total", hit_kind="none", model_id=EXO_MODEL_ID),
        "cache_partial": prom_sum(metrics, "exo_prefix_cache_hits_total", hit_kind="partial", model_id=EXO_MODEL_ID),
        "cache_exact": prom_sum(metrics, "exo_prefix_cache_hits_total", hit_kind="exact", model_id=EXO_MODEL_ID),
        "error_chunks_total": prom_sum(metrics, "exo_chunk_events_total", kind="ErrorChunk"),
        "tool_parse_failures_total": prom_sum(metrics, "exo_tool_call_parse_failures_total"),
    }
    return {
        "ts": now,
        "proc_started_ts": proc_started_ts,
        "scalars": scalars,
        "hists": {
            "generation_tps": prom_hist(metrics, "exo_generation_tps", model_id=EXO_MODEL_ID),
            "prompt_tps": prom_hist(metrics, "exo_prompt_tps", model_id=EXO_MODEL_ID),
        },
    }


def _usable_snapshot(prev, proc_started_ts):
    if not isinstance(prev, dict):
        return None
    prev_start = prev.get("proc_started_ts")
    if prev_start is not None and proc_started_ts is not None and prev_start != proc_started_ts:
        return None  # snapshot from a previous exo process: its counters refer to another lifetime
    return prev


def _snapshot_near(snapshots, target_ts, tolerance_s=4 * 3600):
    best = None
    best_diff = None
    for snap in snapshots or []:
        if not isinstance(snap, dict):
            continue
        t = snap.get("ts")
        if not isinstance(t, (int, float)):
            continue
        diff = abs(t - target_ts)
        if diff <= tolerance_s and (best_diff is None or diff < best_diff):
            best, best_diff = snap, diff
    return best


def _window_scalar(cur, prev, key, target_ts, proc_started_ts):
    prev = _usable_snapshot(prev, proc_started_ts)
    if prev is not None:
        prev_val = (prev.get("scalars") or {}).get(key)
        if isinstance(prev_val, (int, float)) and cur is not None:
            if cur >= prev_val:
                return cur - prev_val
            # exo restarted between snapshots: the counter is a fresh lifetime, usable only if it started inside the window
            if proc_started_ts is not None and proc_started_ts >= target_ts:
                return cur
            return None
    if cur is None:
        return None
    if proc_started_ts is not None and proc_started_ts >= target_ts:
        return cur
    return None


def _window_hist(cur, prev, key, target_ts, proc_started_ts):
    if not cur:
        return None
    prev = _usable_snapshot(prev, proc_started_ts)
    if prev is not None:
        old = (prev.get("hists") or {}).get(key)
        if isinstance(old, dict) and isinstance(old.get("count"), (int, float)):
            if cur.get("count", 0) >= old["count"]:
                old_buckets = {le: c for le, c in old.get("buckets") or []}
                buckets = []
                ok = True
                for le, c in cur.get("buckets") or []:
                    delta = c - old_buckets.get(le, 0.0)
                    if delta < 0:
                        ok = False
                        break
                    buckets.append([le, delta])
                if ok:
                    return {
                        "buckets": buckets,
                        "count": cur["count"] - old["count"],
                        "sum": max(0.0, (cur.get("sum") or 0.0) - (old.get("sum") or 0.0)),
                    }
            return cur if (proc_started_ts is not None and proc_started_ts >= target_ts) else None
    if proc_started_ts is not None and proc_started_ts >= target_ts:
        return cur
    return None


def exo_window_stats(snapshot, snapshots, now, since, rs, proc_started_ts):
    """Real 24 h / 6 h exo stats from the current /metrics snapshot and prior report snapshots."""
    empty = {
        "available": False,
        "requests": None,
        "requests_6h": None,
        "error_chunks": None,
        "error_chunks_6h": None,
        "tool_parse": None,
        "tool_parse_6h": None,
        "cache_total": None,
        "cache_hit_ratio": None,
        "cache_total_6h": None,
        "cache_hit_ratio_6h": None,
        "decode_n": None,
        "decode_p05": None,
        "decode_p50": None,
        "prefill_n": None,
        "prefill_p50": None,
    }
    if not snapshot:
        return empty
    prev24 = _snapshot_near(snapshots, since)
    prev6 = _snapshot_near(snapshots, rs, tolerance_s=3600)  # a report run ~6 h ago; a recent manual rerun is not a 6 h baseline

    def scalar_win(key, prev, target):
        cur = (snapshot.get("scalars") or {}).get(key)
        if cur is None:
            cur = 0.0
        return _window_scalar(cur, prev, key, target, proc_started_ts)

    out = dict(empty, available=True)
    out["requests"] = scalar_win("requests_total", prev24, since)
    out["requests_6h"] = scalar_win("requests_total", prev6, rs)
    out["error_chunks"] = scalar_win("error_chunks_total", prev24, since)
    out["error_chunks_6h"] = scalar_win("error_chunks_total", prev6, rs)
    out["tool_parse"] = scalar_win("tool_parse_failures_total", prev24, since)
    out["tool_parse_6h"] = scalar_win("tool_parse_failures_total", prev6, rs)

    def cache_ratio(prev, target):
        total = 0.0
        hits = 0.0
        have = True
        for key, is_hit in (("cache_none", False), ("cache_partial", True), ("cache_exact", True)):
            val = scalar_win(key, prev, target)
            if val is None:
                have = False
                break
            total += val
            if is_hit:
                hits += val
        if not have or total <= 0:
            return None, None
        return total, hits / total

    total, ratio = cache_ratio(prev24, since)
    out["cache_total"] = total
    out["cache_hit_ratio"] = ratio
    total6, ratio6 = cache_ratio(prev6, rs)
    out["cache_total_6h"] = total6
    out["cache_hit_ratio_6h"] = ratio6

    gen = _window_hist(snapshot.get("hists", {}).get("generation_tps"), prev24, "generation_tps", since, proc_started_ts)
    if gen and gen.get("count"):
        out["decode_n"] = gen["count"]
        out["decode_p05"] = hist_quantile(gen, 0.05)
        out["decode_p50"] = hist_quantile(gen, 0.5)
    prompt = _window_hist(snapshot.get("hists", {}).get("prompt_tps"), prev24, "prompt_tps", since, proc_started_ts)
    if prompt and prompt.get("count"):
        out["prefill_n"] = prompt["count"]
        out["prefill_p50"] = hist_quantile(prompt, 0.5)
    return out


def load_snapshots(path):
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
            return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def save_snapshots(path, data):
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def collect_http(ip, port, now):
    """HTTP probe of one API endpoint -> {backend, health, exo_state, exo_snapshot}."""
    health = {}
    backend = "unknown"
    exo_state = None
    exo_snapshot = None
    hstatus, htext = http_get(ip, port, "/health", timeout=10)
    if hstatus == 200:
        doc = _json_dict(htext)
        if doc is not None and "model_ready" in doc:
            backend = "fork"
            health = doc
    if backend == "unknown":
        sstatus, stext = http_get(ip, port, "/state", timeout=10)
        if sstatus == 200:
            doc = _json_dict(stext)
            if doc is not None and any(k in doc for k in ("instances", "runners", "topology")):
                backend = "exo"
                exo_state = doc
                health = exo_health(doc, ip, port)
                mstatus, mtext = http_get(ip, port, "/metrics", timeout=10)
                if mstatus == 200:
                    exo_snapshot = exo_make_snapshot(parse_prom_text(mtext), now, None)
    return {"backend": backend, "health": health, "exo_state": exo_state, "exo_snapshot": exo_snapshot}


def collect(host, ip, hours, now, snapshots=None, port=PORT, shared_http=None):
    """Everything the server side can tell about one node, or None when the node cannot be read at all.

    shared_http: cluster probe result from collect_http(master_ip) used for every node when the master answers as exo
    (single master API; per-node up is ANDed with the node's own ssh proc count below).
    """
    since = now - hours * 3600
    rs = now - 6 * 3600
    log_text = ssh(host, "tail -n 60000 ~/Library/Logs/studio-llm.log", 90)
    if (
        not log_text.strip()
    ):  # one missed ssh would leave this node's timestamp 12 h old (reports run every 6 h; the alert fires at 9 h)
        time.sleep(5)
        log_text = ssh(host, "tail -n 60000 ~/Library/Logs/studio-llm.log", 90)
    if not log_text.strip():
        return None, None
    d = {"host": host, "backend": "unknown"}
    stamp = {}
    try:
        stamp = json.loads(ssh(host, "cat ~/llm/run/stamp.json 2>/dev/null"))
    except ValueError:
        pass
    if not isinstance(stamp, dict):
        stamp = {}
    d["stamp"] = stamp

    # ---------- HTTP: detect backend and readiness (single master API for the exo cluster) ----------
    http_info = shared_http if shared_http is not None else collect_http(ip, port, now)
    if shared_http is None and http_info.get("backend") == "unknown":
        master_ip = os.environ.get("LOCAL_LANE_MASTER_IP") or (NODES[0][2] if NODES else "")
        if master_ip and master_ip != ip:
            # The worker (--no-api) has no local API: fall back to the Studio 1 master API for cluster state.
            http_info = collect_http(master_ip, port, now)
    backend = http_info.get("backend", "unknown")
    health = dict(http_info.get("health") or {})
    exo_state = http_info.get("exo_state")
    exo_snapshot = http_info.get("exo_snapshot")
    if exo_snapshot is not None:
        exo_snapshot = dict(exo_snapshot)
    d["backend"] = backend
    sysinfo = ssh(
        host,
        "sysctl -n iogpu.wired_limit_mb; sysctl -n vm.swapusage | sed 's/.*used = \\([0-9.]*\\)M.*/\\1/'; df -g /Users | awk 'NR==2{print $4}'; "
        "p=$(pgrep -f 'mlx_vlm.server.*52600' | head -1); [ -n \"$p\" ] || p=$(pgrep -f '[-]m exo .*--api-port 52600' | head -1); "
        "[ -n \"$p\" ] && ps -o rss= -p \"$p\"; "
        "echo \"procs=$({ pgrep -f 'mlx_vlm.server.*52600' >/dev/null && pgrep -f 'mlx_vlm.server.*52600' || true; pgrep -f '[-]m exo .*--api-port 52600' || true; } | wc -l | tr -d ' ')\"",
    ).split()
    procs = None
    cleaned = []
    for tok in sysinfo:
        if tok.startswith("procs="):
            try:
                procs = int(tok.split("=", 1)[1])
            except ValueError:
                procs = None
        else:
            cleaned.append(tok)
    d["wired"], d["swap_mb"], d["free_gb"], d["rss_kb"] = (cleaned + ["", "", "", ""])[:4]
    if procs is None:
        procs = 1 if d["rss_kb"] else 0
    d["procs"] = procs
    if backend == "exo":
        # Per-node up = master cluster ready AND this node's exo process is alive (worker Studio 2 is --no-api).
        health["model_ready"] = bool(health.get("model_ready") and procs > 0)
    d["health"] = health
    d["exo_state"] = exo_state

    iwait_6h, bwait_6h = [], []  # fork: queue waits (s) of interactive/background requests in the last 6 h
    rows_p, rows_d = [], []
    errs = Counter()
    n404 = n500 = n503 = loads = req = 0
    n404r = n500r = n503r = loadsr = 0
    exo_loads = exo_loadsr = 0
    exo_crashes = exo_crashesr = 0
    exo_deferrals = exo_deferrals_r = 0
    exo_launcher_errors = 0
    exo_proc_started_ts = None
    for raw_line in log_text.split("\n"):
        line = strip_ansi(raw_line)
        t = line_ts(line)
        if "Loading model:" in line:
            loads += 1
            if t is not None and t >= rs:
                loadsr += 1
        if "warming up inference for instance:" in line:
            exo_loads += 1
            if t is not None and t >= rs:
                exo_loadsr += 1
        if "Residency: went down (" in line:
            exo_crashes += 1
            if t is not None and t >= rs:
                exo_crashesr += 1
        lm = launched_re.match(line)
        if lm:
            lt = _parse_ts(lm.group(1))
            if lt is not None:
                exo_proc_started_ts = lt
        if "exo.main:main_inner:" in line and "pid = " in line and t is not None:
            exo_proc_started_ts = t
        if t is not None and t < since:
            continue
        m = started_re.search(line)
        if m and t and t >= rs:
            (iwait_6h if m.group(1) == "interactive" else bwait_6h).append(float(m.group(2)))
        m = prefill.search(line)
        if m and t:
            rows_p.append((t, int(m.group(1)), int(m.group(2)), float(m.group(3))))
        m = decode.search(line)
        if m and t:
            rows_d.append((t, int(m.group(1)), float(m.group(2)), float(m.group(3))))
        if 'POST /v1/chat/completions HTTP/1.1" 404' in line:
            n404 += 1
            if t is not None and t >= rs:
                n404r += 1
        if 'POST /v1/chat/completions HTTP/1.1" 500' in line:
            n500 += 1
            if t is not None and t >= rs:
                n500r += 1
        if "Admission refused:" in line:
            n503 += 1
            if t is not None and t >= rs:
                n503r += 1
        if "Request completed" in line:
            req += 1
        if "deferring task " in line and "at concurrency limit" in line:
            exo_deferrals += 1
            if t is not None and t >= rs:
                exo_deferrals_r += 1
        if "studio-exo-llm: ERROR:" in line:
            exo_launcher_errors += 1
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
    cont_r = [(r, prev) for r, prev in cont if r[0] >= rs]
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

    new_snapshot = None
    if backend == "exo":
        if exo_snapshot is not None:
            exo_snapshot["proc_started_ts"] = exo_proc_started_ts
            new_snapshot = exo_snapshot
        exo_stats = exo_window_stats(exo_snapshot, snapshots or [], now, since, rs, exo_proc_started_ts)
        for key in (
            "requests",
            "requests_6h",
            "error_chunks",
            "error_chunks_6h",
            "tool_parse",
            "tool_parse_6h",
            "cache_total",
            "cache_total_6h",
            "decode_n",
            "prefill_n",
        ):
            if isinstance(exo_stats.get(key), (int, float)):
                exo_stats[key] = int(round(exo_stats[key]))
        if health.get("on_request"):
            # Loading and unloading is what it does all day; what nobody asked for is a model that went down by itself
            exo_loads, exo_loadsr = exo_crashes, exo_crashesr
        exo_stats["loads"] = exo_loads
        exo_stats["loads_6h"] = exo_loadsr
        exo_stats["deferrals"] = exo_deferrals
        exo_stats["deferrals_6h"] = exo_deferrals_r
        if exo_launcher_errors:
            errs["launcher_error"] = exo_launcher_errors
        # Map exo's real counters onto the shared metric contract; anything exo cannot measure stays None/omitted.
        d["req"] = exo_stats["requests"]
        d["loads"] = exo_loads
        d["loadsr"] = exo_loadsr
        d["n500"] = exo_stats["error_chunks"]
        d["n500r"] = exo_stats["error_chunks_6h"]
        d["n404"] = None
        d["n404r"] = None
        d["n503"] = 0
        d["n503r"] = 0
        d["exo"] = exo_stats
    d["exo_snapshot"] = new_snapshot
    return d, new_snapshot


def build_bars(P, per_task, lane_tasks, H):
    bars = []

    def bar(name, ok, detail):
        bars.append((name, "NO-DATA" if ok is None else ("PASS" if ok else "FAIL"), detail))

    for t in lane_tasks:
        loc, tot = per_task.get(t, (0, 0))
        bar(
            f"{t}: local share >= 90% and >= 1 call",
            (None if tot == 0 else (loc / tot >= 0.9)),
            f"{loc}/{tot} calls local",
        )
    exo_mode = P.get("backend") == "exo"
    exo = P.get("exo") or {}
    if exo_mode:
        n = exo.get("cache_total")
        ratio = exo.get("cache_hit_ratio")
        bar(
            "prefix cache hit on tool-loop continuations >= 80% (n>=20)",
            None if n is None or n < 20 or ratio is None else ratio >= 0.8,
            f"exo: {ratio:.2f} of {int(n)} completed requests hit the prefix cache (partial+exact)"
            if ratio is not None and n is not None
            else "exo: cache counters unavailable",
        )
        dn, dp05, dp50 = exo.get("decode_n"), exo.get("decode_p05"), exo.get("decode_p50")
        bar(
            "decode p5 >= 30 tok/s on completions >= 150 tokens",
            None if dn is None or dn < 10 or dp05 is None else dp05 >= 30,
            f"exo histogram: p5={dp05:.1f} p50={dp50:.1f} n={int(dn)}" if dn and dp05 is not None else "no exo decode samples",
        )
        pn, pp50 = exo.get("prefill_n"), exo.get("prefill_p50")
        bar(
            "cold big-prompt prefill p50 >= 400 tok/s",
            None if pn is None or pn < 5 or pp50 is None else pp50 >= 400,
            f"exo prompt_tps histogram (all prompts): p50={pp50:.0f} n={int(pn)}"
            if pn and pp50 is not None
            else "no exo prefill samples",
        )
        bar(
            "no refused model names (HTTP 404)",
            None,
            "exo: no HTTP access log; 404s are not observable",
        )
    else:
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
    if exo_mode:
        ok = None if P["n500"] is None else (P["n500"] == 0 and not P["errs"] and not exo.get("tool_parse"))
        detail = f"error_chunks={P['n500']} tool_parse={exo.get('tool_parse')} {dict(P['errs'])}"
    else:
        ok = P["n500"] == 0 and not P["errs"]
        detail = f"500s={P['n500']} {dict(P['errs'])}"
    bar("no server errors (500s, APC admission, Metal OOM, bad effort)", ok, detail)
    reload_src = "'warming up inference' lines" if exo_mode else "'Loading model' lines"
    if P["health"].get("on_request"):
        reload_src = "'Residency: went down' lines"
    bar("no unplanned model reloads", P["loads"] <= 1, f"{P['loads']} {reload_src} in the log tail")
    bar(
        "model loaded and ready",
        bool(P["health"].get("model_ready")),
        str(P["health"].get("loaded_model", "?")).split("--")[-1],
    )
    P_wired, P_swap, P_free = P["wired"], P["swap_mb"], P["free_gb"]
    bar("wired limit is 120000", (P_wired == "120000") if P_wired else None, f"wired={P_wired or '?'}")
    bar("disk free >= 40 GB", (int(P_free) >= 40) if P_free.isdigit() else None, f"{P_free or '?'} GB free")
    by_design = P["health"].get("swaps_by_design")
    bar(
        "swap in use < 2 GB",
        (float(P_swap) < 2048) if P_swap.replace(".", "", 1).isdigit() and not by_design else None,
        f"{P_swap or '?'} MB" + (", with DeepSeek loaded" if by_design else ""),
    )
    if exo_mode:
        stamp_detail = f"exo {P['stamp'].get('exo_git', '?')} model {P['stamp'].get('model_id', '?')} started {P['stamp'].get('started', '?')}"
    else:
        stamp_detail = f"fork {P['stamp'].get('fork_version', '?')} started {P['stamp'].get('started', '?')}"
    bar("runtime stamp present", bool(P["stamp"]), stamp_detail)
    return bars


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument(
        "--prom", default="/var/lib/prometheus/node-exporter/hermes_local_lane.prom"
    )  # node_exporter textfile dir -> VictoriaMetrics -> Grafana
    ap.add_argument("--host", default="macstudio-m4-1", help="the primary node: its bars form the human summary")
    ap.add_argument("--state-db", default=os.environ.get("LOCAL_LANE_REPORT_STATE_DB", DEFAULT_STATE_DB))
    ap.add_argument("--summary", default=os.environ.get("LOCAL_LANE_REPORT_SUMMARY", DEFAULT_SUMMARY))
    ap.add_argument("--cache", default=os.environ.get("LOCAL_LANE_REPORT_CACHE", DEFAULT_CACHE))
    args = ap.parse_args(argv)
    H = args.hours
    now = time.time()
    since = now - H * 3600

    cache = load_snapshots(args.cache)
    results = {}
    new_snaps = {}
    # Single master API for the exo cluster: probe it once; when it answers as exo, every node shares the cluster state
    # and per-node up is derived there + the node's ssh proc count (worker Studio 2 has no API of its own).
    master_ip = os.environ.get("LOCAL_LANE_MASTER_IP") or (NODES[0][2] if NODES else "")
    master_http = collect_http(master_ip, PORT, now) if master_ip else None
    shared_http = master_http if master_http and master_http.get("backend") == "exo" else None
    for node, host, ip in NODES:
        snaps = cache.get(node) if isinstance(cache.get(node), list) else []
        d, snap = collect(host, ip, H, now, snaps, shared_http=shared_http)
        results[node] = d
        if snap is not None:
            merged = snaps + [snap]
            merged = [s for s in merged if isinstance(s, dict) and isinstance(s.get("ts"), (int, float)) and s["ts"] >= now - 30 * 86400]
            new_snaps[node] = merged[-200:]
    primary_node = next((n for n, h, _ in NODES if h == args.host), NODES[0][0])
    if new_snaps:
        updated = dict(cache)
        updated.update(new_snaps)
        save_snapshots(args.cache, updated)
    P = results[primary_node]
    if P is None:
        print(f"LOCAL LANE REPORT: cannot read the primary node {args.host}; nothing written", file=sys.stderr)
        return 1

    # ---------- client side (Hermes state.db): not node-scoped, both Studios count as local (:52600) ----------
    db = args.state_db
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
    con.close()
    lane_tasks = ("background_review", "memory_extraction", "session_search")
    bars = build_bars(P, per_task, lane_tasks, H)

    req_display = P["req"] if P["req"] is not None else "unknown"
    lines = [
        f"LOCAL LANE REPORT  window={H:g}h  host={args.host}  backend={P.get('backend', 'unknown')}  requests_completed={req_display}"
    ]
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
    summary_parent = os.path.dirname(args.summary)
    if summary_parent:
        os.makedirs(summary_parent, exist_ok=True)
    with open(args.summary, "w", encoding="utf-8") as fh:
        fh.write(summary + "\n")

    # ---------- prometheus textfile ----------
    _types = {}

    def m(name, val, labels=""):
        # exposition format: no empty '{}', one # HELP and one # TYPE per metric name, samples grouped under them
        if val is None:
            return
        _types.setdefault(name, []).append(
            f"hermes_local_lane_{name}" + (f"{{{labels}}}" if labels else "") + f" {val}"
        )

    def lab(node, extra=""):
        return f'node="{node}"' + (f",{extra}" if extra else "")

    for node, _, _ in NODES:
        r = results[node]
        if r is None:
            continue  # no series at all: this node's report_timestamp goes stale and its report_stale alert fires
        exo_mode = r.get("backend") == "exo"
        exo = r.get("exo") or {}
        dl, pc = r["decode_long"], r["prefill_cold"]
        ttft = r["ttft_big"]
        iw = r["iwait_6h"]
        free, swap = r["free_gb"], r["swap_mb"]
        m("backend", BACKEND_CODE.get(r.get("backend"), 0), lab(node))
        m("up", 1 if r["health"].get("model_ready") else 0, lab(node))
        m("requests_completed", r["req"], lab(node, f'window_hours="{H:g}"'))
        if exo_mode:
            m("cache_hit_ratio", exo.get("cache_hit_ratio"), lab(node))
            m("cache_continuations", exo.get("cache_total"), lab(node))
            m("cache_hit_ratio_6h", exo.get("cache_hit_ratio_6h"), lab(node))
            m("cache_continuations_6h", exo.get("cache_total_6h"), lab(node))
            m("decode_tok_s", exo.get("decode_p05"), lab(node, 'quantile="0.05"'))
            m("decode_tok_s", exo.get("decode_p50"), lab(node, 'quantile="0.5"'))
            m("prefill_cold_tok_s", exo.get("prefill_p50"), lab(node, 'quantile="0.5"'))
            m("tool_parse_failures", exo.get("tool_parse"), lab(node))
            m("tool_parse_failures_6h", exo.get("tool_parse_6h"), lab(node))
            m("queue_deferrals", exo.get("deferrals"), lab(node))
            m("queue_deferrals_6h", exo.get("deferrals_6h"), lab(node))
        else:
            m("cache_hit_ratio", None if r["cache_hit"] is None else round(r["cache_hit"], 4), lab(node))
            m("cache_continuations", len(r["cont"]), lab(node))
            m("cache_hit_ratio_6h", None if r["cache_hit_r"] is None else round(r["cache_hit_r"], 4), lab(node))
            m("cache_continuations_6h", len(r["cont_r"]), lab(node))
            m("decode_tok_s", None if not dl else round(pct(dl, 0.05), 2), lab(node, 'quantile="0.05"'))
            m("decode_tok_s", None if not dl else round(pct(dl, 0.5), 2), lab(node, 'quantile="0.5"'))
            m("prefill_cold_tok_s", None if not pc else round(pct(pc, 0.5), 1), lab(node, 'quantile="0.5"'))
            m("prefill_big_seconds", None if not ttft else round(pct(ttft, 0.95), 2), lab(node, 'quantile="0.95"'))
            m("interactive_wait_seconds_6h", None if not iw else round(pct(iw, 0.9), 1), lab(node, 'quantile="0.9"'))
            m("interactive_wait_seconds_6h", None if not iw else round(max(iw), 1), lab(node, 'quantile="1"'))
            m("interactive_requests_6h", len(iw), lab(node))
            m("background_requests_6h", len(r["bwait_6h"]), lab(node))
        m("http_404", r["n404"], lab(node))
        m("http_500", r["n500"], lab(node))
        m("model_reloads", r["loads"], lab(node))
        m("http_404_6h", r["n404r"], lab(node))
        m("http_500_6h", r["n500r"], lab(node))
        m("admission_refused", r["n503"], lab(node))
        m("admission_refused_6h", r["n503r"], lab(node))
        m("model_reloads_6h", r["loadsr"], lab(node))
        m("disk_free_gb", int(free) if free.isdigit() else None, lab(node))
        by_design = r["health"].get("swaps_by_design")  # this figure stands until the next report, for six hours
        m("swap_used_mb", float(swap) if swap.replace(".", "", 1).isdigit() and not by_design else None, lab(node))
        m("report_timestamp_seconds", int(now), lab(node))
    for t in lane_tasks:  # Hermes client side: not a property of one Studio
        loc, tot = per_task.get(t, (0, 0))
        m("task_calls", loc, f'task="{t}",where="local"')
        m("task_calls", tot - loc, f'task="{t}",where="cloud"')
    m("bars_failed", sum(1 for _, s, _ in bars if s == "FAIL"), lab(primary_node))
    m("bars_no_data", sum(1 for _, s, _ in bars if s == "NO-DATA"), lab(primary_node))
    HELP = {
        "backend": "Backend detected at the single master API (NODES[0]/LOCAL_LANE_MASTER_IP): 0 unknown/unreachable, 1 fork (/health), 2 exo cluster (/state on the Studio 1 master).",
        "up": "1 when this Studio node's home-cluster lane is ready: exo cluster master API shows >=2 ready instances on >=2 distinct nodes AND the node's ssh state shows its exo process running; fork: /health model_ready (6-hourly sample; liveness alerts use hermes_lane_probe_up).",
        "requests_completed": "Chat requests completed in the report window (exo: sum of exo_generation_requests_total).",
        "cache_hit_ratio": "Fork: share of tool-loop continuations with >=80% of the earlier prompt cached. Exo: share of completed requests whose exo prefix-cache outcome is partial or exact (no continuation filter).",
        "cache_continuations": "Fork: tool-loop continuations in the window. Exo: completed requests classified by exo_prefix_cache_hits_total (proxy denominator; exo has no continuation detector).",
        "decode_tok_s": "Decode speed of completions >=150 tokens, by quantile (exo: exo_generation_tps histogram over the window, all completions).",
        "prefill_cold_tok_s": "Fork: prefill speed of uncached prompts >=4000 tokens. Exo: exo_prompt_tps histogram p50 over the window (all prompts).",
        "prefill_big_seconds": "Fork: prefill time of prompts >=4000 tokens, by quantile. Not exposed by exo (omitted).",
        "cache_hit_ratio_6h": "Same as cache_hit_ratio over the last 6 hours (used for alerting).",
        "cache_continuations_6h": "Fork: tool-loop continuations in the last 6 hours. Exo: classified completed requests in the last 6 hours.",
        "http_404_6h": "Fork: HTTP 404 model_not_found in the last 6 hours. Exo: omitted (no HTTP access log, 404s not observable).",
        "http_500_6h": "Fork: HTTP 500 in the last 6 hours. Exo: ErrorChunk events (exo_chunk_events_total{kind=ErrorChunk}) in the last 6 hours.",
        "admission_refused": "Fork: AdmissionMiddleware refusals (HTTP 503 at_capacity) in the report window. Exo: always 0 (exo defers instead of refusing).",
        "admission_refused_6h": "Fork: AdmissionMiddleware refusals in the last 6 hours. Exo: always 0.",
        "model_reloads_6h": "Model loads in the last 6 hours (fork: 'Loading model' log lines; exo: 'warming up inference for instance' log lines, or, with models on request, those that went down by themselves).",
        "interactive_wait_seconds_6h": "Fork: time a user's streaming request waited for a slot before prefill, last 6 h, by quantile. Not exposed by exo (omitted).",
        "interactive_requests_6h": "Fork: streaming (interactive) requests started in the last 6 hours. Not exposed by exo (omitted).",
        "background_requests_6h": "Fork: non-streaming (background) requests started in the last 6 hours. Not exposed by exo (omitted).",
        "http_404": "Fork: chat requests refused because they named another model. Exo: omitted (not observable).",
        "http_500": "Fork: chat requests that failed with a server error. Exo: ErrorChunk events (failed generations).",
        "model_reloads": "Model loads in the log tail (fork: 'Loading model'; exo: 'warming up inference for instance', or, with models on request, those that went down by themselves).",
        "task_calls": "Hermes aux/agent calls by task and where they were served.",
        "disk_free_gb": "Free disk on the Studio models volume.",
        "swap_used_mb": "Swap in use on the Studio. Omitted while DeepSeek is loaded by an exo that loads its models on request.",
        "bars_failed": "Acceptance bars currently FAILing (primary node).",
        "bars_no_data": "Acceptance bars with not enough data to judge (primary node).",
        "report_timestamp_seconds": "Unix time this node's report was generated (alert when stale).",
        "tool_parse_failures": "Exo only, cluster-wide from master /metrics: tool-call generations that failed to parse, report window (exo_tool_call_parse_failures_total).",
        "tool_parse_failures_6h": "Exo only: tool-call parse failures in the last 6 hours.",
        "queue_deferrals": "Exo only: log lines 'deferring task ... at concurrency limit' in the report window (requests queued at EXO_MAX_CONCURRENT_REQUESTS).",
        "queue_deferrals_6h": "Exo only: concurrency-limit deferrals in the last 6 hours.",
    }
    out = []
    for name, samples in _types.items():
        out.append(f"# HELP hermes_local_lane_{name} {HELP.get(name, name)}")
        out.append(f"# TYPE hermes_local_lane_{name} gauge")
        out.extend(samples)
    tmp = args.prom + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, args.prom)
    return 0


if __name__ == "__main__":
    sys.exit(main())
