"""The guard on each Studio that ends a DeepSeek window by itself (roles/studio_llm/files/studio-llm-window-guard.py)."""

import http.server
import importlib.util
import json
import pathlib
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import pytest

GUARD = pathlib.Path(__file__).resolve().parents[3] / "roles/studio_llm/files/studio-llm-window-guard.py"
spec = importlib.util.spec_from_file_location("window_guard", GUARD)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

DEEPSEEK, QWEN = "org/deepseek", "org/qwen"
NOW = 1_800_000_000.0
FINE = {"rig": False, "exo": True, "deepseek": "ready", "usage": (0.0, 5.0)}


def window(**changes):
    return {"id": "w1", "phase": "open", "until": NOW + 3600, "idle_min": 30, **changes}


def instance(model, runners):
    return {
        "MlxJacclInstance": {
            "shardAssignments": {"modelId": model, "nodeToRunner": dict(runners), "runnerToShard": {r: {} for r in dict(runners).values()}}
        }
    }


def state(*instances, status="RunnerReady", seen_s_ago=1.0):
    at = datetime.fromtimestamp(NOW - seen_s_ago, timezone.utc).isoformat().replace("+00:00", "Z")
    runners = {r for i in instances for r in i["MlxJacclInstance"]["shardAssignments"]["nodeToRunner"].values()}
    return {
        "instances": {f"i{n}": i for n, i in enumerate(instances)},
        "runners": {r: {status: {}} for r in runners},
        "lastSeen": {"n1": at, "n2": at},
    }


BOTH = [("n1", "r1"), ("n2", "r2")]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("window=w1\nphase=open\nuntil=17\nidle_min=30\n", {"id": "w1", "phase": "open", "until": 17, "idle_min": 30}),
        ("window=w1\nphase=open\nuntil=soon\n", {"id": "w1", "phase": "open", "until": 0, "idle_min": 0}),
        ("", None),
        ("Studio is being repaired, ask Adam\n", None),
    ],
    ids=["a window", "one without a readable end is over", "an empty hold is somebody's own", "so is one with a note"],
)
def test_what_a_hold_file_says(tmp_path, text, expected):
    (tmp_path / "hold").write_text(text)
    assert guard.read_window(tmp_path / "hold") == expected
    assert guard.read_window(tmp_path / "missing") is None


@pytest.mark.parametrize(
    ("cluster", "expected"),
    [
        (state(instance(DEEPSEEK, BOTH)), "ready"),
        (state(instance(DEEPSEEK, BOTH), status="RunnerRunning"), "ready"),
        (state(instance(DEEPSEEK, BOTH), status="RunnerLoading"), "loading"),
        (state(instance(DEEPSEEK, BOTH), status="RunnerFailed"), "loading"),
        (state(instance(QWEN, [("n1", "r1")]), instance(QWEN, [("n2", "r2")])), "gone"),
        (state(), "gone"),
        (state(instance(DEEPSEEK, BOTH), seen_s_ago=31), "gone"),
    ],
    ids=["ready", "at work", "loading", "a runner died: exo starts it again", "Qwen4 is", "nothing is", "a Studio went silent"],
)
def test_whether_deepseek_is_there(cluster, expected):
    assert guard.presence(cluster, DEEPSEEK, NOW) == expected


def test_a_window_in_use_goes_on():
    assert guard.decide(window(), FINE, {}, NOW)[0] is None


@pytest.mark.parametrize("phase", ["opening", "open"])
def test_a_game_ends_it_at_once(phase):
    over, _ = guard.decide(window(phase=phase), {**FINE, "rig": True}, {}, NOW)
    assert over == "a game has this Studio"


@pytest.mark.parametrize(("phase", "why"), [("open", "its time is up"), ("opening", "it never finished opening")])
def test_it_ends_when_its_time_is_up(phase, why):
    assert guard.decide(window(phase=phase, until=NOW), FINE, {}, NOW)[0] == why


def test_while_it_opens_deepseek_may_be_missing():
    memory = {}
    for second in range(0, 1000, 10):
        over, memory = guard.decide(window(phase="opening"), {**FINE, "deepseek": "gone", "usage": (0.0, 0.0)}, memory, NOW + second)
        assert over is None
    # and the time without a request counts from when it is open
    over, memory = guard.decide(window(until=NOW + 9999), FINE, memory, NOW + 1000 + 29 * 60)
    assert over is None


@pytest.mark.parametrize(
    ("seen", "after", "why"),
    [
        ({"deepseek": "gone"}, 10, "DeepSeek isn't loaded any more"),
        ({"deepseek": None, "exo": False}, 10, "exo isn't running on this Studio"),
        ({"deepseek": None}, 180, "the cluster's API hasn't answered for 3 minutes"),
        ({"deepseek": "loading"}, 600, "DeepSeek hasn't been ready for 10 minutes"),
    ],
)
def test_it_ends_when_deepseek_is_gone_for_long_enough(seen, after, why):
    memory = {}
    for second in range(0, after, 10):
        over, memory = guard.decide(window(), {**FINE, **seen}, memory, NOW + second)
        assert over is None, second
    assert guard.decide(window(), {**FINE, **seen}, memory, NOW + after)[0] == why
    # Back in between, the clock starts again
    _, memory = guard.decide(window(), FINE, memory, NOW + after)
    assert guard.decide(window(), {**FINE, **seen}, memory, NOW + after + 5)[0] is None


