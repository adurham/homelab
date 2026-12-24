#!/usr/bin/env python3
"""Studio local-LLM lane probe: a COLLECTOR, not an alerter (alerts live in Grafana). Runs every minute on amd-workstation, the only box that
can reach the Studios' tailnet addresses (vm-01 cannot), and writes one node_exporter textfile for VictoriaMetrics.

Dual backend (the lane on :52600 is either the mlx_vlm fork or the exo CLUSTER; detected over HTTP on every poll):
  fork  GET /health returns 200 JSON with model_ready; up = model_ready (per node).
  exo   ONE 2-node exo cluster behind the Studio 1 master API (Studio 2 is a --no-api worker): GET /state + /v1/models
        + /metrics are read ONCE from the master (NODES[0] / LANE_PROBE_MASTER_URL). Cluster ready = the pinned model id
        is listed and the master /state has >=2 ready instances (every runner RunnerReady/RunnerRunning) on >=2 distinct
        nodes, each seen within the last 30 s (/state keeps a dead node's lane "ready" for up to 5.5 min).
        Per node, up = cluster_ready AND that node's ssh state shows its exo process running (server_procs > 0):
        the worker has no API of its own, so its up must not depend on a local listener. backend/http_ok/model_listed/
        exo_* are cluster-wide values from the master API, repeated on each node label (existing metric names/contract
        unchanged). exo counters come from the master's Prometheus endpoint GET /metrics (exo_generation_requests_total,
        exo_chunk_events_total{kind=ErrorChunk}, exo_tool_call_parse_failures_total).
        An exo that loads its models on request (GET /residency answers, since 2026-12-23) says itself whether it is well: one Qwen4 instance
        is its state of rest, DeepSeek takes both Studios while it is used, and neither is an outage. Ready = its controller works, and a
        model serves or is being loaded. Studio 2 needs no model of its own then: its up = its exo runs and is in the cluster.

Per node it takes ONE ssh state read plus the HTTP reads and reports:
  up / http_ok            does the server answer and is its model ready (backend-specific rule above)
  backend                 0 unknown/unreachable, 1 fork (mlx_vlm.server /health), 2 exo (/state + /v1/models)
  ssh_ok                  could the Mac be read at all (an unreachable Mac is not the same thing as a down server)
  rig_hold / lane_held    a rig (or a manual hold) intentionally keeps the lane off: "down" is then correct, not an outage
  rig_signal_age_seconds  age of rig-hold's mtime = time since the guard last saw a rig signal; the guard clears the hold after 600 s of quiet,
                          so a hold older than that means the guard is not clearing it
  guard_tick_age_seconds  age of rig-guard-tick (the guard's per-poll heartbeat); 999999 when the file is missing, never "no series"
  server_procs / lock_present / timestamp_seconds (written only when that node's state read succeeded)
  admission_cap           fork: MLX_VLM_ADMISSION_MAX_INFLIGHT from the server env; exo: EXO_MAX_CONCURRENT_REQUESTS (a slot
                          limit that DEFERS work, not a refusal cap)
  admission_refused_total fork: AdmissionMiddleware refusal count; exo: always 0 (exo has no admission-refusal middleware)
  in_flight               fork: latest in_flight= logged by the server; exo: exo_requests_in_flight from the master's /metrics, or, in a
                          build without that gauge (before the 2026-12 upstream merge), Pending/Running generation tasks in /state
  last_completed_age_seconds  fork: since the last 'Request completed:' log line; exo: seconds since this probe last saw
                          exo_generation_requests_total increase (seeded at first observation of a process; resets on restart)
  model_listed / exo_instances / exo_runners_ready / exo_runners_total / exo_runners_failed / exo_requests_total / exo_error_chunks_total /
  exo_tool_call_parse_failures_total   exo-only (omitted on fork and when unreachable)
  exo_resident / exo_guest_loaded / exo_home_split / exo_home_whole_seconds / exo_residency_paused / exo_residency_alerts_total /
  exo_residency_faults_total
                          exo with models on request: what serves now, whether Qwen4 is split over both Studios and how long it hasn't been
                          though both are there, whether somebody has paused it, and what went wrong (a request turned away because the
                          other model is in use is no fault)

Owns its own metric names (hermes_lane_probe_*): the 6-hourly local_lane_report.py file must never emit the same name, or the textfile collector
sees a duplicate and can drop both files. Atomic write (tmp + rename). One node failing never blanks another.

Usage: studio-llm-probe.py [--prom FILE] [--print]      env LANE_PROBE_NODES='[["name","ssh-host","ip",guard_expected], ...]' overrides NODES (tests);
                                                       LANE_PROBE_EXO_MODEL_ID overrides the pinned exo model id checked against /state + /v1/models.
"""

