"""Offline tests for the dual-backend (fork + exo) Studio lane monitoring scripts.

Loads ansible/files/workstation/studio-llm-probe.py and local_lane_report.py and drives them with mocked HTTP
responses (/health for fork, /state + /v1/models + /metrics for exo), mocked ssh output and synthetic logs.
"""
import datetime
import importlib.util
import json
import pathlib
import re
import sqlite3
import subprocess
import sys
import time
import types

import pytest

BASE = pathlib.Path(__file__).resolve().parents[1]
PROBE_SCRIPT = BASE / "studio-llm-probe.py"
REPORT_SCRIPT = BASE / "local_lane_report.py"
MODEL_ID = "mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL"

EXO_METRICS = """# HELP exo_generation_requests_total Text-generation requests that reached a finish state.
# TYPE exo_generation_requests_total counter
exo_generation_requests_total{instance_id="i1",model_id="%(m)s",finish_reason="stop"} 7.0
exo_generation_requests_total{instance_id="i1",model_id="%(m)s",finish_reason="tool_calls"} 3.0
# TYPE exo_chunk_events_total counter
exo_chunk_events_total{kind="TokenChunk"} 500.0
exo_chunk_events_total{kind="ToolCallChunk"} 2.0
exo_chunk_events_total{kind="ErrorChunk"} 2.0
# TYPE exo_tool_call_parse_failures_total counter
exo_tool_call_parse_failures_total{instance_id="i1",model_id="%(m)s",failure_kind="malformed"} 1.0
# TYPE exo_prefix_cache_hits_total counter
exo_prefix_cache_hits_total{instance_id="i1",model_id="%(m)s",hit_kind="none"} 2.0
exo_prefix_cache_hits_total{instance_id="i1",model_id="%(m)s",hit_kind="partial"} 3.0
exo_prefix_cache_hits_total{instance_id="i1",model_id="%(m)s",hit_kind="exact"} 5.0
# TYPE exo_generation_tps histogram
exo_generation_tps_bucket{instance_id="i1",model_id="%(m)s",le="5.0"} 0.0
exo_generation_tps_bucket{instance_id="i1",model_id="%(m)s",le="10.0"} 1.0
exo_generation_tps_bucket{instance_id="i1",model_id="%(m)s",le="20.0"} 2.0
exo_generation_tps_bucket{instance_id="i1",model_id="%(m)s",le="40.0"} 6.0
exo_generation_tps_bucket{instance_id="i1",model_id="%(m)s",le="60.0"} 8.0
exo_generation_tps_bucket{instance_id="i1",model_id="%(m)s",le="80.0"} 9.0
exo_generation_tps_bucket{instance_id="i1",model_id="%(m)s",le="120.0"} 10.0
exo_generation_tps_bucket{instance_id="i1",model_id="%(m)s",le="200.0"} 10.0
exo_generation_tps_bucket{instance_id="i1",model_id="%(m)s",le="+Inf"} 10.0
exo_generation_tps_count{instance_id="i1",model_id="%(m)s"} 10.0
exo_generation_tps_sum{instance_id="i1",model_id="%(m)s"} 300.0
# TYPE exo_prompt_tps histogram
exo_prompt_tps_bucket{instance_id="i1",model_id="%(m)s",le="200.0"} 1.0
exo_prompt_tps_bucket{instance_id="i1",model_id="%(m)s",le="400.0"} 2.0
exo_prompt_tps_bucket{instance_id="i1",model_id="%(m)s",le="800.0"} 5.0
exo_prompt_tps_bucket{instance_id="i1",model_id="%(m)s",le="+Inf"} 5.0
exo_prompt_tps_count{instance_id="i1",model_id="%(m)s"} 5.0
exo_prompt_tps_sum{instance_id="i1",model_id="%(m)s"} 2600.0
exo_runners{status="RunnerReady"} 1.0
exo_instances{model_id="%(m)s"} 1.0
""" % {"m": MODEL_ID}


def exo_state(runner="RunnerReady", model_id=MODEL_ID, instances=True, tasks=None, nodes=("n1", "n2"), runners_override=None):
    """A 2-node cluster /state: two instances (i1/r1 on nodes[0], i2/r2 on nodes[1]) by default."""
    insts = {}
    runners = {}
    if instances:
        for i, (iid, rid) in enumerate((("i1", "r1"), ("i2", "r2"))):
            node = nodes[i] if i < len(nodes) else "n%d" % (i + 1)
            insts[iid] = {
                "MlxRingInstance": {
                    "shardAssignments": {
                        "modelId": model_id,
                        "runnerToShard": {rid: {}},
                        "nodeToRunner": {node: rid},
                    }
                }
            }
            runners[rid] = {runner: {}}
    if runners_override is not None:
        runners = runners_override
    state = {"instances": insts, "runners": runners, "nodeIdentities": {n: {} for n in nodes}}
    if tasks is not None:
        state["tasks"] = tasks
    return state


def exo_lane(state=None, metrics=EXO_METRICS, models=(MODEL_ID,), ready=True, requests_total=10):
    """A fake read_lane() result for probe tests (2-node cluster: 2 instances, 2 runners ready)."""
    return {
        "backend": "exo",
        "http_ok": 1,
        "up": 1 if ready else 0,
        "model_listed": 1 if MODEL_ID in models else 0,
        "exo_instances": 2,
        "exo_ready_instances": 2 if ready else 0,
        "exo_ready_nodes": 2 if ready else 0,
        "exo_runners_ready": 2 if ready else 0,
        "exo_runners_total": 2,
        "exo_runners_failed": 0,
        "exo_in_flight": 2,
        "exo_requests_total": requests_total,
        "exo_error_chunks_total": 2,
        "exo_tool_call_parse_failures_total": 1,
    }


