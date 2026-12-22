"""Tests for the broker's Qwen4 home-cluster health probe (fork + exo cluster semantics)."""
import importlib.util
import pathlib

BASE = pathlib.Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location("dsv_broker", BASE / "broker" / "dsv_broker.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def exo_state(runner_status="RunnerReady", instances=2, model_id="mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL",
              nodes=("n1", "n2")):
    insts = {}
    runners = {}
    for i in range(instances):
        iid = "i%d" % (i + 1)
        rid = "r%d" % (i + 1)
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
        runners[rid] = {runner_status: {}} if runner_status != "MIXED" else ({"RunnerReady": {}} if i == 0 else {"RunnerLoading": {}})
    return {"instances": insts, "runners": runners}


def test_exo_home_ready_cluster_requires_two_ready_instances_on_distinct_nodes():
    mod = load()
    assert mod.exo_home_ready(exo_state("RunnerReady")) is True
    assert mod.exo_home_ready(exo_state("RunnerRunning")) is True
    assert mod.exo_home_ready(exo_state("RunnerLoading")) is False
    assert mod.exo_home_ready(exo_state("RunnerFailed")) is False
    assert mod.exo_home_ready(exo_state("MIXED")) is False
    assert mod.exo_home_ready(exo_state("RunnerReady", instances=1)) is False
    assert mod.exo_home_ready(exo_state("RunnerReady", instances=2, nodes=("n1", "n1"))) is False
    assert mod.exo_home_ready(exo_state("RunnerReady", instances=0)) is False
    assert mod.exo_home_ready(None) is False
    assert mod.exo_home_ready({"instances": {}, "runners": {}}) is False


def test_qwen_lane_up_fork_falls_back_to_models(monkeypatch):
    mod = load()
    monkeypatch.setattr(mod, "probe", lambda url, timeout=4.0: True)

    def no_state(*a, **k):
        raise RuntimeError("404 /state on the fork")

    monkeypatch.setattr(mod.urllib.request, "urlopen", no_state)
    assert mod.qwen_lane_up("http://127.0.0.1:52600") is True


def test_qwen_lane_up_exo_requires_cluster_ready(monkeypatch):
    mod = load()
    monkeypatch.setattr(mod, "probe", lambda url, timeout=4.0: True)

    class Resp:
        status = 200

        def __init__(self, payload):
            self.payload = payload

        def read(self):
            return self.payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    import json

    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: Resp(json.dumps(exo_state("RunnerReady")).encode()))
    assert mod.qwen_lane_up("http://127.0.0.1:52600") is True
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: Resp(json.dumps(exo_state("RunnerLoading")).encode()))
    assert mod.qwen_lane_up("http://127.0.0.1:52600") is False
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: Resp(json.dumps(exo_state("RunnerReady", instances=1)).encode()))
    assert mod.qwen_lane_up("http://127.0.0.1:52600") is False
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: Resp(b"not-json"))
    assert mod.qwen_lane_up("http://127.0.0.1:52600") is True


def test_qwen_lane_up_down_when_models_fails(monkeypatch):
    mod = load()
    monkeypatch.setattr(mod, "probe", lambda url, timeout=4.0: False)
    assert mod.qwen_lane_up("http://127.0.0.1:52600") is False