def test_it_ends_after_idle_min_without_a_request():
    over, memory = guard.decide(window(until=NOW + 99999), FINE, {}, NOW)
    assert over is None
    # One request is being answered for 50 minutes, then it is done
    _, memory = guard.decide(window(until=NOW + 99999), {**FINE, "usage": (1.0, 5.0)}, memory, NOW + 50 * 60)
    over, memory = guard.decide(window(until=NOW + 99999), {**FINE, "usage": (0.0, 6.0)}, memory, NOW + 51 * 60)
    assert over is None
    over, memory = guard.decide(window(until=NOW + 99999), {**FINE, "usage": (0.0, 6.0)}, memory, NOW + 80 * 60)
    assert over is None
    over, _ = guard.decide(window(until=NOW + 99999), {**FINE, "usage": (0.0, 6.0)}, memory, NOW + 81 * 60)
    assert over == "no request for 30 minutes"


def test_a_short_request_between_two_looks_counts():
    _, memory = guard.decide(window(until=NOW + 99999), FINE, {}, NOW)
    _, memory = guard.decide(window(until=NOW + 99999), {**FINE, "usage": (0.0, 6.0)}, memory, NOW + 29 * 60)
    assert guard.decide(window(until=NOW + 99999), {**FINE, "usage": (0.0, 6.0)}, memory, NOW + 58 * 60)[0] is None


def test_idle_min_0_and_the_studio_without_the_api_never_end_it_for_idleness():
    for changes, seen in (({"idle_min": 0}, FINE), ({}, {**FINE, "usage": None})):
        _, memory = guard.decide(window(until=NOW + 99999, **changes), seen, {}, NOW)
        assert guard.decide(window(until=NOW + 99999, **changes), seen, memory, NOW + 9 * 3600)[0] is None


def test_another_window_starts_with_nothing_remembered():
    memory = {"window": "w0", "used_at": NOW - 99999, "gone_since": NOW - 99999, "answered": 5.0}
    assert guard.decide(window(), {**FINE, "deepseek": "gone"}, memory, NOW)[0] is None


def test_usage_counts_this_models_answers_only():
    metrics = "\n".join(
        [
            "# HELP exo_requests_in_flight Requests",
            'exo_requests_in_flight{node_id="n1"} 2.0',
            f'exo_generation_requests_total{{finish_reason="stop",instance_id="i1",model_id="{DEEPSEEK}"}} 3.0',
            f'exo_generation_requests_total{{finish_reason="length",instance_id="i1",model_id="{DEEPSEEK}"}} 1.0',
            f'exo_generation_requests_total{{finish_reason="stop",instance_id="i2",model_id="{QWEN}"}} 1.2e+03',
        ]
    )
    assert guard.usage(metrics, DEEPSEEK) == (2.0, 4.0)
    assert guard.usage("", DEEPSEEK) == (0.0, 0.0)


@pytest.fixture
def studio(tmp_path):
    """A state directory, an exo process (by its command line) and an API that says what `answers` holds"""
    answers = {"/state": "{}", "/metrics": ""}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = answers[self.path].encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    exo = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "-m", "exo", "--api-port", str(server.server_port)])

    def run(*more):
        command = [sys.executable, str(GUARD), "--model", DEEPSEEK, "--api", f"http://127.0.0.1:{server.server_port}", "--port", str(server.server_port)]
        command += ["--state-dir", str(tmp_path), "--log", str(tmp_path / "log"), "--go-home", f"touch {tmp_path}/went-home", "--every", "0.2", *more]
        subprocess.run(command, check=True, timeout=30)
        return (tmp_path / "went-home").exists()

    yield tmp_path, answers, run
    exo.kill()
    exo.wait()
    server.shutdown()
    server.server_close()


def test_a_run_ends_a_window_whose_deepseek_is_gone(studio, monkeypatch):
    directory, answers, run = studio
    now = time.time()
    (directory / "hold-local-llm").write_text(f"window=w1\nphase=open\nuntil={now + 3600:.0f}\nidle_min=30\n")
    answers["/state"] = json.dumps(state(instance(DEEPSEEK, BOTH)) | {"lastSeen": {}})
    assert run("--master") is False
    answers["/state"] = json.dumps(state() | {"lastSeen": {}})
    assert run("--master", "--looks", "1") is False
    remembered = json.loads((directory / "window-guard.json").read_text())
    (directory / "window-guard.json").write_text(json.dumps({**remembered, "gone_since": now - 10}))
    assert run("--master") is True
    assert "window w1 is over: DeepSeek isn't loaded any more" in (directory / "log").read_text()


def test_a_run_leaves_somebodys_own_hold_alone(studio):
    directory, _, run = studio
    (directory / "hold-local-llm").write_text("")
    (directory / "rig-hold").touch()
    assert run() is False
    assert not (directory / "window-guard.json").exists()