def load_probe():
    spec = importlib.util.spec_from_file_location("studio_llm_probe", PROBE_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_report():
    spec = importlib.util.spec_from_file_location("local_lane_report", REPORT_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeHTTP:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, ip, port, path, timeout=10):
        self.calls.append((ip, port, path))
        route = self.routes.get(path, (404, "not found"))
        if callable(route):
            return route(ip, port, path)
        return route


# ---------------------------------------------------------------- probe: HTTP detection


def test_probe_detects_exo_and_readiness(monkeypatch):
    mod = load_probe()
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    fake = FakeHTTP(
        {
            "/health": (404, '{"detail":"Not Found"}'),
            "/state": (200, json.dumps(exo_state(tasks={
                "t1": {"TextGeneration": {"taskId": "t1", "taskStatus": "Running"}},
                "t2": {"TextGeneration": {"taskStatus": "Pending"}},
                "t3": {"LoadModel": {"taskStatus": "Running"}},
                "t4": {"TextGeneration": {"taskStatus": "Complete"}},
            })).encode()),
            "/v1/models": (200, json.dumps({"data": [{"id": MODEL_ID}, {"id": "other"}]}).encode()),
            "/metrics": (200, EXO_METRICS.encode()),
        }
    )
    monkeypatch.setattr(mod, "http_get", fake)
    lane = mod.read_lane("100.91.246.26")
    assert lane["backend"] == "exo"
    assert lane["http_ok"] == 1 and lane["up"] == 1
    assert lane["model_listed"] == 1
    assert lane["exo_instances"] == 2
    assert lane["exo_ready_instances"] == 2 and lane["exo_ready_nodes"] == 2
    assert lane["exo_runners_ready"] == 2 and lane["exo_runners_total"] == 2 and lane["exo_runners_failed"] == 0
    assert lane["exo_in_flight"] == 2
    assert lane["exo_requests_total"] == 10.0
    assert lane["exo_error_chunks_total"] == 2.0
    assert lane["exo_tool_call_parse_failures_total"] == 1.0


@pytest.mark.parametrize(
    "runner,models,instances,expect_up,expect_listed",
    [
        ("RunnerRunning", (MODEL_ID,), True, 1, 1),
        ("RunnerLoading", (MODEL_ID,), True, 0, 1),
        ("RunnerFailed", (MODEL_ID,), True, 0, 1),
        ("RunnerReady", ("some/other-model",), True, 0, 0),
        ("RunnerReady", (MODEL_ID,), False, 0, 1),
    ],
)
def test_probe_exo_up_requires_ready_runner_and_listed_model(monkeypatch, runner, models, instances, expect_up, expect_listed):
    mod = load_probe()
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    fake = FakeHTTP(
        {
            "/health": (404, "{}"),
            "/state": (200, json.dumps(exo_state(runner=runner, instances=instances)).encode()),
            "/v1/models": (200, json.dumps({"data": [{"id": m} for m in models]}).encode()),
            "/metrics": (200, EXO_METRICS.encode()),
        }
    )
    monkeypatch.setattr(mod, "http_get", fake)
    lane = mod.read_lane("100.91.246.26")
    assert lane["backend"] == "exo"
    assert lane["up"] == expect_up
    assert lane["model_listed"] == expect_listed


def test_probe_detects_fork(monkeypatch):
    mod = load_probe()
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(mod, "http_get", FakeHTTP({"/health": (200, b'{"model_ready": true, "loaded_model": "x"}')}))
    lane = mod.read_lane("100.91.246.26")
    assert lane == {"backend": "fork", "http_ok": 1, "up": 1}
    monkeypatch.setattr(mod, "http_get", FakeHTTP({"/health": (200, b'{"model_ready": false}')}))
    lane = mod.read_lane("100.91.246.26")
    assert lane == {"backend": "fork", "http_ok": 1, "up": 0}


def test_probe_down_lane_is_unknown_not_error(monkeypatch):
    mod = load_probe()
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    fake = FakeHTTP({})
    fake.routes = {"/health": (0, b""), "/state": (0, b"")}
    monkeypatch.setattr(mod, "http_get", fake)
    lane = mod.read_lane("100.91.246.26")
    assert lane == {"backend": None, "http_ok": 0, "up": 0}
    # /state is not queried after /health fails twice on a dead port
    assert [c[2] for c in fake.calls] == ["/health", "/health"]


def test_probe_read_lane_tries_state_after_fork_404(monkeypatch):
    mod = load_probe()
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    fake = FakeHTTP(
        {
            "/health": (404, "no"),
            "/state": (200, json.dumps(exo_state()).encode()),
            "/v1/models": (200, json.dumps({"data": [{"id": MODEL_ID}]}).encode()),
            "/metrics": (200, b"exo_generation_requests_total 1\n"),
        }
    )
    monkeypatch.setattr(mod, "http_get", fake)
    lane = mod.read_lane("100.91.246.26")
    assert lane["backend"] == "exo"
    # The last one is a 404 from an exo that doesn't load its models on request
    assert [c[2] for c in fake.calls] == ["/health", "/state", "/v1/models", "/metrics", "/residency"]


# ---------------------------------------------------------------- probe: metrics + cache + quiesce


def exo_remote_state(**over):
    state = {
        "hold_age": -1,
        "tick_age": 10,
        "hold_local": 0,
        "lock": 0,
        "fork_procs": 0,
        "exo_procs": 1,
        "procs": 1,
        "fork_cap": 0,
        "exo_cap": 6,
        "proc_start": "Mon_Dec_21_22:00:00_2026",
        "refused_seen": 0,
        "refused_total": -1,
        "in_flight": 0,
        "last_completed_age": -1,
    }
    state.update(over)
    return state


def test_probe_rows_exo_and_last_completed_cache(monkeypatch):
    mod = load_probe()
    remote = exo_remote_state()
    monkeypatch.setattr(mod, "read_state", lambda host: remote)
    lane = exo_lane(requests_total=10)
    monkeypatch.setattr(mod, "read_lane", lambda ip: lane)
    clock = iter([1000.0, 1030.0, 1060.0])
    monkeypatch.setattr(mod.time, "time", lambda: next(clock))

    name, rows, cache = mod.probe(("studio-1", "macstudio-m4-4", "ip", 0), {})
    r = dict(rows)
    assert name == "studio-1"
    assert r["backend"] == 2
    assert r["up"] == 1 and r["http_ok"] == 1 and r["ssh_ok"] == 1
    assert r["admission_cap"] == 6
    assert r["admission_refused_total"] == 0
    assert r["in_flight"] == 2
    assert r["model_listed"] == 1
    assert r["exo_instances"] == 2
    assert r["exo_runners_ready"] == 2 and r["exo_runners_total"] == 2 and r["exo_runners_failed"] == 0
    assert r["exo_requests_total"] == 10
    assert r["exo_error_chunks_total"] == 2 and r["exo_tool_call_parse_failures_total"] == 1
    assert r["last_completed_age_seconds"] == 0
    assert cache["exo_requests_total"] == 10 and cache["exo_last_completed_at"] == 1000

    # no new completion 30 s later -> age grows
    _, rows, cache = mod.probe(("studio-1", "macstudio-m4-4", "ip", 0), {"studio-1": cache})
    assert dict(rows)["last_completed_age_seconds"] == 30

    # completion counter advanced -> age resets
    lane["exo_requests_total"] = 11
    _, rows, cache = mod.probe(("studio-1", "macstudio-m4-4", "ip", 0), {"studio-1": cache})
    assert dict(rows)["last_completed_age_seconds"] == 0
    assert cache["exo_requests_total"] == 11

    text = mod.render([("studio-1", rows)])
    assert 'hermes_lane_probe_backend{node="studio-1"} 2' in text
    assert 'hermes_lane_probe_admission_cap{node="studio-1"} 6' in text
    assert 'hermes_lane_probe_exo_requests_total{node="studio-1"} 11' in text
    assert "hermes_lane_probe_last_completed_age_seconds" in text


def test_probe_fork_cache_and_refusals(monkeypatch):
    mod = load_probe()
    lane = {"backend": "fork", "http_ok": 1, "up": 1}
    monkeypatch.setattr(mod, "read_lane", lambda ip: lane)
    clock = iter([500.0, 500.0])
    monkeypatch.setattr(mod.time, "time", lambda: next(clock))
    remote = exo_remote_state(
        fork_procs=1, exo_procs=0, procs=1, fork_cap=3, exo_cap=0,
        refused_seen=1, refused_total=7, in_flight=2, last_completed_age=45,
    )
    monkeypatch.setattr(mod, "read_state", lambda host: remote)
    _, rows, cache = mod.probe(("studio-1", "h", "ip", 0), {})
    r = dict(rows)
    assert r["backend"] == 1
    assert r["admission_cap"] == 3 and r["admission_refused_total"] == 7 and r["in_flight"] == 2
    assert r["last_completed_age_seconds"] == 45
    assert cache == {"proc_start": remote["proc_start"], "refused_total": 7}

    # log rotated: no refused line seen, same server process -> carry the count forward
    remote2 = exo_remote_state(
        fork_procs=1, exo_procs=0, procs=1, fork_cap=3, exo_cap=0,
        refused_seen=0, refused_total=-1, in_flight=0, last_completed_age=-1,
    )
    monkeypatch.setattr(mod, "read_state", lambda host: remote2)
    _, rows, cache = mod.probe(("studio-1", "h", "ip", 0), {"studio-1": cache})
    assert dict(rows)["admission_refused_total"] == 7
    assert "last_completed_age_seconds" not in dict(rows)


def test_probe_quiesced_lane(monkeypatch):
    mod = load_probe()
    monkeypatch.setattr(mod, "read_lane", lambda ip: {"backend": None, "http_ok": 0, "up": 0})
    remote = exo_remote_state(
        hold_local=1, hold_age=-1, procs=0, exo_procs=0, exo_cap=0, proc_start="none",
        refused_seen=0, refused_total=-1, in_flight=0, last_completed_age=-1,
    )
    monkeypatch.setattr(mod, "read_state", lambda host: remote)
    monkeypatch.setattr(mod.time, "time", lambda: 2000.0)
    _, rows, cache = mod.probe(("studio-1", "h", "ip", 0), {})
    r = dict(rows)
    assert r["http_ok"] == 0 and r["up"] == 0 and r["backend"] == 0
    assert r["hold_local"] == 1 and r["lane_held"] == 1
    assert r["timestamp_seconds"] == 2000 and r["server_procs"] == 0
    text = mod.render([("studio-1", rows)])
    assert 'hermes_lane_probe_lane_held{node="studio-1"} 1' in text
    assert 'hermes_lane_probe_up{node="studio-1"} 0' in text


def test_probe_read_state_parses_new_remote_fields(monkeypatch):
    mod = load_probe()
    out = types.SimpleNamespace(
        returncode=0,
        stdout="\n".join(
            [
                "hold_age=-1",
                "tick_age=4",
                "hold_local=0",
                "lock=0",
                "fork_procs=0",
                "exo_procs=1",
                "procs=1",
                "fork_cap=0",
                "exo_cap=6",
                "proc_start=Mon_Dec_21_22:00:00_2026",
                "refused_seen=0",
                "refused_total=-1",
                "in_flight=0",
                "last_completed_age=-1",
            ]
        ),
    )
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: out)
    state = mod.read_state("macstudio-m4-1")
    assert state["exo_cap"] == 6 and state["fork_procs"] == 0 and state["procs"] == 1
    assert state["proc_start"] == "Mon_Dec_21_22:00:00_2026"


