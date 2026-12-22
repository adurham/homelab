"""Tests for the broker's Qwen4 home-lane health probe (accepts both fork and exo backends)."""
import importlib.util
import pathlib

BASE = pathlib.Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location("dsv_broker", BASE / "broker" / "dsv_broker.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def exo_state(runner_status="RunnerReady", instances=True, model_id="mlx-community/Qwen4-35B-A3B-oQ8e-mtp.REAL"):
    insts = {}
    if instances:
        insts["i1"] = {
            "MlxRingInstance": {
                "shardAssignments": {
                    "modelId": model_id,
                    "runnerToShard": {"r1": {}},
                    "nodeToRunner": {"n1": "r1"},
                }
            }
        }
    return {"instances": insts, "runners": {"r1": {runner_status: {}}}}


def test_exo_home_ready():
    mod = load()
    assert mod.exo_home_ready(exo_state("RunnerReady")) is True
    assert mod.exo_home_ready(exo_state("RunnerRunning")) is True
    assert mod.exo_home_ready(exo_state("RunnerLoading")) is False
    assert mod.exo_home_ready(exo_state("RunnerFailed")) is False
    assert mod.exo_home_ready(exo_state(instances=False)) is False
    assert mod.exo_home_ready(None) is False
    assert mod.exo_home_ready({"instances": {}, "runners": {}}) is False


def test_qwen_lane_up_fork_falls_back_to_models(monkeypatch):
    mod = load()
    monkeypatch.setattr(mod, "probe", lambda url, timeout=4.0: True)

    def no_state(*a, **k):
        raise RuntimeError("404 /state on the fork")

    monkeypatch.setattr(mod.urllib.request, "urlopen", no_state)
    assert mod.qwen_lane_up("http://127.0.0.1:52600") is True


def test_qwen_lane_up_exo_requires_ready_instance(monkeypatch):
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
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: Resp(b"not-json"))
    assert mod.qwen_lane_up("http://127.0.0.1:52600") is True


def test_qwen_lane_up_down_when_models_fails(monkeypatch):
    mod = load()
    monkeypatch.setattr(mod, "probe", lambda url, timeout=4.0: False)
    assert mod.qwen_lane_up("http://127.0.0.1:52600") is False