import argparse
import concurrent.futures
import http.client
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

PROM = "/var/lib/prometheus/node-exporter/hermes_lane_probe.prom"
PORT = 52600
# name, ssh host, tailnet address, guard_expected (1 = a rig-first guard runs there and its heartbeat must be fresh)
NODES = [
    ("studio-1", "macstudio-m4-1", "100.91.246.26", 0),
    ("studio-2", "macstudio-m4-2", "100.66.38.13", 1),
]
MISSING = 999999
# The pinned model id from roles/studio_llm/defaults (studio_llm_exo_model_id); the launcher's --health requires the same id.
EXO_MODEL_ID = os.environ.get("LANE_PROBE_EXO_MODEL_ID", "mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL")
# Cluster readiness: the 2-node home cluster has one ready instance per Studio on distinct nodes.
EXO_MIN_INSTANCES = int(os.environ.get("LANE_PROBE_EXO_MIN_INSTANCES", "2"))
EXO_MIN_NODES = int(os.environ.get("LANE_PROBE_EXO_MIN_NODES", "2"))
BACKEND_CODE = {None: 0, "fork": 1, "exo": 2}
GENERATION_TASK_KEYS = ("TextGeneration", "ImageGeneration", "ImageEdits")
# A live node is seen about once a second; one that died without saying so stays in /state for minutes.
MAX_UNSEEN_S = 30

_PROM_SAMPLE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+(\S+)(?:\s+\S+)?$")
_PROM_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')