# ---------------------------------------------------------------- report: exo collect + windows


def epoch(text):
    return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M:%S"))


def fmt(ts_epoch):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts_epoch))


def exo_log(now):
    lines = [
        f"{fmt(now - 8 * 3600)} studio-exo-llm: launched exo pid 4242 role=master cluster=QWEN4_HOME namespace=QWEN4_HOME peers=100.66.38.13:52613",
        f"[ {fmt(now - 8 * 3600)}.100 | INFO     | exo.main:main_inner:367 ] pid = 4242",
        f"\x1b[36m[ {fmt(now - 5 * 3600)}.000 | INFO     | exo.worker.engines.mlx.generator.generate:warmup_inference:2190 ] "
        f"warming up inference for instance: {MODEL_ID}\x1b[0m",
        f"[ {fmt(now - 2 * 3600)}.000 | INFO     | exo.worker.runner.runner:handle_generation_tasks:1117 ] "
        "deferring task abc -- at concurrency limit (6/6 active)",
        f"[ {fmt(now - 1 * 3600)}.000 | ERROR    | exo.api.main:chat_completions:900 ] boom",
        "Traceback (most recent call last):",
        f"{fmt(now - 3 * 3600)} studio-exo-llm: ERROR: something failed",
    ]
    return "\n".join(lines) + "\n"


def exo_metrics(requests_total=10.0, errors=2.0, tool_parse=1.0, cache=(2.0, 3.0, 5.0), gen_count=10.0):
    return (
        f'exo_generation_requests_total{{instance_id="i1",model_id="{MODEL_ID}",finish_reason="stop"}} {requests_total}\n'
        f'exo_chunk_events_total{{kind="ErrorChunk"}} {errors}\n'
        f'exo_tool_call_parse_failures_total{{instance_id="i1",model_id="{MODEL_ID}",failure_kind="malformed"}} {tool_parse}\n'
        f'exo_prefix_cache_hits_total{{instance_id="i1",model_id="{MODEL_ID}",hit_kind="none"}} {cache[0]}\n'
        f'exo_prefix_cache_hits_total{{instance_id="i1",model_id="{MODEL_ID}",hit_kind="partial"}} {cache[1]}\n'
        f'exo_prefix_cache_hits_total{{instance_id="i1",model_id="{MODEL_ID}",hit_kind="exact"}} {cache[2]}\n'
        f'exo_generation_tps_bucket{{instance_id="i1",model_id="{MODEL_ID}",le="10.0"}} 1.0\n'
        f'exo_generation_tps_bucket{{instance_id="i1",model_id="{MODEL_ID}",le="20.0"}} 2.0\n'
        f'exo_generation_tps_bucket{{instance_id="i1",model_id="{MODEL_ID}",le="40.0"}} 6.0\n'
        f'exo_generation_tps_bucket{{instance_id="i1",model_id="{MODEL_ID}",le="60.0"}} 8.0\n'
        f'exo_generation_tps_bucket{{instance_id="i1",model_id="{MODEL_ID}",le="+Inf"}} {gen_count}\n'
        f'exo_generation_tps_count{{instance_id="i1",model_id="{MODEL_ID}"}} {gen_count}\n'
        f'exo_generation_tps_sum{{instance_id="i1",model_id="{MODEL_ID}"}} 300.0\n'
        f'exo_prompt_tps_bucket{{instance_id="i1",model_id="{MODEL_ID}",le="200.0"}} 1.0\n'
        f'exo_prompt_tps_bucket{{instance_id="i1",model_id="{MODEL_ID}",le="400.0"}} 2.0\n'
        f'exo_prompt_tps_bucket{{instance_id="i1",model_id="{MODEL_ID}",le="800.0"}} 5.0\n'
        f'exo_prompt_tps_bucket{{instance_id="i1",model_id="{MODEL_ID}",le="+Inf"}} 5.0\n'
        f'exo_prompt_tps_count{{instance_id="i1",model_id="{MODEL_ID}"}} 5.0\n'
        f'exo_prompt_tps_sum{{instance_id="i1",model_id="{MODEL_ID}"}} 2600.0\n'
    )


