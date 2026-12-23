"""The exo launcher's and canary's own embedded Python (roles/studio_llm/templates), run against a small stand-in for exo's API."""

import http.server
import json
import pathlib
import re
import subprocess
import sys
import threading

TEMPLATES = pathlib.Path(__file__).resolve().parents[3] / "roles/studio_llm/templates"
MODEL = "mlx-community/some-model"
NODES = ("node-1", "node-2")


def embedded_python(template, marker):
    """The one Python block of a template that contains the marker."""
    text = (TEMPLATES / template).read_text(encoding="utf-8")
    (block,) = [b for b in re.findall(r"<<'PY'[^\n]*\n(.*?)\nPY\n", text, re.S) if marker in b]
    return block


def placement(number, max_prefix_sessions=None):
    """What GET /instance/placement answers for a free node: the settings are there, and null."""
    node = NODES[number]
    return {
        "MlxRingInstance": {
            "instanceId": f"instance-{number}",
            "shardAssignments": {
                "modelId": MODEL,
                "runnerToShard": {f"runner-{number}": {"PipelineShardMetadata": {}}},
                "nodeToRunner": {node: f"runner-{number}"},
            },
            "jit": False,
            "maxKvTokens": None,
            "maxPrefixSessions": max_prefix_sessions,
            "maxPrefixBytes": None,
            "hostsByNode": {node: []},
            "ephemeralPort": 50000 + number,
        }
    }


class Exo:
    """Two nodes. An instance that is posted is ready at once."""

    def __init__(self, instances=()):
        self.instances = {body["MlxRingInstance"]["instanceId"]: body for body in instances}
        self.posted = []
        self.chats = []
        exo = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, body):
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                self.answer(exo.get(self.path.split("?")[0]))

            def do_POST(self):  # noqa: N802
                self.answer(exo.post(self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port

    def get(self, path):
        if path == "/v1/models":
            return {"data": [{"id": MODEL}]}
        if path == "/instance/placement":
            taken = {
                n for i in self.instances.values() for n in i["MlxRingInstance"]["shardAssignments"]["nodeToRunner"]
            }
            return placement(next(i for i, node in enumerate(NODES) if node not in taken))
        assert path == "/state"
        runners = [
            r for i in self.instances.values() for r in i["MlxRingInstance"]["shardAssignments"]["runnerToShard"]
        ]
        return {
            "nodeIdentities": {node: {} for node in NODES},
            "instances": self.instances,
            "runners": {runner: {"RunnerReady": {}} for runner in runners},
        }

    def post(self, path, body):
        if path == "/v1/chat/completions":
            self.chats.append(body)
            return {"choices": [{"message": {"content": "OK"}}]}
        assert path == "/instance"
        self.posted.append(body)
        self.instances[body["instance"]["MlxRingInstance"]["instanceId"]] = body["instance"]
        return {"message": "Command received."}

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()


def launch(exo, max_prefix_sessions):
    """The master's part of the launcher: place what is missing, and wait until it is ready."""
    args = [str(exo.port), MODEL, "30", "0", "2", "2", "peer:52613", str(max_prefix_sessions)]
    block = embedded_python("studio-exo-llm.sh.j2", "placing instances")
    return subprocess.run([sys.executable, "-", *args], input=block, capture_output=True, text=True, timeout=60)


def test_every_instance_the_master_places_carries_the_limit():
    with Exo() as exo:
        run = launch(exo, 8)
    assert run.returncode == 0, run.stdout + run.stderr
    # A JSON number (exo's types are strict), and nothing else touched
    assert exo.posted == [{"instance": placement(number, 8)} for number in (0, 1)]
    assert "max_prefix_sessions=8,8" in run.stdout


def test_zero_means_no_limit():
    with Exo() as exo:
        run = launch(exo, 0)
    assert run.returncode == 0, run.stdout + run.stderr
    assert exo.posted == [{"instance": placement(number)} for number in (0, 1)]


def test_a_healthy_instance_without_the_limit_is_left_alone_and_shown():
    """One Studio at a time: the other one's instance, placed before the limit, must go on serving."""
    with Exo([placement(0)]) as exo:
        run = launch(exo, 8)
    assert run.returncode == 0, run.stdout + run.stderr
    assert exo.posted == [{"instance": placement(1, 8)}]
    assert "deleting instance" not in run.stdout
    assert "max_prefix_sessions=None,8" in run.stdout


def test_the_launcher_hands_the_role_variable_to_the_master():
    text = (TEMPLATES / "studio-exo-llm.sh.j2").read_text(encoding="utf-8")
    assert 'MAX_PREFIX_SESSIONS="${EXO_MAX_PREFIX_SESSIONS:-{{ studio_llm_exo_max_prefix_sessions | int }}}"' in text
    (call,) = re.findall(r"^.*\"\$PEERS\".*<<'PY'.*$", text, re.M)
    assert '"$PEERS" "$MAX_PREFIX_SESSIONS" <<' in call


def test_the_health_check_request_is_marked_flex():
    """exo evicts a flex request's prompt from the prefix cache before anybody's conversation."""
    block = embedded_python("studio-exo-llm-canary.sh.j2", "Say OK")
    with Exo() as exo:
        url, model = re.findall(r"\{\{.*?\}\}", block)
        block = block.replace(url, f"http://127.0.0.1:{exo.port}").replace(model, MODEL)
        run = subprocess.run([sys.executable, "-"], input=block, capture_output=True, text=True, timeout=60)
    assert (run.returncode, run.stdout.strip()) == (0, "OK"), run.stderr
    (chat,) = exo.chats
    assert chat["service_tier"] == "flex"
    assert (chat["model"], chat["max_tokens"]) == (MODEL, 2)