# Runs on the Mac (BSD stat/pgrep). Prints key=value lines; nothing here can change state.
REMOTE = r"""
S="$HOME/.exo"; L="$HOME/Library/Logs/studio-llm.log"; now=$(date +%s)
age() { m=$(stat -f %m "$1" 2>/dev/null) && echo $((now - m)) || echo -1; }
echo "hold_age=$(age "$S/rig-hold")"
echo "tick_age=$(age "$S/rig-guard-tick")"
echo "hold_local=$([ -f "$S/hold-local-llm" ] && echo 1 || echo 0)"
echo "lock=$([ -d "$S/studio-llm.lock" ] && echo 1 || echo 0)"
fpid=$(pgrep -f 'mlx_vlm.server.*52600' | head -1)
epid=$(pgrep -f '[-]m exo .*--api-port 52600' | head -1)
fcount=$(pgrep -f 'mlx_vlm.server.*52600' | wc -l | tr -d ' ')
ecount=$(pgrep -f '[-]m exo .*--api-port 52600' | wc -l | tr -d ' ')
echo "fork_procs=${fcount:-0}"
echo "exo_procs=${ecount:-0}"
echo "procs=$(( ${fcount:-0} + ${ecount:-0} ))"
fork_cap=""
if [ -n "$fpid" ]; then
  fork_cap=$(ps -wwE -p "$fpid" 2>/dev/null | tr ' ' '\n' | sed -n 's/^MLX_VLM_ADMISSION_MAX_INFLIGHT=//p' | head -1 || true)
fi
exo_cap=""
if [ -n "$epid" ]; then
  exo_cap=$(ps -wwE -p "$epid" 2>/dev/null | tr ' ' '\n' | sed -n 's/^EXO_MAX_CONCURRENT_REQUESTS=//p' | head -1 || true)
fi
echo "fork_cap=${fork_cap:-0}"
echo "exo_cap=${exo_cap:-0}"
pid=${fpid:-$epid}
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


def http_get(ip, port, path, timeout=10):
    """(status, body_bytes) from a GET; (0, b'') on connection error."""
    try:
        conn = http.client.HTTPConnection(ip, port, timeout=timeout)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read(2_000_000)
        conn.close()
        return resp.status, body
    except (OSError, http.client.HTTPException):
        return 0, b""


def _get_retry(ip, port, path, timeout=10):
    """GET with one retry on a hard connection failure (the fork /health used to need 10 s x2 on a busy Studio 2)."""
    for attempt in (1, 2):
        status, body = http_get(ip, port, path, timeout)
        if status != 0:
            return status, body
        if attempt == 1:
            time.sleep(1)
    return 0, b""


def _json_dict(body):
    try:
        doc = json.loads(body)
    except (ValueError, TypeError):
        return None
    return doc if isinstance(doc, dict) else None


def parse_prom_text(text):
    """Prometheus text exposition -> {metric_name: [(labels_dict, float_value), ...]}."""
    metrics = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _PROM_SAMPLE_RE.match(line)
        if not m:
            continue
        name, label_str, val_str = m.group(1), m.group(2), m.group(3)
        labels = {}
        if label_str:
            for lm in _PROM_LABEL_RE.finditer(label_str):
                labels[lm.group(1)] = lm.group(2)
        try:
            val = float(val_str)
        except ValueError:
            continue
        metrics.setdefault(name, []).append((labels, val))
    return metrics


def prom_sum(metrics, name, **want_labels):
    """Sum a metric across all label sets matching want_labels (no match -> None)."""
    found = False
    total = 0.0
    for labels, val in (metrics.get(name) or []):
        if all(labels.get(k) == v for k, v in want_labels.items()):
            total += val
            found = True
    return total if found else None


def exo_instance_infos(inst):
    """Yield (model_id, [runner_id, ...], node_ids) for one /state instance (tagged MlxRingInstance/MlxJacclInstance or untagged)."""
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


def node_unseen(state, node_id):
    """Whether the master hasn't heard from the node for MAX_UNSEEN_S (False when /state doesn't say)."""
    try:
        seen = datetime.fromisoformat((state.get("lastSeen") or {})[node_id].replace("Z", "+00:00"))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    return (datetime.now(timezone.utc) - seen).total_seconds() > MAX_UNSEEN_S


def exo_in_flight(state, metrics=None):
    """Requests being served (exo's equivalent of the fork's in_flight): the master API's gauge, or in a build without it the
    generation tasks Pending or Running in /state (requests left /state with the 2026-12 upstream merge)."""
    gauge = prom_sum(metrics or {}, "exo_requests_in_flight")
    if gauge is not None:
        return int(gauge)
    tasks = state.get("tasks") or {}
    if not isinstance(tasks, dict):
        return 0
    count = 0
    for task in tasks.values():
        if not isinstance(task, dict):
            continue
        for kind, body in task.items():
            if kind in GENERATION_TASK_KEYS and isinstance(body, dict):
                status = body.get("taskStatus", body.get("task_status"))
                if status in ("Pending", "Running"):
                    count += 1
    return count


# what GET /residency's "state" says while no model serves, and nothing is wrong
RESIDENCY_BUSY = ("starting", "moving", "paused")
RESIDENT_CODE = {None: 0, "home": 1, "guest": 2}


def nodes_seen(state):
    last_seen = state.get("lastSeen")
    return sum(not node_unseen(state, n) for n in last_seen) if isinstance(last_seen, dict) else 0


def read_residency(ip, port):
    """What exo's residency controller says (GET /residency), or None for an exo without one (404)."""
    status, body = http_get(ip, port, "/residency")
    said = _json_dict(body) if status == 200 else None
    return said if said is not None and "resident" in said and "state" in said else None