def report_ssh(log_text, stamp=None):
    stamp = stamp if stamp is not None else {"backend": "exo", "model_id": MODEL_ID, "exo_git": "abc1234", "started": "2026-12-21 22:00:00"}

    def fake_ssh(host, cmd, timeout=60):
        if "studio-llm.log" in cmd:
            return log_text
        if "stamp.json" in cmd:
            return json.dumps(stamp)
        if "sysctl" in cmd:
            return "120000 512.5 85 1234"
        return ""

    return fake_ssh


def report_http_exo(state=None, metrics=None):
    state = state if state is not None else exo_state()
    metrics = metrics if metrics is not None else exo_metrics()
    return FakeHTTP(
        {
            "/health": (404, "{}"),
            "/state": (200, json.dumps(state)),
            "/v1/models": (200, json.dumps({"data": [{"id": MODEL_ID}]})),
            "/metrics": (200, metrics),
        }
    )


def test_report_collect_exo_from_state_and_metrics(monkeypatch):
    mod = load_report()
    now = epoch("2026-12-21 23:00:00")
    monkeypatch.setattr(mod, "ssh", report_ssh(exo_log(now)))
    monkeypatch.setattr(mod, "http_get", report_http_exo())
    d, snap = mod.collect("macstudio-m4-1", "100.91.246.26", 24, now, [])
    assert d["backend"] == "exo"
    assert d["health"]["model_ready"] is True
    assert d["health"]["loaded_model"] == MODEL_ID
    assert d["loads"] == 1 and d["loadsr"] == 1
    assert d["n500"] == 2  # cumulative: the exo process started 8 h ago, inside the 24 h report window
    assert d["n500r"] is None  # no snapshot brackets the 6 h window and the process is older than 6 h: not fabricated
    assert d["n404"] is None and d["n404r"] is None
    assert d["n503"] == 0
    assert d["req"] == 10
    exo = d["exo"]
    assert exo["available"] is True
    assert exo["requests"] == 10 and exo["requests_6h"] is None
    assert exo["error_chunks"] == 2 and exo["error_chunks_6h"] is None
    assert exo["tool_parse"] == 1 and exo["tool_parse_6h"] is None
    assert exo["cache_total"] == 10
    assert exo["cache_hit_ratio"] == pytest.approx(0.8)
    assert exo["cache_total_6h"] is None and exo["cache_hit_ratio_6h"] is None
    assert exo["decode_n"] == 10
    assert exo["decode_p50"] == pytest.approx(35.0)
    assert exo["prefill_n"] == 5.0
    assert exo["prefill_p50"] is not None and 200 < exo["prefill_p50"] < 800
    assert exo["deferrals"] == 1 and exo["deferrals_6h"] == 1
    assert d["errs"]["traceback"] == 1
    assert d["errs"]["launcher_error"] == 1
    assert snap is not None and snap["ts"] == now
    assert snap["proc_started_ts"] == now - 8 * 3600


def test_report_exo_window_deltas_from_snapshot(monkeypatch):
    mod = load_report()
    now = epoch("2026-12-21 23:00:00")
    monkeypatch.setattr(mod, "ssh", report_ssh(exo_log(now)))
    prev_metrics = exo_metrics(requests_total=4.0, errors=1.0, tool_parse=0.0, cache=(2.0, 1.0, 1.0), gen_count=4.0)
    prev = mod.exo_make_snapshot(mod.parse_prom_text(prev_metrics), now - 6 * 3600, now - 8 * 3600)
    monkeypatch.setattr(mod, "http_get", report_http_exo())
    d, snap = mod.collect("macstudio-m4-1", "100.91.246.26", 24, now, [prev])
    exo = d["exo"]
    # 24 h window was not bracketed by a snapshot; the process started 8 h ago, so cumulative counters are within it
    assert exo["requests"] == 10.0
    # 6 h window uses the snapshot at ~now-6h
    assert exo["requests_6h"] == 6.0
    assert exo["error_chunks_6h"] == 1.0
    assert exo["tool_parse_6h"] == 1.0
    assert exo["cache_total_6h"] == 6.0
    assert exo["cache_hit_ratio_6h"] == pytest.approx(6.0 / 6.0)  # delta cache: none=0 partial=2 exact=4 -> 6/6
    # decode/prefill bars use the 24 h report window: no 24 h snapshot, process started 8 h ago -> cumulative
    assert exo["decode_n"] == 10
    assert snap["ts"] == now


def test_report_exo_window_omitted_when_unknown(monkeypatch):
    mod = load_report()
    now = epoch("2026-12-21 23:00:00")
    # no snapshot and no process-start marker (log rotated) -> windows cannot be computed honestly
    log = "\n".join(
        line
        for line in exo_log(now).splitlines()
        if "launched exo pid" not in line and "pid = 4242" not in line
    )
    monkeypatch.setattr(mod, "ssh", report_ssh(log))
    monkeypatch.setattr(mod, "http_get", report_http_exo())
    d, snap = mod.collect("macstudio-m4-1", "100.91.246.26", 24, now, [])
    assert d["backend"] == "exo"
    assert snap["proc_started_ts"] is None
    assert d["exo"]["requests"] is None and d["exo"]["requests_6h"] is None
    assert d["req"] is None
    assert d["n500"] is None and d["n500r"] is None


# ---------------------------------------------------------------- report: fork path unchanged + main output


FORK_METRICS_UNUSED = ""


