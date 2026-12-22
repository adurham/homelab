"""Tests for m0/q4_state.py (exo /state interpretation used by the dsv41 shell helpers)."""
import importlib.util
import json
import pathlib
import subprocess
import sys

BASE = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = BASE / "m0" / "q4_state.py"


def load():
    spec = importlib.util.spec_from_file_location("q4_state", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def state(runners, instances=None):
    inst = instances if instances is not None else {
        "inst1": {
            "MlxRingInstance": {
                "shardAssignments": {
                    "modelId": "mlx-community/Qwen4-35B-A3B-oQ8e-mtp.REAL",
                    "runnerToShard": {"r1": {}},
                    "nodeToRunner": {"n1": "r1"},
                }
            }
        }
    }
    return {"instances": inst, "runners": runners}


def test_ready_when_runner_ready():
    mod = load()
    assert mod.verdict_of(state({"r1": {"RunnerReady": {"prefillServerPort": None}}})) == "ready"
    assert mod.verdict_of(state({"r1": {"RunnerRunning": {}}})) == "ready"


def test_loading_then_noinstance():
    mod = load()
    assert mod.verdict_of(state({"r1": {"RunnerLoading": {"layersLoaded": 1}}})) == "loading"
    assert mod.verdict_of(state({}, instances={})) == "noinstance"
    # instance present but runner missing from state: loading, not ready
    assert mod.verdict_of(state({})) == "loading"


def test_notjson_for_fork_or_non_exo_body():
    mod = load()
    assert mod.verdict_of(None) == "notjson"
    assert mod.verdict_of({"error": "nope"}) == "notjson"
    assert mod.verdict_of("html") == "notjson"


def test_model_of_instance():
    mod = load()
    doc = state({"r1": {"RunnerReady": {}}})
    assert mod.model_of(doc) == "mlx-community/Qwen4-35B-A3B-oQ8e-mtp.REAL"
    assert mod.model_of({"instances": {}}) == ""
    assert mod.model_of(None) == ""


def test_cli_reads_stdin():
    doc = json.dumps(state({"r1": {"RunnerReady": {}}}))
    r = subprocess.run([sys.executable, str(SCRIPT), "verdict"], input=doc, text=True, capture_output=True)
    assert r.returncode == 0 and r.stdout.strip() == "ready"
    r = subprocess.run([sys.executable, str(SCRIPT), "model"], input=doc, text=True, capture_output=True)
    assert r.returncode == 0 and r.stdout.strip() == "mlx-community/Qwen4-35B-A3B-oQ8e-mtp.REAL"
    r = subprocess.run([sys.executable, str(SCRIPT), "verdict"], input="not json", text=True, capture_output=True)
    assert r.returncode == 0 and r.stdout.strip() == "notjson"