def residency_result(said):
    alerts = said.get("alerts")
    form = said.get("homeForm") or {}  # null: Qwen4 is only meant to run whole
    faults = sum(
        count
        for key, count in (said.get("refusals") or {}).items()
        if key.split(":")[-1] in ("device_away", "load_failed", "hold_timeout")
    )
    well = said.get("beatSecondsAgo", 0) <= 60 and (bool(said["resident"]) or said["state"] in RESIDENCY_BUSY)
    return {
        "up": 1 if well else 0,
        "exo_resident": RESIDENT_CODE.get(said["resident"], 0),
        "exo_guest_loaded": 1 if said["resident"] == "guest" else 0,
        "exo_home_split": 1 if form.get("now") == "split" else 0,
        "exo_home_whole_seconds": form.get("wholeForSeconds") or 0,
        "exo_residency_paused": 1 if said["state"] == "paused" else 0,
        "exo_residency_alerts_total": alerts if isinstance(alerts, int) else 0,
        "exo_residency_faults_total": faults,
    }


def read_exo(ip, port, state):
    """Exo readiness from /state + /v1/models, plus counters from /metrics."""
    vstatus, vbody = http_get(ip, port, "/v1/models")
    model_ids = set()
    if vstatus == 200:
        models = _json_dict(vbody)
        if models is not None:
            for entry in models.get("data") or []:
                if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                    model_ids.add(entry["id"])
    mstatus, mbody = http_get(ip, port, "/metrics")
    metrics = parse_prom_text(mbody.decode("utf-8", "replace")) if mstatus == 200 else {}

    instances = state.get("instances") or {}
    runners = state.get("runners") or {}
    if not isinstance(instances, dict):
        instances = {}
    if not isinstance(runners, dict):
        runners = {}
    ready_instance = False
    ready_instances = 0
    ready_nodes = set()
    runners_ready = 0
    runners_total = 0
    runners_failed = 0
    for iid, inst in instances.items():
        for model_id, runner_ids, node_ids in exo_instance_infos(inst):
            if model_id != EXO_MODEL_ID:
                continue
            runners_total += len(runner_ids)
            for rid in runner_ids:
                status = runners.get(rid)
                if runner_up(status):
                    runners_ready += 1
                elif isinstance(status, dict) and "RunnerFailed" in status:
                    runners_failed += 1
            if any(node_unseen(state, n) for n in node_ids):
                continue
            if runner_ids and all(runner_up(runners.get(r)) for r in runner_ids):
                ready_instance = True
                ready_instances += 1
                ready_nodes |= (node_ids or {"inst:%s" % iid})

    model_listed = 1 if EXO_MODEL_ID in model_ids else 0
    cluster_ready = bool(
        model_listed
        and ready_instance
        and ready_instances >= EXO_MIN_INSTANCES
        and len(ready_nodes) >= EXO_MIN_NODES
    )
    result = {
        "backend": "exo",
        "http_ok": 1,
        "up": 1 if cluster_ready else 0,
        "model_listed": model_listed,
        "exo_instances": len(instances),
        "exo_ready_instances": ready_instances,
        "exo_ready_nodes": len(ready_nodes),
        "exo_runners_ready": runners_ready,
        "exo_runners_total": runners_total,
        "exo_runners_failed": runners_failed,
        "exo_in_flight": exo_in_flight(state, metrics),
    }
    for key, metric_name in (
        ("exo_requests_total", "exo_generation_requests_total"),
        ("exo_error_chunks_total", "exo_chunk_events_total"),
        ("exo_tool_call_parse_failures_total", "exo_tool_call_parse_failures_total"),
    ):
        if metric_name == "exo_chunk_events_total":
            val = prom_sum(metrics, metric_name, kind="ErrorChunk")
        else:
            val = prom_sum(metrics, metric_name)
        if val is not None:
            result[key] = val
    said = read_residency(ip, port)
    if said is not None:
        result.update(residency_result(said), exo_nodes_seen=nodes_seen(state))
    return result