def fork_log(now):
    lines = [
        f"{fmt(now - 5 * 3600)},000 - INFO - Loading model: /models/x",
        f"{fmt(now - 4 * 3600)},000 - INFO - Prefill started: request=a class=interactive queue_wait=0.5s",
        f"{fmt(now - 4 * 3600)},100 - INFO - Prefill completed: request=a prompt_tokens=8000 cached_tokens=50 elapsed=2.0s",
        f"{fmt(now - 4 * 3600)},200 - INFO - Decode completed: request=a generated_tokens=200 elapsed=4.0s rate=50.0 tok/s",
        f"{fmt(now - 4 * 3600)},300 - INFO - Request completed: endpoint=/chat/completions in_flight=0",
        f"{fmt(now - 3 * 3600)},000 - INFO - Prefill started: request=b class=background queue_wait=1.5s",
        f"{fmt(now - 3 * 3600)},100 - INFO - Prefill completed: request=b prompt_tokens=12000 cached_tokens=11000 elapsed=1.0s",
        f"{fmt(now - 3 * 3600)},200 - INFO - Decode completed: request=b generated_tokens=300 elapsed=5.0s rate=60.0 tok/s",
        f"{fmt(now - 3 * 3600)},300 - INFO - Request completed: endpoint=/chat/completions in_flight=0",
        f"{fmt(now - 2 * 3600)},000 - INFO - Request started: endpoint=/chat/completions stream=True in_flight=1",
        f'INFO:     10.0.0.5:1234 - "POST /v1/chat/completions HTTP/1.1" 404 Not Found',
        f'INFO:     10.0.0.5:1234 - "POST /v1/chat/completions HTTP/1.1" 500 Internal Server Error',
        f"{fmt(now - 1 * 3600)},000 - INFO - Admission refused: refused_total=3",
    ]
    return "\n".join(lines) + "\n"


def report_http_fork():
    return FakeHTTP({"/health": (200, json.dumps({"model_ready": True, "loaded_model": "/models/x--q4"}))})


def make_state_db(path):
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE session_model_usage (task TEXT, billing_provider TEXT, billing_base_url TEXT, api_call_count INTEGER, last_seen REAL)"
    )
    now = time.time()
    con.executemany(
        "INSERT INTO session_model_usage VALUES (?,?,?,?,?)",
        [
            ("background_review", "studio-mlx", "http://100.91.246.26:52600/v1", 9, now),
            ("background_review", "nous", "https://cloud", 1, now),
            ("memory_extraction", "studio-mlx-2", "http://100.66.38.13:52600/v1", 4, now),
        ],
    )
    con.commit()
    con.close()


def test_report_collect_fork_unchanged(monkeypatch):
    mod = load_report()
    now = epoch("2026-12-21 23:00:00")
    monkeypatch.setattr(mod, "ssh", report_ssh(fork_log(now), stamp={"fork_version": "0.8.3+adurham.9", "started": "2026-12-21 18:00:00"}))
    monkeypatch.setattr(mod, "http_get", report_http_fork())
    d, snap = mod.collect("macstudio-m4-1", "100.91.246.26", 24, now, [])
    assert d["backend"] == "fork" and snap is None
    assert d["health"]["model_ready"] is True
    assert d["req"] == 2
    assert d["n404"] == 1 and d["n500"] == 1 and d["n503"] == 1
    assert d["loads"] == 1 and d["loadsr"] == 1
    assert d["iwait_6h"] == [0.5] and d["bwait_6h"] == [1.5]
    assert d["decode_long"] == [50.0, 60.0]
    assert len(d["prefill_cold"]) == 1 and d["prefill_cold"][0] == 4000.0
    assert "exo" not in d or d.get("exo") is None


def test_report_main_exo_outputs(monkeypatch, tmp_path):
    mod = load_report()
    now = float(int(time.time()))
    monkeypatch.setattr(mod, "NODES", [("studio-1", "macstudio-m4-1", "100.91.246.26")])
    monkeypatch.setattr(mod, "ssh", report_ssh(exo_log(now)))
    monkeypatch.setattr(mod, "http_get", report_http_exo())
    db = tmp_path / "state.db"
    make_state_db(str(db))
    prom = tmp_path / "lane.prom"
    summary = tmp_path / "summary.txt"
    cache = tmp_path / "snapshots.json"
    # pre-seed the 6 h snapshot so the *_6h metrics are real deltas: current total 10 vs 4 six hours ago
    prev_metrics = exo_metrics(requests_total=4.0, errors=1.0, tool_parse=0.0, cache=(2.0, 1.0, 1.0), gen_count=4.0)
    prev = mod.exo_make_snapshot(mod.parse_prom_text(prev_metrics), now - 6 * 3600, now - 8 * 3600)
    cache.write_text(json.dumps({"studio-1": [prev]}))
    rc = mod.main(
        [
            "--hours", "24",
            "--host", "macstudio-m4-1",
            "--prom", str(prom),
            "--summary", str(summary),
            "--state-db", str(db),
            "--cache", str(cache),
        ]
    )
    assert rc == 0
    text = prom.read_text()
    assert 'hermes_local_lane_backend{node="studio-1"} 2' in text
    assert 'hermes_local_lane_up{node="studio-1"} 1' in text
    assert 'hermes_local_lane_requests_completed{node="studio-1",window_hours="24"} 10' in text
    assert 'hermes_local_lane_http_500{node="studio-1"} 2' in text
    assert 'hermes_local_lane_http_500_6h{node="studio-1"} 1' in text
    assert "hermes_local_lane_http_404{" not in text
    assert "hermes_local_lane_interactive_wait_seconds_6h" not in text
    assert "hermes_local_lane_background_requests_6h" not in text
    assert 'hermes_local_lane_cache_hit_ratio{node="studio-1"} 0.8' in text
    assert 'hermes_local_lane_cache_continuations_6h{node="studio-1"} 6' in text
    assert 'hermes_local_lane_cache_hit_ratio_6h{node="studio-1"} 1.0' in text
    assert 'hermes_local_lane_decode_tok_s{node="studio-1",quantile="0.5"}' in text
    assert 'hermes_local_lane_prefill_cold_tok_s{node="studio-1",quantile="0.5"}' in text
    assert 'hermes_local_lane_tool_parse_failures{node="studio-1"} 1' in text
    assert 'hermes_local_lane_tool_parse_failures_6h{node="studio-1"} 1' in text
    assert 'hermes_local_lane_queue_deferrals{node="studio-1"} 1' in text
    assert 'hermes_local_lane_admission_refused{node="studio-1"} 0' in text
    assert 'hermes_local_lane_bars_failed{node="studio-1"}' in text
    assert "backend=exo" in summary.read_text()
    saved = json.loads(cache.read_text())
    assert "studio-1" in saved and len(saved["studio-1"]) == 2
    assert saved["studio-1"][-1]["ts"] >= now


