"""Tests for m0/q4_state.py (exo cluster /state interpretation used by the dsv41 shell helpers)."""
import importlib.util
import json
import pathlib
import subprocess
import sys

BASE = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = BASE / "m0" / "q4_state.py"
MODEL = "mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL"


def load():
    spec = importlib.util.spec_from_file_location("q4_state", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def inst(iid, rid, node, model_id=MODEL):
    return {
        iid: {
            "MlxRingInstance": {
                "shardAssignments": {
                    "modelId": model_id,
                    "runnerToShard": {rid: {}},
                    "nodeToRunner": {node: rid},
                }
            }
        }
    }


def cluster_state(runners=None, instances=None):
    if instances is None:
        instances = {}
        instances.update(inst("i1", "r1", "n1"))
        instances.update(inst("i2", "r2", "n2"))
    if runners is None:
        runners = {"r1": {"RunnerReady": {}}, "r2": {"RunnerReady": {}}}
    return {"instances": instances, "runners": runners, "nodeIdentities": {"n1": {}, "n2": {}}}


def test_ready_requires_two_instances_on_distinct_nodes():
    mod = load()
    assert mod.verdict_of(cluster_state()) == "ready"
    assert mod.verdict_of(cluster_state(runners={"r1": {"RunnerRunning": {}}, "r2": {"RunnerRunning": {}}})) == "ready"
    one = cluster_state(instances=inst("i1", "r1", "n1"))
    assert mod.verdict_of(one) == "loading"          # single-node is NOT a ready cluster lane
    assert mod.verdict_of(one, min_ready=1) == "ready"
    same_node = {}
    same_node.update(inst("i1", "r1", "n1"))
    same_node.update(inst("i2", "r2", "n1"))
    assert mod.verdict_of(cluster_state(instances=same_node)) == "loading"  # two instances on one node: not the 2-node lane


def test_loading_then_noinstance():
    mod = load()
    assert mod.verdict_of(cluster_state(runners={"r1": {"RunnerReady": {}}, "r2": {"RunnerLoading": {"layersLoaded": 1}}})) == "loading"
    assert mod.verdict_of(cluster_state(runners={})) == "loading"
    assert mod.verdict_of({"instances": {}}) == "noinstance"


def test_notjson_for_fork_or_non_exo_body():
    mod = load()
    assert mod.verdict_of(None) == "notjson"
    assert mod.verdict_of({"error": "nope"}) == "notjson"
    assert mod.verdict_of("html") == "notjson"


def test_model_of_instance():
    mod = load()
    doc = cluster_state()
    assert mod.model_of(doc) == MODEL
    assert mod.model_of({"instances": {}}) == ""
    assert mod.model_of(None) == ""


def test_cli_reads_stdin():
    doc = json.dumps(cluster_state())
    r = subprocess.run([sys.executable, str(SCRIPT), "verdict"], input=doc, text=True, capture_output=True)
    assert r.returncode == 0 and r.stdout.strip() == "ready"
    single = json.dumps(cluster_state(instances=inst("i1", "r1", "n1")))
    r = subprocess.run([sys.executable, str(SCRIPT), "verdict"], input=single, text=True, capture_output=True)
    assert r.returncode == 0 and r.stdout.strip() == "loading"
    r = subprocess.run([sys.executable, str(SCRIPT), "verdict", "1"], input=single, text=True, capture_output=True)
    assert r.returncode == 0 and r.stdout.strip() == "ready"
    r = subprocess.run([sys.executable, str(SCRIPT), "model"], input=doc, text=True, capture_output=True)
    assert r.returncode == 0 and r.stdout.strip() == MODEL
    r = subprocess.run([sys.executable, str(SCRIPT), "verdict"], input="not json", text=True, capture_output=True)
    assert r.returncode == 0 and r.stdout.strip() == "notjson"