def read_lane(ip, port=PORT):
    """Detect the backend on :port and collect its readiness.

    Fork: GET /health (200 JSON with model_ready). Exo: GET /state (200 JSON; fork answers 404) + /v1/models + /metrics.
    A dead/unreachable port returns backend None, http_ok 0, up 0 (a quiesced lane is down, not an error).
    """
    hstatus, hbody = _get_retry(ip, port, "/health")
    if hstatus == 0:
        return {"backend": None, "http_ok": 0, "up": 0}
    if hstatus == 200:
        doc = _json_dict(hbody)
        if doc is not None and "model_ready" in doc:
            return {"backend": "fork", "http_ok": 1, "up": 1 if doc.get("model_ready") else 0}
    sstatus, sbody = _get_retry(ip, port, "/state")
    if sstatus == 200:
        state = _json_dict(sbody)
        if state is not None and any(k in state for k in ("instances", "runners", "topology")):
            return read_exo(ip, port, state)
    return {"backend": None, "http_ok": 1, "up": 0}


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


def probe(node, prev_cache=None, cluster_lane=None):
    name, host, ip, guard = node
    # One master API for the exo cluster: every node derives exo readiness from the master lane; per-node up still
    # requires this node's own ssh state to show its exo process running (the worker has --no-api, no local listener).
    lane = dict(cluster_lane) if cluster_lane is not None else read_lane(ip)
    backend = lane.get("backend")
    state = read_state(host)
    up_value = lane.get("up", 0)
    if cluster_lane is not None:
        proc_up = 1 if (state is not None and state.get("procs", 0) > 0) else 0
        if name != lane.get("master_node") and lane.get("exo_nodes_seen", 2) < 2:
            proc_up = 0  # it runs, and isn't in the cluster
        up_value = 1 if (up_value == 1 and proc_up) else 0
    rows = [
        ("http_ok", lane.get("http_ok", 0)),
        ("up", up_value),
        ("ssh_ok", 0 if state is None else 1),
        ("guard_expected", guard),
        ("backend", BACKEND_CODE.get(backend, 0)),
    ]
    if backend == "exo":
        for key in (
            "model_listed",
            "exo_instances",
            "exo_runners_ready",
            "exo_runners_total",
            "exo_runners_failed",
            "exo_resident",
            "exo_guest_loaded",
            "exo_home_split",
            "exo_home_whole_seconds",
            "exo_residency_paused",
            "exo_residency_alerts_total",
            "exo_residency_faults_total",
        ):
            if key in lane:
                rows.append((key, lane[key]))
    cache_entry = dict((prev_cache or {}).get(name) or {})
    if state is not None:
        held = 1 if state["hold_age"] >= 0 else 0
        local = state["hold_local"]
        pstart = str(state.get("proc_start") or "none")
        now_ts = int(time.time())
        if pstart != "none" and cache_entry.get("proc_start") not in (None, pstart):
            cache_entry = {}  # a different server process: carry nothing across
        if backend == "exo":
            refused_total = 0
            cap = max(0, state.get("exo_cap", 0))
            in_flight = max(0, lane.get("exo_in_flight", 0))
            exo_total = lane.get("exo_requests_total")
            if exo_total is not None:
                prev_total = cache_entry.get("exo_requests_total")
                prev_at = cache_entry.get("exo_last_completed_at")
                if (
                    isinstance(prev_total, (int, float))
                    and isinstance(prev_at, (int, float))
                    and exo_total >= prev_total
                ):
                    changed_at = now_ts if exo_total > prev_total else int(prev_at)
                else:
                    changed_at = now_ts
                cache_entry["exo_requests_total"] = exo_total
                cache_entry["exo_last_completed_at"] = changed_at
                rows.append(("last_completed_age_seconds", max(0, now_ts - changed_at)))
                rows.append(("exo_requests_total", exo_total))
            for key in ("exo_error_chunks_total", "exo_tool_call_parse_failures_total"):
                if key in lane:
                    rows.append((key, lane[key]))
            if pstart != "none":
                cache_entry["proc_start"] = pstart
        else:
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
                cache_entry["proc_start"] = pstart
                cache_entry["refused_total"] = refused_total
            cap = max(0, state.get("fork_cap", state.get("cap", 0)))
            in_flight = max(0, state.get("in_flight", 0))
            if state.get("last_completed_age", -1) >= 0:
                rows.append(("last_completed_age_seconds", state["last_completed_age"]))
        rows += [
            ("rig_hold", held),
            ("hold_local", local),
            ("lane_held", 1 if (held or local) else 0),
            ("server_procs", state["procs"]),
            ("lock_present", state["lock"]),
            ("timestamp_seconds", now_ts),
            ("admission_cap", cap),
            ("admission_refused_total", refused_total),
            ("in_flight", in_flight),
        ]
        if held:
            rows.append(("rig_signal_age_seconds", state["hold_age"]))
        if guard:
            rows.append(("guard_tick_age_seconds", MISSING if state["tick_age"] < 0 else state["tick_age"]))
    return name, rows, cache_entry