def test_report_main_fork_outputs(monkeypatch, tmp_path):
    mod = load_report()
    now = float(int(time.time()))
    monkeypatch.setattr(mod, "NODES", [("studio-1", "macstudio-m4-1", "100.91.246.26")])
    monkeypatch.setattr(mod, "ssh", report_ssh(fork_log(now), stamp={"fork_version": "0.8.3+adurham.9", "started": "2026-12-21 18:00:00"}))
    monkeypatch.setattr(mod, "http_get", report_http_fork())
    db = tmp_path / "state.db"
    make_state_db(str(db))
    prom = tmp_path / "lane.prom"
    summary = tmp_path / "summary.txt"
    cache = tmp_path / "snapshots.json"
    rc = mod.main(
        [
            "--hours", "24",
            "--host", "macstudio-m4-1",
            "--prom", str(prom),
            "--summary", str(summary),
            "--state-db", str(db),
            "--cache", str(cache),
        ]
    )
    assert rc == 0
    text = prom.read_text()
    assert 'hermes_local_lane_backend{node="studio-1"} 1' in text
    assert 'hermes_local_lane_up{node="studio-1"} 1' in text
    assert 'hermes_local_lane_http_404{node="studio-1"} 1' in text
    assert 'hermes_local_lane_http_500{node="studio-1"} 1' in text
    assert 'hermes_local_lane_interactive_requests_6h{node="studio-1"} 1' in text
    assert 'hermes_local_lane_background_requests_6h{node="studio-1"} 1' in text
    assert 'hermes_local_lane_decode_tok_s{node="studio-1",quantile="0.5"} 60.0' in text
    assert 'hermes_local_lane_prefill_big_seconds' in text
    assert "backend=fork" in summary.read_text()
    assert not cache.exists()


def test_report_hist_quantile_and_prom_parser():
    mod = load_report()
    metrics = mod.parse_prom_text(EXO_METRICS)
    hist = mod.prom_hist(metrics, "exo_generation_tps")
    assert hist["count"] == 10.0
    assert hist["buckets"][-1][0] == "+Inf"
    assert mod.hist_quantile(hist, 0.5) == pytest.approx(35.0)
    assert mod.hist_quantile({"buckets": [], "count": 0.0, "sum": 0.0}, 0.5) is None
    assert mod.prom_sum(metrics, "exo_tool_call_parse_failures_total") == 1.0
    assert mod.prom_sum(metrics, "exo_prefix_cache_hits_total", hit_kind="exact") == 5.0


# ---------------------------------------------------------------- cluster semantics (one master API, 2 nodes)


def test_probe_exo_up_requires_two_ready_instances_on_distinct_nodes(monkeypatch):
    mod = load_probe()
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    one_node_state = exo_state(nodes=("n1", "n1"))
    fake = FakeHTTP(
        {
            "/health": (404, "{}"),
            "/state": (200, json.dumps(one_node_state).encode()),
            "/v1/models": (200, json.dumps({"data": [{"id": MODEL_ID}]}).encode()),
            "/metrics": (200, EXO_METRICS.encode()),
        }
    )
    monkeypatch.setattr(mod, "http_get", fake)
    lane = mod.read_lane("100.91.246.26")
    assert lane["backend"] == "exo" and lane["up"] == 0 and lane["exo_ready_nodes"] == 1

    single = exo_state()
    single["instances"].pop("i2")
    fake.routes["/state"] = (200, json.dumps(single).encode())
    lane = mod.read_lane("100.91.246.26")
    assert lane["up"] == 0 and lane["exo_ready_instances"] == 1


def test_probe_cluster_worker_up_derives_from_master_and_ssh_procs(monkeypatch):
    mod = load_probe()
    lane = exo_lane(ready=True)
    monkeypatch.setattr(mod, "read_lane", lambda *a, **k: (_ for _ in ()).throw(AssertionError("worker must not probe local API")))

    remote = exo_remote_state(procs=1, exo_procs=1)
    monkeypatch.setattr(mod, "read_state", lambda host: remote)
    name, rows, _ = mod.probe(("studio-2", "macstudio-m4-2", "100.66.38.13", 1), {}, cluster_lane=lane)
    r = dict(rows)
    assert name == "studio-2" and r["up"] == 1 and r["backend"] == 2 and r["server_procs"] == 1

    down = exo_remote_state(procs=0, exo_procs=0)
    monkeypatch.setattr(mod, "read_state", lambda host: down)
    _, rows, _ = mod.probe(("studio-2", "macstudio-m4-2", "100.66.38.13", 1), {}, cluster_lane=lane)
    assert dict(rows)["up"] == 0

    # cluster not ready on master -> both nodes up 0 even with procs running
    monkeypatch.setattr(mod, "read_state", lambda host: remote)
    _, rows, _ = mod.probe(("studio-1", "macstudio-m4-1", "100.91.246.26", 0), {}, cluster_lane=exo_lane(ready=False))
    assert dict(rows)["up"] == 0


def test_probe_main_reads_master_api_once_for_both_nodes(monkeypatch, tmp_path):
    mod = load_probe()
    calls = []
    lane = exo_lane(ready=True)

    def fake_read_lane(ip, port=mod.PORT):
        calls.append((ip, port))
        return dict(lane)

    monkeypatch.setattr(mod, "read_lane", fake_read_lane)
    monkeypatch.setattr(mod, "read_state", lambda host: exo_remote_state(procs=1, exo_procs=1))
    monkeypatch.setattr(mod.time, "time", lambda: 1234.0)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mod, "NODES", [("studio-1", "macstudio-m4-1", "100.91.246.26", 0),
                                       ("studio-2", "macstudio-m4-2", "100.66.38.13", 1)])
    import io
    import sys

    out = io.StringIO()
    monkeypatch.setattr(sys, "argv", ["studio-llm-probe.py", "--print"])
    monkeypatch.setattr(sys, "stdout", out)
    assert mod.main() == 0
    text = out.getvalue()
    assert calls == [("100.91.246.26", mod.PORT)]
    assert 'hermes_lane_probe_up{node="studio-1"} 1' in text
    assert 'hermes_lane_probe_up{node="studio-2"} 1' in text
    assert 'hermes_lane_probe_backend{node="studio-2"} 2' in text
    assert 'hermes_lane_probe_exo_instances{node="studio-2"} 2' in text


def test_report_exo_health_requires_cluster_shape(monkeypatch):
    mod = load_report()
    monkeypatch.setattr(mod, "http_get", FakeHTTP({"/v1/models": (200, json.dumps({"data": [{"id": MODEL_ID}]}))}))
    one = exo_state()
    one["instances"].pop("i2")
    assert mod.exo_health(one, "ip")["model_ready"] is False
    same = exo_state(nodes=("n1", "n1"))
    assert mod.exo_health(same, "ip")["model_ready"] is False
    assert mod.exo_health(exo_state(), "ip")["model_ready"] is True


def _cluster_report_ssh(log_text, stamp, sysinfo_by_host):
    def fake_ssh(host, cmd, timeout=60):
        if "studio-llm.log" in cmd:
            return log_text
        if "stamp.json" in cmd:
            return json.dumps(stamp)
        if "sysctl" in cmd:
            return sysinfo_by_host[host]
        return ""

    return fake_ssh


def test_report_main_cluster_worker_up_from_master_and_procs(monkeypatch, tmp_path):
    mod = load_report()
    now = float(int(time.time()))
    monkeypatch.setattr(mod, "NODES", [("studio-1", "macstudio-m4-1", "100.91.246.26"),
                                       ("studio-2", "macstudio-m4-2", "100.66.38.13")])
    stamp = {"backend": "exo", "role": "master", "model_id": MODEL_ID, "exo_git": "abc1234", "started": "2026-12-21 22:00:00"}
    ssh_healthy = _cluster_report_ssh(exo_log(now), stamp,
                                      {"macstudio-m4-1": "120000 512.5 85 1234", "macstudio-m4-2": "120000 512.5 85 1234"})
    monkeypatch.setattr(mod, "ssh", ssh_healthy)
    monkeypatch.setattr(mod, "http_get", report_http_exo())
    db = tmp_path / "state.db"
    make_state_db(str(db))
    prom = tmp_path / "lane.prom"
    summary = tmp_path / "summary.txt"
    cache = tmp_path / "snapshots.json"
    rc = mod.main(["--hours", "24", "--host", "macstudio-m4-1", "--prom", str(prom), "--summary", str(summary),
                   "--state-db", str(db), "--cache", str(cache)])
    assert rc == 0
    text = prom.read_text()
    assert 'hermes_local_lane_up{node="studio-1"} 1' in text
    assert 'hermes_local_lane_up{node="studio-2"} 1' in text
    assert 'hermes_local_lane_backend{node="studio-2"} 2' in text

    # worker process gone: studio-2 up 0 while the master node stays up
    ssh_worker_down = _cluster_report_ssh(exo_log(now), stamp,
                                          {"macstudio-m4-1": "120000 512.5 85 1234", "macstudio-m4-2": "120000 512.5 85 "})
    monkeypatch.setattr(mod, "ssh", ssh_worker_down)
    prom2 = tmp_path / "lane2.prom"
    rc = mod.main(["--hours", "24", "--host", "macstudio-m4-1", "--prom", str(prom2), "--summary", str(summary),
                   "--state-db", str(db), "--cache", str(cache)])
    assert rc == 0
    text2 = prom2.read_text()
    assert 'hermes_local_lane_up{node="studio-1"} 1' in text2
    assert 'hermes_local_lane_up{node="studio-2"} 0' in text2


# ---------------------------------------------------------------- exo builds with the 2026-12 upstream merge


def seen(seconds_ago):
    at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds_ago)
    return at.isoformat().replace("+00:00", "Z")


def read_exo_lane(monkeypatch, state, metrics=EXO_METRICS):
    mod = load_probe()
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    routes = {
        "/health": (404, "{}"),
        "/state": (200, json.dumps(state).encode()),
        "/v1/models": (200, json.dumps({"data": [{"id": MODEL_ID}]}).encode()),
        "/metrics": (200, metrics.encode()),
    }
    monkeypatch.setattr(mod, "http_get", FakeHTTP(routes))
    return mod.read_lane("100.91.246.26")


def test_probe_in_flight_comes_from_the_gauge_when_exo_has_it(monkeypatch):
    # requests are no longer in /state: "tasks" only holds the workers' own (loading a model, say)
    state = exo_state(tasks={"t1": {"LoadModel": {"taskStatus": "Running"}}})
    metrics = EXO_METRICS + '\nexo_requests_in_flight{node_id="n1"} 3.0\n'
    assert read_exo_lane(monkeypatch, state, metrics)["exo_in_flight"] == 3


def test_probe_does_not_count_the_lane_of_a_node_unseen_for_30s(monkeypatch):
    # exo keeps a node that died without saying so, and its "ready" runner, in /state for up to 5.5 minutes
    state = exo_state()
    state["lastSeen"] = {"n1": seen(1), "n2": seen(5)}
    assert read_exo_lane(monkeypatch, state)["up"] == 1
    state["lastSeen"]["n2"] = seen(45)
    lane = read_exo_lane(monkeypatch, state)
    assert (lane["up"], lane["exo_ready_instances"], lane["exo_instances"]) == (0, 1, 2)


LAUNCHER = pathlib.Path(__file__).resolve().parents[3] / "roles/studio_llm/templates/studio-exo-llm.sh.j2"


def test_launcher_worker_adopts_its_own_exo_before_it_looks_for_a_listener():
    """A --no-api node listens on the API port too, so the port check alone would take the lane's own exo for a stranger."""
    text = LAUNCHER.read_text(encoding="utf-8")
    worker = text[text.index('ATTACH=0\nif [ "$ROLE" = worker ]; then') :]
    worker = worker[: worker.index('elif curl -sf -m 5 "$API/state"')]
    assert worker.index("pgrep -f") < worker.index("lsof -nP")


# ---------------------------------------------------------------- an exo that loads its models on request (GET /residency)

GUEST_ID = "LibertAIDAI/DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw"


def residency(resident="home", state="steady", beat=0.4, alerts=0, refusals=None, form=None):
    return {
        "state": state,
        "resident": resident,
        "beatSecondsAgo": beat,
        "alerts": alerts,
        "refusals": refusals or {},
        "models": {"home": {"modelId": MODEL_ID}, "guest": {"modelId": GUEST_ID}},
        "homeForm": form,
    }


def on_request_routes(said, nodes=("n1", "n2"), instances=None):
    state = {"instances": instances or {}, "runners": {}, "lastSeen": {n: seen(1) for n in nodes}}
    return {
        "/health": (404, "no"),
        "/state": (200, json.dumps(state).encode()),
        "/v1/models": (200, json.dumps({"data": [{"id": MODEL_ID}, {"id": "qwen4-if-loaded"}]}).encode()),
        "/metrics": (200, EXO_METRICS.encode()),
        "/residency": (200, json.dumps(said).encode()),
    }


def probe_both(monkeypatch, said, nodes=("n1", "n2"), procs=(1, 1)):
    """The probe's rows for each Studio, from one read of the master's API"""
    mod = load_probe()
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(mod, "http_get", FakeHTTP(on_request_routes(said, nodes)))
    by_host = dict(zip(("macstudio-m4-1", "macstudio-m4-2"), procs, strict=True))
    monkeypatch.setattr(mod, "read_state", lambda host: exo_remote_state(procs=by_host[host]))
    lane = dict(mod.read_lane("100.91.246.26"), master_node="studio-1")
    return [dict(mod.probe(node, {}, lane)[1]) for node in mod.NODES]