HELP = {
    "http_ok": (
        "gauge",
        "1 when the lane's HTTP API answered (fork: /health returned any HTTP status; exo: /health or /state answered).",
    ),
    "up": (
        "gauge",
        "1 when the lane reports a ready model: fork /health model_ready; exo cluster: master /v1/models lists the pinned "
        "model id AND master /state has >=2 ready instances on >=2 distinct nodes AND this node's ssh state shows its exo "
        "process running (worker Studio 2 is --no-api; its up comes from the master /state, not a local listener). An exo that "
        "loads its models on request: its controller works and a model serves or is being loaded AND this node's exo runs, in the cluster.",
    ),
    "ssh_ok": (
        "gauge",
        "1 when the Mac's rig/guard state could be read over ssh (0: the Mac is unreachable, which is not the same as the server being down).",
    ),
    "guard_expected": ("gauge", "1 when a rig-first guard runs on this node and its heartbeat must be fresh."),
    "backend": ("gauge", "Backend detected over HTTP at the single master API (NODES[0]): 0 unknown/unreachable, 1 fork (/health), 2 exo cluster (/state on the Studio 1 master)."),
    "rig_hold": ("gauge", "1 while rig-hold exists: a game rig keeps the lane off on purpose."),
    "hold_local": ("gauge", "1 while hold-local-llm exists: the lane is switched off by hand/ansible."),
    "lane_held": (
        "gauge",
        "1 when the lane is intentionally off (a rig hold or a manual hold); 'down' is then expected.",
    ),
    "server_procs": (
        "gauge",
        "Processes matching the lane server on :52600 (mlx_vlm.server fork or python -m exo --api-port 52600).",
    ),
    "lock_present": ("gauge", "1 while the launcher's single-flight lock directory exists."),
    "timestamp_seconds": ("gauge", "Unix time of this node's last successful state read (alert when stale)."),
    "admission_cap": (
        "gauge",
        "Fork: configured MLX_VLM_ADMISSION_MAX_INFLIGHT (0 = cap off). Exo: EXO_MAX_CONCURRENT_REQUESTS (a slot limit "
        "that defers work, not a refusal cap).",
    ),
    "admission_refused_total": (
        "counter",
        "Fork: monotonic AdmissionMiddleware refusal count since server start (preserved across log rotation). "
        "Exo: always 0 (exo has no admission-refusal middleware; it defers at EXO_MAX_CONCURRENT_REQUESTS).",
    ),
    "in_flight": (
        "gauge",
        "Fork: latest in_flight count logged by the server. Exo: exo_requests_in_flight from /metrics (older builds: "
        "Pending/Running generation tasks in /state).",
    ),
    "last_completed_age_seconds": (
        "gauge",
        "Fork: seconds since the last 'Request completed:' line in the server log. Exo: seconds since this probe last "
        "observed exo_generation_requests_total increase (seeded at first observation of a process; resets on restart).",
    ),
    "model_listed": (
        "gauge",
        "Exo only: 1 when /v1/models lists the pinned exo model id (mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL).",
    ),
    "exo_instances": ("gauge", "Exo only, cluster-wide from the master /state: resident instances, of any model."),
    "exo_runners_ready": ("gauge", "Exo only, cluster-wide: runners of the pinned model's instance(s) in RunnerReady or RunnerRunning."),
    "exo_runners_total": ("gauge", "Exo only, cluster-wide: runners assigned to the pinned model's instance(s) in /state."),
    "exo_runners_failed": ("gauge", "Exo only, cluster-wide: runners of the pinned model's instance(s) in RunnerFailed."),
    "exo_resident": ("gauge", "Exo with models on request, cluster-wide: what serves now. 0 nothing (being loaded), 1 Qwen4, 2 DeepSeek."),
    "exo_guest_loaded": ("gauge", "Exo with models on request, cluster-wide: 1 while DeepSeek has both Studios; Qwen4's helper calls go to the cloud then."),
    "exo_home_split": ("gauge", "Exo with models on request, cluster-wide: 1 while Qwen4 serves split over both Studios, 0 whole on one or not loaded."),
    "exo_home_whole_seconds": (
        "gauge",
        "Exo with models on request, cluster-wide: how long Qwen4 has run whole on one Studio though both are there and it could be split.",
    ),
    "exo_residency_paused": ("gauge", "Exo with models on request, cluster-wide: 1 while somebody has paused loading (POST /residency/pause)."),
    "exo_residency_alerts_total": (
        "counter",
        "Exo with models on request, cluster-wide: times its controller gave up on something (a load that failed twice, a runner that can't be "
        "stopped, too many swaps in an hour), since the exo process started.",
    ),
    "exo_residency_faults_total": (
        "counter",
        "Exo with models on request, cluster-wide: requests answered 503 because of a fault (a device away, a failed load), not because the "
        "other model is in use, since the exo process started.",
    ),
    "exo_requests_total": (
        "counter",
        "Exo only: sum of exo_generation_requests_total from exo /metrics (text generations that reached a finish state, "
        "cumulative since the exo process started).",
    ),
    "exo_error_chunks_total": (
        "counter",
        "Exo only: sum of exo_chunk_events_total{kind=\"ErrorChunk\"} from exo /metrics (failed generations, cumulative).",
    ),
    "exo_tool_call_parse_failures_total": (
        "counter",
        "Exo only: sum of exo_tool_call_parse_failures_total from exo /metrics (subset of ErrorChunk failures).",
    ),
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


def master_endpoint(nodes):
    """(ip, port) of the single master API for the exo cluster (LANE_PROBE_MASTER_URL or the first node)."""
    url = os.environ.get("LANE_PROBE_MASTER_URL")
    if url:
        from urllib.parse import urlsplit

        u = urlsplit(url if "://" in url else "http://" + url)
        return u.hostname or nodes[0][2], u.port or PORT
    return nodes[0][2], PORT


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prom", default=PROM)
    ap.add_argument("--print", action="store_true", help="print the metrics instead of writing the file")
    args = ap.parse_args()
    nodes = (
        [tuple(n) for n in json.loads(os.environ["LANE_PROBE_NODES"])] if os.environ.get("LANE_PROBE_NODES") else NODES
    )
    cache = _load_cache()
    master_ip, master_port = master_endpoint(nodes)
    master_lane = read_lane(master_ip) if master_port == PORT else read_lane(master_ip, master_port)
    # One master API for the exo cluster: when the master answers as exo, every node shares that lane's cluster
    # readiness; per-node probe() then ANDs in the local ssh procs (worker studio-2 has --no-api).
    cluster_lane = dict(master_lane, master_node=nodes[0][0]) if master_lane.get("backend") == "exo" else None
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(nodes)) as pool:
        raw_results = list(pool.map(lambda n: probe(n, cache, cluster_lane), nodes))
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