@pytest.mark.parametrize(
    ("said", "up", "resident"),
    [
        (residency("home"), 1, 1),  # one Qwen4 instance is its state of rest: no outage
        (residency("guest"), 1, 2),
        (residency(None, "moving"), 1, 0),
        (residency(None, "paused"), 1, 0),
        (residency(None, "steady"), 0, 0),
        (residency("home", beat=90), 0, 1),  # its controller has stopped
    ],
)
def test_probe_an_exo_that_loads_on_request_says_itself_whether_it_is_well(monkeypatch, said, up, resident):
    one, two = probe_both(monkeypatch, said)
    assert (one["up"], two["up"]) == (up, up)
    assert (one["exo_resident"], one["exo_guest_loaded"]) == (resident, int(resident == 2))


def test_probe_the_other_studio_needs_its_exo_and_the_cluster_but_no_model(monkeypatch):
    assert [row["up"] for row in probe_both(monkeypatch, residency("home"), procs=(1, 0))] == [1, 0]
    assert [row["up"] for row in probe_both(monkeypatch, residency("home"), nodes=("n1",))] == [1, 0]


def test_probe_tells_faults_from_the_rules_at_work(monkeypatch):
    refusals = {"home:other_model_in_use": 40, "home:not_loaded": 900, "guest:device_away": 2, "guest:load_failed": 3}
    one, _ = probe_both(monkeypatch, residency("guest", alerts=1, refusals=refusals))
    assert (one["exo_residency_faults_total"], one["exo_residency_alerts_total"], one["exo_residency_paused"]) == (5, 1, 0)


@pytest.mark.parametrize(
    ("form", "split", "whole"),
    [
        ({"now": "split", "wholeForSeconds": 0}, 1, 0),
        ({"now": "whole", "wholeForSeconds": 40000}, 0, 40000),
        ({"now": None, "wholeForSeconds": 0}, 0, 0),
        (None, 0, 0),  # it is only meant to run whole
    ],
)
def test_probe_says_how_qwen4_runs(monkeypatch, form, split, whole):
    one, _ = probe_both(monkeypatch, residency(form=form))
    assert (one["exo_home_split"], one["exo_home_whole_seconds"]) == (split, whole)


def test_the_alert_rules_are_what_their_generator_writes(tmp_path):
    """Grafana gets the generated file: a rule added to the generator alone never fires. And each rule reads something the probe writes."""
    repo = BASE.parents[2]
    script = tmp_path / "scripts/gen_studio_llm_alert_rules.py"
    written = tmp_path / "ansible/roles/grafana/files/alerting_rules_studio_llm.yml"
    script.parent.mkdir()
    written.parent.mkdir(parents=True)
    script.write_text((repo / "scripts" / script.name).read_text())
    subprocess.run([sys.executable, str(script)], check=True, capture_output=True, timeout=60)
    text = written.read_text()
    assert text == (repo / written.relative_to(tmp_path)).read_text()
    read = set(re.findall(r"hermes_lane_probe_(\w+?)(?=[{)\[ ])", text))
    assert "exo_home_whole_seconds" in read
    assert read <= set(load_probe().HELP)


def test_probe_writes_help_for_every_new_metric(monkeypatch):
    mod = load_probe()
    rows = [("studio-1", [(key, 1) for key in mod.residency_result(residency())])]
    text = mod.render(rows)
    for key in mod.residency_result(residency()):
        assert f"# HELP hermes_lane_probe_{key} " in text


@pytest.mark.parametrize(("resident", "loaded"), [("home", MODEL_ID), ("guest", GUEST_ID), (None, "none (moving)")])
def test_report_health_of_an_exo_that_loads_on_request(monkeypatch, resident, loaded):
    mod = load_report()
    said = residency(resident, "steady" if resident else "moving")
    monkeypatch.setattr(mod, "http_get", FakeHTTP({k: (s, b.decode() if isinstance(b, bytes) else b) for k, (s, b) in on_request_routes(said).items()}))
    health = mod.exo_health({"instances": {}, "runners": {}}, "100.91.246.26")
    assert (health["model_ready"], health["loaded_model"], health["on_request"]) == (True, loaded, True)


@pytest.mark.parametrize(("resident", "told"), [("home", True), ("guest", False), (None, True)])
def test_report_leaves_out_the_swap_that_deepseek_makes(monkeypatch, tmp_path, resident, told):
    """About 10 GB on both Studios while it is loaded, and the alert on swapping reads this figure until the next report, six hours later. (None: today's
    lane, which says nothing of itself)"""
    mod = load_report()
    monkeypatch.setattr(mod, "NODES", [("studio-1", "macstudio-m4-1", "100.91.246.26"), ("studio-2", "macstudio-m4-2", "100.66.38.13")])
    lines = {host: "120000 10112.5 85 1234" for host in ("macstudio-m4-1", "macstudio-m4-2")}
    stamp = {"backend": "exo", "role": "master", "model_id": MODEL_ID, "exo_git": "abc1234", "started": "2026-12-21 22:00:00"}
    monkeypatch.setattr(mod, "ssh", _cluster_report_ssh(exo_log(float(int(time.time()))), stamp, lines))
    usual = report_http_exo()
    said = json.dumps(residency(resident, "steady")) if resident else "{}"
    monkeypatch.setattr(mod, "http_get", lambda ip, port, path, *a, **k: (200 if resident else 404, said) if path == "/residency" else usual(ip, port, path, *a, **k))
    database, prom = tmp_path / "state.db", tmp_path / "lane.prom"
    make_state_db(str(database))
    paths = ["--prom", str(prom), "--summary", str(tmp_path / "s.txt"), "--state-db", str(database), "--cache", str(tmp_path / "c.json")]
    assert mod.main(["--hours", "24", "--host", "macstudio-m4-1", *paths]) == 0
    text = prom.read_text()
    for node in ("studio-1", "studio-2"):
        assert (f'hermes_local_lane_swap_used_mb{{node="{node}"}} 10112.5' in text) == told, node
        assert f'hermes_local_lane_disk_free_gb{{node="{node}"}} 85' in text


def test_report_speeds_and_cache_hits_are_qwen4s_alone():
    """DeepSeek in the same exo decodes at 21-31 tok/s: that isn't a slow Qwen4"""
    mod = load_report()
    ours = EXO_METRICS
    both = ours + ours.replace(MODEL_ID, GUEST_ID).replace('instance_id="i1"', 'instance_id="i2"')
    alone, mixed = (mod.exo_make_snapshot(mod.parse_prom_text(text), 0) for text in (ours, both))
    assert mixed["hists"] == alone["hists"]
    for key in ("cache_none", "cache_partial", "cache_exact"):
        assert mixed["scalars"][key] == alone["scalars"][key]
    assert mixed["scalars"]["requests_total"] == 2 * alone["scalars"]["requests_total"]
