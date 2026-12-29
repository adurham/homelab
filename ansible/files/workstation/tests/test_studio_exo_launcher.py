"""The exo lane's scripts (roles/studio_llm/templates), rendered by Ansible as for the Studios and really run, on this machine: with a stand-in for exo that is
real processes with exo's command lines, a small API, and a runner that takes a moment to go, and with fakes in front of what only a Mac has (sysctl, lsof) and
of sudo. Everything they write is below a temporary directory. Needs ansible-playbook, pgrep and bash.
"""

import hashlib
import http.server
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import textwrap
import threading
import time

import jinja2
import pytest
import yaml

ANSIBLE = pathlib.Path(__file__).resolve().parents[3]
TEMPLATES = ANSIBLE / "roles/studio_llm/templates"
QWEN4 = "mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL"
DEEPSEEK = "LibertAIDAI/DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw"

# exo as the scripts see it: `python -m exo ... --api-port N`, its API, and one runner process while a model is loaded
FAKE_EXO = """
import http.server, json, os, pathlib, signal, subprocess, sys, threading, time
here = pathlib.Path(os.environ["FAKE_DIR"])
python = sys.argv[1]
args = sys.argv[2:]
port = int(args[args.index("--api-port") + 1])
(here / "env.json").write_text(json.dumps(dict(os.environ)))
(here / "args.json").write_text(json.dumps(args))
(here / "sysctl_at_start").write_text((here / "sysctl.state").read_text())
if (here / "exo_dies").exists():
    sys.exit(3)
trap = "trap '' TERM; " if (here / "runner_ignores_term").exists() else ""
# Its command line, as pgrep -f sees it, has the python's path and multiprocessing.spawn in it
runner = subprocess.Popen(["bash", "-c", trap + "while :; do sleep 0.1; done", python + " -c from multiprocessing.spawn import spawn_main"])
threading.Thread(target=runner.wait, daemon=True).start()
gone = False
def note(line):
    with (here / "calls").open("a") as f: f.write(line + "\\n")
class Handler(http.server.BaseHTTPRequestHandler):
    def answer(self, body, code=200):
        raw = json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def do_GET(self):
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if self.path == "/residency": return self.answer(json.loads((here / "residency.json").read_text()))
        if self.path == "/state": return self.answer({"instances": {} if gone else {"i1": {}}, "lastSeen": {n: now for n in json.loads((here / "nodes").read_text())}})
        self.answer({}, 404)
    def do_POST(self):
        note("POST " + self.path); self.answer({}, 404 if (here / "no_residency").exists() else 200)
    def do_DELETE(self):
        global gone
        note("DELETE " + self.path); gone = True
        threading.Timer(1.5, runner.kill).start()   # it writes its conversations to the SSD first
        self.answer({})
    def log_message(self, *a): pass
def leave(*_):
    note("TERM")
    if (here / "exo_ignores_term").exists(): return
    if runner.poll() is None and not (here / "runner_outlives_exo").exists(): runner.kill()
    os._exit(0)
signal.signal(signal.SIGTERM, leave)
time.sleep(0.3)
if "--no-api" in args:
    while True: time.sleep(1)
http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""


def said(resident="home", state="steady", beat=0.5, **models):
    """GET /residency, as far as the scripts read it"""

    def model(role, model_id):
        ready = [{"instanceId": role, "ready": True, "maxPrefixSessions": 8}] if resident == role else []
        idle = {"inFlight": 0, "waiting": 0, "lastFailure": None}
        return {"modelId": model_id, "instances": ready, **idle, **models.get(role, {})}

    return {
        "state": state,
        "resident": resident,
        "beatSecondsAgo": beat,
        "models": {"home": model("home", QWEN4), "guest": model("guest", DEEPSEEK)},
    }


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    """The scripts for both Studios, with @HOME@ in place of the Mac's home directory"""
    return render(tmp_path_factory.mktemp("rendered"))


@pytest.fixture(scope="module")
def rendered_whole(tmp_path_factory):
    """... with the switch for a split Qwen4 off"""
    return render(tmp_path_factory.mktemp("whole"), "-e", "studio_llm_exo_home_split=false")


def render(out, *more):
    (out / "inventory").mkdir()
    shutil.copy(ANSIBLE / "inventory/mac_studios.yml", out / "inventory")
    names = ["studio-exo-llm.sh", "studio-exo-llm-canary.sh", "studio-exo-llm-stop-now.sh", "residency.json"]
    (out / "render.yml").write_text(
        textwrap.dedent(
            """
            - hosts: mac_studios
              connection: local
              gather_facts: false
              roles: [studio_llm]
              tasks:
                - ansible.builtin.template: {src: "%s/{{ item }}.j2", dest: "%s/{{ inventory_hostname }}-{{ item }}", mode: "0755"}
                  tags: render
                  loop: %s
            """
            % (TEMPLATES, out, json.dumps(names))
        )
    )
    (out / "ansible.cfg").write_text("[defaults]\n")  # not the repository's, which wants its vault
    command = [
        "ansible-playbook",
        "-i",
        str(out / "inventory/mac_studios.yml"),
        str(out / "render.yml"),
        "--tags",
        "render",
    ]
    command += ["-e", "studio_llm_user_home=@HOME@", "-e", "studio_llm_exo_env_sha=0123456789ab", *more]
    environment = {
        **os.environ,
        "ANSIBLE_ROLES_PATH": str(ANSIBLE / "roles"),
        "ANSIBLE_CONFIG": str(out / "ansible.cfg"),
    }
    run = subprocess.run(command, capture_output=True, text=True, env=environment, timeout=180, check=False)
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-2000:]
    return out


def executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class Studio:
    def __init__(self, tmp_path, rendered, name="studio-1"):
        self.home = tmp_path / "home"
        self.fake = tmp_path / "fake"
        self.python = self.home / "repos/exo-next/.venv/bin/python"
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        tools = self.fake / "bin"
        executable(
            tools / "sysctl",
            f"""\
            #!/bin/bash
            S={self.fake}/sysctl.state
            if [ "$1" = -n ]; then sed -n "s/^$2=//p" $S; exit 0; fi
            [ "$AS_ROOT" = 1 ] && [ ! -f {self.fake}/sudo_refuses ] || exit 1
            sed -i "s/^${{1%%=*}}=.*/$1/" $S
            """,
        )
        # Never the real one: it runs what it is given, which is one of these fakes
        executable(tools / "sudo", '#!/bin/bash\n[ "$1" = -n ] && shift\nAS_ROOT=1 exec "$@"\n')
        executable(tools / "lsof", "#!/bin/bash\nexit 1\n")
        executable(tools / "shasum", '#!/bin/bash\nshift 2\nexec sha256sum "$@"\n')
        (self.fake / "sysctl.state").write_text("iogpu.wired_limit_mb=0\niogpu.disable_wired_collector=0\n")
        (self.fake / "exo.py").write_text(FAKE_EXO)
        executable(
            self.python,
            f"""\
            #!/bin/bash
            if [ "$1" = -m ] && [ "$2" = exo ]; then exec -a "$0 $*" {sys.executable} {self.fake}/exo.py "$0" "$@"; fi
            exec {sys.executable} "$@"
            """,
        )
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("EXO", "PYTHON"))},
            "HOME": str(self.home),
            "FAKE_DIR": str(self.fake),
            "API_PORT": str(self.port),
            "EXO_MASTER_API": f"http://127.0.0.1:{self.port}",
            "READY_TIMEOUT": "20",
        }
        self.launcher = self._script(rendered, f"{name}-studio-exo-llm.sh")
        self.canary = self._script(rendered, f"{name}-studio-exo-llm-canary.sh")
        self.stop_now = self._script(rendered, f"{name}-studio-exo-llm-stop-now.sh")
        (self.home / "bin").mkdir(exist_ok=True)
        shutil.copy(self.launcher, self.home / "bin/studio-exo-llm.sh")
        self._checkout(rendered / f"{name}-residency.json")
        self.says(said())
        self.nodes("n1", "n2")

    def _script(self, rendered, name):
        text = (rendered / name).read_text().replace("@HOME@", str(self.home))
        text = text.replace("/usr/sbin/sysctl", f"{self.fake}/bin/sysctl").replace(
            "/usr/sbin/lsof", f"{self.fake}/bin/lsof"
        )
        text = re.sub(r"^export PATH=", f"export PATH={self.fake}/bin:", text, flags=re.M)
        text = text.replace("--api-port 52600", f"--api-port {self.port}").replace(
            "127.0.0.1:52600", f"127.0.0.1:{self.port}"
        )
        assert "bin/sudo" not in text
        path = self.fake / name
        executable(path, text)
        return path

    def _checkout(self, residency):
        exo = self.home / "repos/exo-qwen4-long"
        for file, text in {
            exo / "src/exo/__init__.py": "",
            exo / "src/exo/shared/__init__.py": "",
            # exo's own check, in short: a file it can't read is an error
            exo
            / "src/exo/shared/residency_config.py": "import json, os\ndef residency_config(): return json.load(open(os.environ['EXO_RESIDENCY_CONFIG']))['home']\n",
            # As in a checkout that was never built: what it imports isn't there
            exo / "mlx-lm/mlx_lm/__init__.py": "from ._version import __version__\n",
            exo / f"resources/inference_model_cards/{QWEN4.replace('/', '--')}.toml": "",
            self.home / f".exo/models/{QWEN4.replace('/', '--')}/model.safetensors.index.json": "{}",
            self.home / "repos/exo-next/dashboard/build/index.html": "",
            self.home / "llm/residency.json": residency.read_text(),
            self.home / "Library/Logs/studio-llm.log": "",
        }.items():
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)

    def says(self, body):
        (self.fake / "residency.json").write_text(json.dumps(body))

    def nodes(self, *names):
        (self.fake / "nodes").write_text(json.dumps(names))

    def run(self, *args, script=None, **env):
        command = ["bash", str(script or self.launcher), *args]
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            env={**self.env, **env},
            timeout=120,
            check=False,
            stdin=subprocess.DEVNULL,
        )

    def pids(self, pattern):
        found = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, check=False).stdout.split()
        return [int(pid) for pid in found]

    def exo(self):
        return self.pids(f"[-]m exo .*--api-port {self.port}")

    def runners(self):
        return self.pids(f"{self.python}.*multiprocessing[.]spawn")

    def sysctl(self, key):
        return dict(line.split("=") for line in (self.fake / "sysctl.state").read_text().split())[key]

    def calls(self):
        path = self.fake / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def log(self):
        return (self.home / "Library/Logs/studio-llm.log").read_text()

    def wait_for(self, check, seconds=15):
        end = time.time() + seconds
        while not check():
            assert time.time() < end, self.log()
            time.sleep(0.05)

    def end(self):
        for pid in self.exo() + self.runners():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


COLLECTOR = "iogpu.disable_wired_collector"


@pytest.fixture
def studio(tmp_path, rendered):
    it = Studio(tmp_path, rendered)
    yield it
    it.end()


@pytest.fixture
def worker(tmp_path, rendered):
    """Studio 2: exo without an API there, and the game guard's files"""
    it = Studio(tmp_path, rendered, "studio-2")
    executable(it.home / "bin/studio-llm-rig-check.sh", "#!/bin/bash\nexit 0\n")
    # `stat -f %m` is the Mac's way to ask for a file's time
    executable(
        it.fake / "bin/stat", '#!/bin/bash\n[ "$1" = -f ] && exec /usr/bin/stat -c %Y "$3"\nexec /usr/bin/stat "$@"\n'
    )
    (it.home / ".exo/rig-guard-tick").write_text("")
    yield it
    it.end()


# --- the residency file --------------------------------------------------------------------------------------------------------------------------------------


def required_environments(rendered, name):
    """The models that don't start without an environment file of their own"""
    text = (rendered / f"{name}-studio-exo-llm.sh").read_text(encoding="utf-8")
    (line,) = [it for it in text.splitlines() if it.startswith("export EXO_RUNNER_ENV_REQUIRED=")]
    return line.split("=", 1)[1].strip("'\"").split(",")


def test_without_the_switch_qwen4_is_whole_and_a_second_request_brings_the_second_one(rendered_whole):
    """One Qwen4 on Studio 1, and another on Studio 2 once two requests overlap"""
    files = [json.loads((rendered_whole / f"{name}-residency.json").read_text()) for name in ("studio-1", "studio-2")]
    assert files[0] == files[1]
    assert set(files[0]) == {"home", "guest", "home_full_at"}
    assert files[0]["home_full_at"] == 2
    home, guest = files[0]["home"], files[0]["guest"]
    assert (home["nodes"], home["max_replicas"], home["settings"]) == (
        1,
        2,
        {"maxPrefixSessions": 64, "maxPrefixBytes": 81604378624},
    )
    assert (guest["model_id"], guest["nodes"], guest["settings"]["maxPrefixSessions"]) == (DEEPSEEK, 2, 4)
    for name in ("studio-1", "studio-2"):
        # Nor does exo ask for the environment of a split one's runners, which isn't installed then
        assert required_environments(rendered_whole, name) == [DEEPSEEK]


def test_both_studios_get_the_same_file_with_every_setting_said(rendered):
    files = [json.loads((rendered / f"{name}-residency.json").read_text()) for name in ("studio-1", "studio-2")]
    assert files[0] == files[1]
    assert required_environments(rendered, "studio-1") == [DEEPSEEK, f"{QWEN4}@2"]
    home, split, guest = files[0]["home"], files[0]["home_split"], files[0]["guest"]
    assert (home["model_id"], home["nodes"], home["sharding"], home["instance_meta"]) == (
        QWEN4,
        1,
        "Pipeline",
        "MlxRing",
    )
    # By layers, over RDMA, which is what the settings in its environment file are for
    assert (split["model_id"], split["nodes"], split["sharding"], split["instance_meta"]) == (
        QWEN4,
        2,
        "Pipeline",
        "MlxJaccl",
    )
    assert (guest["model_id"], guest["nodes"], guest["sharding"], guest["instance_meta"]) == (
        DEEPSEEK,
        2,
        "Tensor",
        "MlxJaccl",
    )
    # Without it a runner grew to 129.5 of 128 GB on 2026-12-22. A JSON number: exo's types are strict
    assert home["settings"] == {"maxPrefixSessions": 64, "maxPrefixBytes": 81604378624}
    assert split["settings"] == {"maxPrefixSessions": 4}
    # Over the Thunderbolt cable, both of them
    assert split["coordinator_prefix"] == guest["coordinator_prefix"] == "192.168.201."
    assert guest["settings"]["maxPrefixSessions"] == 4
    assert home["if_loaded_aliases"] == ["qwen4-if-loaded"]


def test_the_limit_on_cached_prompts_is_the_role_variable():
    text = (TEMPLATES / "residency.json.j2").read_text(encoding="utf-8")
    assert '"maxPrefixSessions": {{ studio_llm_exo_max_prefix_sessions | int }}' in text
    assert '"maxPrefixBytes": {{ studio_llm_exo_max_prefix_bytes | int }}' in text
    assert '"maxPrefixSessions": {{ studio_llm_exo_max_prefix_sessions_split | int }}' in text
    assert '"sharding": {{ studio_llm_exo_home_split_sharding | to_json }}' in text


@pytest.mark.parametrize(
    ("switch", "form", "instances", "right"),
    [
        (True, {}, [(2, 4)], True),
        (True, {}, [(1, 64)], True),
        (True, {}, [], True),
        (True, {}, [(2, 64)], False),
        (True, {}, [(1, 4)], False),
        (True, None, [(1, 64)], False),  # exo runs with a file that has no split form
        (False, None, [(1, 64)], True),
        (False, None, [(1, 64), (1, 64)], True),
        (False, None, [], True),  # DeepSeek is loaded, or something is on its way
        (False, None, [(1, 4)], False),
        (False, None, [(1, None)], False),
        (False, None, [(2, 4)], False),
        (False, {}, [(1, 64)], False),  # exo wasn't started again since the switch was on
    ],
)
def test_the_roles_check_knows_which_forms_of_qwen4_there_may_be(tmp_path, switch, form, instances, right):
    """The role's own task: split over two nodes it has another limit on cached prompts than whole on one"""
    verify = yaml.safe_load((ANSIBLE / "roles/studio_llm/tasks/verify-exo.yml").read_text(encoding="utf-8"))
    (task,) = [it for it in verify[0]["block"] if it["name"].startswith("The two models are the wanted ones")]
    defaults = yaml.safe_load((ANSIBLE / "roles/studio_llm/defaults/main.yml").read_text(encoding="utf-8"))
    home = [
        {
            "nodes": ["a", "b"][:nodes],
            "maxPrefixSessions": limit,
            "maxPrefixBytes": defaults["studio_llm_exo_max_prefix_bytes"] if nodes == 1 else None,
        }
        for nodes, limit in instances
    ]
    said = {
        "models": {"home": {"modelId": QWEN4, "instances": home}, "guest": {"modelId": DEEPSEEK, "instances": []}},
        "homeForm": form,
        "stuckOn": [],
    }
    play = {"hosts": "all", "connection": "local", "gather_facts": False, "tasks": [task]}
    play["vars"] = {
        name: value for name, value in defaults.items() if name.startswith("studio_llm_") and "{" not in str(value)
    }
    play["vars"]["studio_llm_residency"] = {"json": said}
    play["vars"]["studio_llm_exo_home_split"] = switch
    (tmp_path / "play.yml").write_text(yaml.safe_dump([play]))
    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    environment = {**os.environ, "ANSIBLE_CONFIG": str(tmp_path / "ansible.cfg")}
    run = subprocess.run(
        ["ansible-playbook", "-i", "studio,", str(tmp_path / "play.yml")],
        capture_output=True,
        text=True,
        env=environment,
        timeout=120,
        check=False,
    )
    assert (run.returncode == 0) == right, run.stdout + run.stderr
    assert right or "Assertion failed" in run.stdout + run.stderr or "maxPrefixSessions" in run.stdout, (
        run.stdout + run.stderr
    )


# --- starting ------------------------------------------------------------------------------------------------------------------------------------------------


def test_a_start(studio):
    run = studio.run()
    assert run.returncode == 0, run.stdout + run.stderr + studio.log()
    assert f"ready: model={QWEN4} instances=1" in run.stdout
    args, env = (json.loads((studio.fake / name).read_text()) for name in ("args.json", "env.json"))
    assert "--force-master" in args and "--no-api" not in args
    assert env["EXO_RESIDENCY_CONFIG"] == f"{studio.home}/llm/residency.json"
    assert env["EXO_RUNNER_ENV_REQUIRED"] == f"{DEEPSEEK},{QWEN4}@2"
    assert (env["EXO_JIT_ENABLED"], env["EXO_STABLE_RANK_ORDER"], env["EXO_JACCL_COORD_IP_PREFIX"]) == (
        "0",
        "1",
        "192.168.201.",
    )
    # GPU memory was told to stay wired before exo was started
    assert f"{COLLECTOR}=1" in (studio.fake / "sysctl_at_start").read_text()
    stamp = json.loads((studio.home / "llm/run/stamp.json").read_text())
    assert (stamp["role"], stamp["max_prefix_sessions"]) == ("master", 64)
    assert stamp["launcher_sha"] == hashlib.sha256(studio.launcher.read_bytes()).hexdigest()[:12]
    assert re.fullmatch("[0-9a-f]{12}", stamp["residency_sha"])
    # The launcher places nothing
    assert studio.calls() == []


def test_a_fresh_checkout_gets_the_file_that_only_a_build_writes(studio):
    version = studio.home / "repos/exo-qwen4-long/mlx-lm/mlx_lm/_version.py"
    assert not version.exists()
    assert studio.run().returncode == 0
    assert re.fullmatch(r"__version__ = '0\.0\.0\+g\w+'\n", version.read_text())


def test_a_second_start_changes_nothing_but_puts_the_memory_setting_right(studio):
    assert studio.run().returncode == 0
    before = studio.exo()
    (studio.fake / "sysctl.state").write_text(f"iogpu.wired_limit_mb=122880\n{COLLECTOR}=0\n")
    assert studio.run().returncode == 0
    assert studio.exo() == before
    assert studio.sysctl(COLLECTOR) == "1"
    assert "already as it should be" in studio.log()


def test_it_waits_while_exo_loads_a_model(studio):
    studio.says(said(None, "steady"))
    threading.Timer(3, lambda: studio.says(said())).start()
    assert studio.run().returncode == 0, studio.log()
    assert "waiting: " in studio.log()


def test_exo_that_dies_at_once_is_reported(studio):
    (studio.fake / "exo_dies").write_text("")
    assert studio.run().returncode == 1
    assert "exo exited" in studio.log()


def test_a_broken_residency_file_stops_the_start_before_exo(studio):
    (studio.home / "llm/residency.json").write_text("{ not json")
    run = studio.run()
    assert run.returncode == 1
    assert "import check failed" in run.stderr
    assert not (studio.fake / "args.json").exists()


@pytest.mark.parametrize("missing", ["llm/residency.json", "repos/exo-next/dashboard/build/index.html"])
def test_a_missing_file_stops_the_start(studio, missing):
    (studio.home / missing).unlink()
    assert studio.run().returncode == 1
    assert "preflight: missing" in studio.log()


def test_a_hold_file_keeps_it_off(studio):
    (studio.home / ".exo/hold-local-llm").write_text("")
    assert studio.run().returncode == 0
    assert studio.exo() == [] and "hold file present" in studio.log()


def test_without_the_right_to_set_it_the_start_goes_on_and_says_so(studio):
    """Qwen4 doesn't need the setting; DeepSeek's loader refuses to load without it, and says why"""
    (studio.fake / "sudo_refuses").write_text("")
    assert studio.run().returncode == 0
    assert "DeepSeek won't load here" in studio.log()


def test_a_dry_run_touches_nothing(studio):
    run = studio.run(DRY_RUN="1")
    assert run.returncode == 0, run.stderr
    assert "--force-master" in run.stdout and "max_prefix_sessions=64" in run.stdout
    assert studio.exo() == [] and studio.sysctl(COLLECTOR) == "0"


@pytest.mark.parametrize("tasks", ["main.yml", "restart-exo.yml", "verify-exo.yml"])
def test_the_roles_tasks_can_be_loaded(tmp_path, tasks):
    """A restart's tasks are only loaded when there is one, so the playbook's own syntax check says nothing about them"""
    file = ANSIBLE / "roles/studio_llm/tasks" / tasks
    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    (tmp_path / "play.yml").write_text(f"- hosts: all\n  tasks:\n    - ansible.builtin.import_tasks: {file}\n")
    environment = {**os.environ, "ANSIBLE_CONFIG": str(tmp_path / "ansible.cfg")}
    command = ["ansible-playbook", "-i", "studio,", str(tmp_path / "play.yml"), "--syntax-check"]
    run = subprocess.run(command, capture_output=True, text=True, env=environment, timeout=120, check=False)
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize(
    ("tasks", "gate"),
    [("main.yml", "Every Studio of this run has passed"), ("restart-exo.yml", "Every Studio of this run has come")],
)
@pytest.mark.parametrize("failing", [True, False])
def test_what_one_studio_cannot_have_neither_gets(tmp_path, tasks, gate, failing):
    """In the rehearsal Studio 2 had failed a check, and Studio 1 went on alone with a new build"""
    play = yaml.safe_load((ANSIBLE / "roles/studio_llm/tasks" / tasks).read_text(encoding="utf-8"))
    (task,) = [it for it in play if it["name"].startswith(gate)]
    before = {
        "name": "A check",
        "ansible.builtin.fail": {"msg": "x"},
        "when": f"{failing} and inventory_hostname == 'studio-2'",
    }
    after = {
        "name": "What follows",
        "ansible.builtin.file": {"path": f"{tmp_path}/{{{{ inventory_hostname }}}}", "state": "touch"},
    }
    play = {"hosts": "all", "connection": "local", "gather_facts": False, "tasks": [before, task, after]}
    play |= {"serial": 2, "vars": {"studio_llm_backend": "exo"}}
    (tmp_path / "play.yml").write_text(yaml.safe_dump([play]))
    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    environment = {**os.environ, "ANSIBLE_CONFIG": str(tmp_path / "ansible.cfg")}
    command = ["ansible-playbook", "-i", "studio-1,studio-2", str(tmp_path / "play.yml")]
    run = subprocess.run(command, capture_output=True, text=True, env=environment, timeout=120, check=False)
    assert (run.returncode != 0) == failing, run.stdout + run.stderr
    assert sorted(it.name for it in tmp_path.glob("studio-*")) == ([] if failing else ["studio-1", "studio-2"])
    assert ("studio-2 has failed" in run.stdout + run.stderr) == failing


class Build:
    """An exo checkout with its mlx-lm, as on a Studio"""

    def __init__(self, path, of=None):
        self.path = path
        for part in (path, path / "mlx-lm"):
            if of is None:
                part.mkdir(parents=True)
                self.git(part, "init", "-q")
                self.commit(part, "first")
            else:
                shutil.copytree(of.path / part.relative_to(path) / ".git", part / ".git")
                self.git(part, "reset", "-q", "--hard")
        self.pin()

    @staticmethod
    def git(where, *command):
        command = [
            "git",
            "-C",
            str(where),
            "-c",
            "user.name=x",
            "-c",
            "user.email=x@example.org",
            "-c",
            "commit.gpgsign=false",
            *command,
        ]
        return subprocess.run(command, capture_output=True, text=True, check=True, timeout=30).stdout.strip()

    def commit(self, where, text):
        (where / "file.py").write_text(text)
        self.git(where, "add", "file.py")
        self.git(where, "commit", "-q", "-m", text)

    def pin(self):
        """exo names the mlx-lm that is there"""
        head = self.git(self.path / "mlx-lm", "rev-parse", "HEAD")
        self.git(self.path, "update-index", "--add", "--cacheinfo", f"160000,{head},mlx-lm")
        self.git(self.path, "commit", "-q", "--allow-empty", "-m", "pin")


@pytest.mark.parametrize(
    "case", ["ahead", "same", "exo behind", "mlx-lm behind", "not what it names", "edited in place"]
)
def test_a_build_that_would_take_a_change_back_is_refused(tmp_path, case):
    """The role's own shell. What runs may have a newer mlx-lm than its exo names, as since 2026-12-23"""
    tasks = yaml.safe_load((ANSIBLE / "roles/studio_llm/tasks/main.yml").read_text(encoding="utf-8"))
    (shell,) = [it["ansible.builtin.shell"] for it in tasks if it["name"].startswith("The sources have everything")]
    before = Build(tmp_path / "exo-next")
    if case in ("exo behind", "mlx-lm behind"):
        new = Build(tmp_path / "exo-new", of=before)
        before.commit(before.path / ("mlx-lm" if case == "mlx-lm behind" else ""), "a fix that went live")
    else:
        # The hot fix: mlx-lm moved on, exo didn't
        before.commit(before.path / "mlx-lm", "a fix that went live")
        new = Build(tmp_path / "exo-new", of=before)
    if case != "same":
        new.commit(new.path, "the new build")
    if case == "not what it names":
        new.commit(new.path / "mlx-lm", "one more")
    if case == "edited in place":
        (new.path / "mlx-lm/file.py").write_text("by hand")
    for name, value in (("studio_llm_exo_checkout", new.path), ("studio_llm_exo_live_checkout", before.path)):
        shell = shell.replace("{{ %s }}" % name, str(value))
    assert "{{" not in shell
    run = subprocess.run(["bash", "-c", shell], capture_output=True, text=True, timeout=60, check=False)
    assert run.returncode == (0 if case in ("ahead", "same") else 1), run.stdout + run.stderr
    said = {
        "exo behind": "exo-new lacks",
        "mlx-lm behind": "mlx-lm lacks",
        "not what it names": "not at the commit exo names",
        "edited in place": "in no commit",
    }
    assert said.get(case, "exo ") in run.stdout


def test_the_role_goes_back_to_the_launcher_that_runs(tmp_path):
    """The role's own shell. It puts a new launcher in place in one run and restarts in a later one: that one must not take the new one for the old"""
    tasks = (ANSIBLE / "roles/studio_llm/tasks/main.yml").read_text(encoding="utf-8")
    shell = (
        tasks.split("- name: Keep the launcher, the canary and the residency file of the exo that runs NOW", 1)[1]
        .split("shell: |\n", 1)[1]
        .split("  args:\n", 1)[0]
    )
    shell = (
        textwrap.dedent(shell)
        .replace("{{ studio_llm_bin_dir }}", f"{tmp_path}/bin")
        .replace("{{ studio_llm_dir }}", f"{tmp_path}/llm")
        .replace("{{ studio_llm_exo_residency_file }}", f"{tmp_path}/llm/residency.json")
    )
    assert "{{" not in shell
    executable(tmp_path / "tools/shasum", '#!/bin/bash\nshift 2\nexec sha256sum "$@"\n')
    launcher, canary, residency, stamp = (
        tmp_path / name
        for name in ("bin/studio-exo-llm.sh", "bin/studio-llm-canary.sh", "llm/residency.json", "llm/run/stamp.json")
    )
    executable(tmp_path / "bin/studio-llm.sh", "exec studio-exo-llm.sh\n")
    stamp.parent.mkdir(parents=True)

    def role(new=None):
        """A run of the role: what it keeps, and then the launcher, the canary and the residency file it puts in place"""
        path = f"{tmp_path}/tools:{os.environ['PATH']}"
        run = subprocess.run(
            ["bash", "-c", shell], env={"PATH": path}, capture_output=True, text=True, timeout=30, check=False
        )
        assert run.returncode == 0, run.stderr
        if new:
            launcher.write_text(f"{new} launcher_sha\n")
            canary.write_text(f"{new}\n")
            residency.write_text(f"{new}\n")
        kept = [pathlib.Path(f"{it}.prev") for it in (launcher, canary, residency)]
        (one,) = {it.read_text().split()[0] for it in kept}
        return one

    def start():
        stamp.write_text(
            json.dumps(
                {"backend": "exo", "launcher_sha": hashlib.sha256(launcher.read_bytes()).hexdigest()[:12]},
                separators=(",", ":"),
            )
        )

    # The lane as it is today: its launcher notes no hash
    launcher.write_text("today\n")
    canary.write_text("today\n")
    residency.write_text("today\n")
    stamp.write_text('{"backend":"exo"}')
    assert role(new="first") == "today"
    assert role() == "today"  # the run that restarts
    start()
    assert role(new="second") == "first"
    assert role(new="third") == "first"  # the second was never started
    start()
    assert role() == "third"


def test_the_old_ways_in_are_gone(studio):
    for option in ("--home", "--cluster-only"):
        assert studio.run(option).returncode == 2


# --- health --------------------------------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "code", "answer"),
    [
        (said("home"), 0, f"ready: model={QWEN4}"),
        (said("guest"), 0, f"ready: model={DEEPSEEK}"),
        (said(None, "moving"), 0, "moving:"),
        (said(None, "paused"), 0, "paused:"),
        (said(None, "steady", home={"lastFailure": "boom"}), 1, "last failure: boom"),
        (said("home", beat=75), 1, "controller-stalled"),
    ],
)
def test_health(studio, body, code, answer):
    assert studio.run().returncode == 0
    studio.says(body)
    run = studio.run("--health")
    assert (run.returncode, answer in run.stdout) == (code, True), run.stdout


@pytest.mark.parametrize(("runner", "code"), [("RunnerRunning", 0), ("RunnerLoading", 1)])
def test_these_scripts_beside_the_build_before(studio, runner, code):
    """The role puts them in place and never restarts by itself: until somebody does, the watchdog must leave a lane that serves alone"""
    state = {
        "instances": {"i": {"MlxRingInstance": {"shardAssignments": {"runnerToShard": {"r": {}}}}}},
        "runners": {"r": {runner: {}}},
    }
    with Api(studio.port, {"/state": state}):
        run = studio.run("--health")
        assert (run.returncode, "without a residency controller" in run.stdout) == (code, True), run.stdout
        if code == 0:
            assert studio.run().returncode == 0
            assert not (studio.home / "llm/run/stamp.json").exists()
            assert studio.exo() == []


def test_health_without_exo(studio):
    run = studio.run("--health")
    assert run.returncode == 1 and "api-down" in run.stdout


# --- stopping ------------------------------------------------------------------------------------------------------------------------------------------------


def test_a_stop_pauses_the_controller_first_and_waits_for_the_runner(studio):
    """Or it would load again what is stopped; and DeepSeek's runner writes its conversations to the SSD"""
    assert studio.run().returncode == 0
    run = studio.run("--stop")
    assert run.returncode == 0 and "stopped" in run.stdout, run.stdout
    assert studio.calls() == ["POST /residency/pause", "DELETE /instance/i1", "TERM"]
    assert studio.exo() == [] and studio.runners() == []
    assert studio.sysctl(COLLECTOR) == "0"


def test_a_stop_of_the_build_before(studio):
    """What the role does first when it brings this one in: that build knows nothing of a pause"""
    assert studio.run().returncode == 0
    (studio.fake / "no_residency").write_text("")
    run = studio.run("--stop")
    assert run.returncode == 0 and "stopped" in run.stdout, run.stdout
    assert studio.calls() == ["POST /residency/pause", "DELETE /instance/i1", "TERM"]
    assert studio.exo() == [] and studio.runners() == []


def test_a_stop_of_an_exo_that_does_not_listen(studio):
    assert studio.run().returncode == 0
    (studio.fake / "exo_ignores_term").write_text("")
    run = studio.run("--stop")
    assert run.returncode == 0 and "killed" in run.stdout, run.stdout
    assert studio.exo() == [] and studio.sysctl(COLLECTOR) == "0"


def test_the_role_stops_nothing_while_a_request_is_in_flight():
    """Its own step: Studio 2 may wait longer, as it stops after Studio 1. By hand it can be done at once"""
    tasks = yaml.safe_load((ANSIBLE / "roles/studio_llm/tasks/restart-exo.yml").read_text(encoding="utf-8"))
    (step,) = [it for it in tasks if it["name"].startswith("Stop exo as soon as")]
    defaults = yaml.safe_load((ANSIBLE / "roles/studio_llm/defaults/main.yml").read_text(encoding="utf-8"))
    assert (defaults["studio_llm_quiet_wait_secs"], defaults["studio_llm_restart_busy"]) == (900, False)
    environment = jinja2.Environment(trim_blocks=True, autoescape=False)  # noqa: S701 - a shell script
    environment.filters["bool"] = bool

    def lines(role, *, busy=False):
        given = {"studio_llm_quiet_wait_secs": 900, "studio_llm_restart_busy": busy, "studio_llm_exo_role": role}
        text = environment.from_string(step["ansible.builtin.shell"]).render(studio_llm_bin_dir="bin", **given)
        return [line.strip() for line in text.splitlines()]

    stop = '/bin/bash bin/studio-exo-llm.sh --stop >>"$LOGF" 2>&1 || true'
    for role, seconds in (("master", 900), ("worker", 1080)):
        text = lines(role)
        assert text[text.index(stop) - 1] == f"/bin/bash bin/studio-exo-llm.sh --wait-quiet {seconds} || exit 3"
    assert step["failed_when"] == "studio_llm_stopped.rc == 3"
    assert not any("--wait-quiet" in line for line in lines("master", busy=True))


# --- Studio 2 ------------------------------------------------------------------------------------------------------------------------------------------------


class Api:
    """What answers on the API's port: GET as given; POST with `status` and `body`, and kept in `asked`"""

    def __init__(self, port, get, status=200, body=None):
        self.asked = []
        api = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, code, answer):
                raw = json.dumps(answer).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                self.answer(200 if self.path in get else 404, get.get(self.path))

            def do_POST(self):  # noqa: N802
                api.asked.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.answer(status, body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()


def test_a_restart_waits_for_a_moment_without_a_request(studio):
    answers = {"/residency": said(home={"inFlight": 2})}
    with Api(studio.port, answers):
        threading.Timer(3, answers.update, [{"/residency": said()}]).start()
        began = time.time()
        run = studio.run("--wait-quiet", "30")
    assert run.returncode == 0 and "no request in flight" in run.stdout, run.stdout
    assert 3 <= time.time() - began < 10


@pytest.mark.parametrize("busy", [{"home": {"inFlight": 1}}, {"home": {"waiting": 1}}, {"guest": {"inFlight": 1}}])
def test_a_restart_is_called_off_if_there_is_none(studio, busy):
    with Api(studio.port, {"/residency": said(**busy)}):
        run = studio.run("--wait-quiet", "3")
    assert run.returncode == 3 and "1 request(s) in flight" in run.stdout, run.stdout


def test_a_restart_need_not_wait_for_an_exo_that_is_gone(studio):
    run = studio.run("--wait-quiet", "30")
    assert run.returncode == 0 and "no exo answers" in run.stdout, run.stdout


def test_studio_2_stops_after_studio_1(worker):
    """Without a request in flight, too: a model on both is unloaded while both halves are there"""
    with Api(worker.port, {"/residency": said()}):
        run = worker.run("--wait-quiet", "4")
        assert run.returncode == 3, run.stdout
    run = worker.run("--wait-quiet", "30")
    assert run.returncode == 0 and "no exo answers" in run.stdout, run.stdout


def master(port, *nodes, unseen=()):
    """Studio 1's API, for a worker that asks it, with these nodes in the cluster. The `unseen` went without a word: the state keeps them for minutes"""
    seen = {node: time.time() for node in nodes} | {node: time.time() - 45 for node in unseen}
    last_seen = {node: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)) for node, at in seen.items()}
    return Api(port, {"/residency": said("guest"), "/state": {"lastSeen": last_seen}})


def test_the_other_studio_needs_no_model_of_its_own(worker):
    with master(worker.port, "n1", "n2"):
        run = worker.run()
        assert run.returncode == 0, run.stdout + run.stderr + worker.log()
        args = json.loads((worker.fake / "args.json").read_text())
        assert "--no-api" in args and "--force-master" not in args
        assert worker.run("--health").returncode == 0
        for pid in worker.exo():
            os.kill(pid, signal.SIGKILL)
        worker.wait_for(lambda: not worker.exo())
        run = worker.run("--health")
        assert run.returncode == 1 and "local-process-down" in run.stdout


@pytest.mark.parametrize("unseen", [(), ("n2",)])
def test_the_other_studio_outside_the_cluster_is_not_well(worker, unseen):
    with master(worker.port, "n1", unseen=unseen):
        assert worker.run(READY_TIMEOUT="3").returncode == 1
        assert "not-joined" in worker.log()


# --- a game: Studio 2 has to be free within seconds (studio-exo-llm-stop-now.sh) -----------------------------------------------------------------------------


def with_a_model(worker):
    with master(worker.port, "n1", "n2"):
        assert worker.run().returncode == 0, worker.log()
    assert len(worker.exo()) == 1 and len(worker.runners()) == 1


def test_a_game_gets_the_gpu_at_once(worker):
    with_a_model(worker)
    began = time.time()
    run = worker.run(script=worker.stop_now)
    assert time.time() - began < 3
    assert "server stopped in" in run.stdout and "killed" not in run.stdout
    assert worker.exo() == [] and worker.runners() == []
    # The game gets the Mac's own way with GPU memory
    assert worker.sysctl(COLLECTOR) == "0"
    assert not (worker.home / ".exo/studio-exo-llm.pid").exists()


def test_a_game_and_an_exo_that_does_not_listen(worker):
    with_a_model(worker)
    (worker.fake / "exo_ignores_term").write_text("")
    began = time.time()
    worker.run(script=worker.stop_now)
    assert 2.5 < time.time() - began < 8
    assert worker.exo() == [] and worker.runners() == []


def test_a_game_and_a_runner_that_is_still_busy(worker):
    """It is given the time to close its RDMA connection, and not longer. Its exo is gone by then"""
    (worker.fake / "runner_ignores_term").write_text("")
    (worker.fake / "runner_outlives_exo").write_text("")
    with_a_model(worker)
    began = time.time()
    run = worker.run(script=worker.stop_now)
    assert 16 < time.time() - began < 22
    assert "its runner had to be killed" in run.stdout and "STILL RUNNING" not in run.stdout
    assert worker.runners() == [] and worker.sysctl(COLLECTOR) == "0"


def test_a_game_with_nothing_to_stop(worker):
    run = worker.run(script=worker.stop_now)
    assert (run.returncode, run.stdout) == (0, "")


def test_a_game_leaves_other_processes_alone(worker):
    """Another exo on another port, and another Python's workers"""
    with_a_model(worker)
    others = [
        subprocess.Popen(["bash", "-c", "while :; do sleep 0.1; done", name])
        for name in (
            f"python -m exo -v --api-port {worker.port + 1}",
            "/other/python -c from multiprocessing.spawn import spawn_main",
        )
    ]
    try:
        worker.run(script=worker.stop_now)
        assert [other.poll() for other in others] == [None, None]
    finally:
        for other in others:
            other.kill()


# --- the canary ----------------------------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (200, {"choices": [{"message": {"content": "OK"}}]}, 0),
        # DeepSeek is loaded: the lane is well, and nothing is to be loaded for this question
        (503, {"error": {"reason": "not_loaded", "code": 503}}, 0),
        (503, {"error": {"reason": "device_away", "code": 503}}, 1),
        (500, {"error": {"message": "boom"}}, 1),
        # exo wasn't restarted yet: the build before doesn't know the name
        (404, {"error": {"message": "Model not found"}}, 0),
    ],
)
def test_the_canary(studio, status, body, code):
    """Exit code 1 makes the watchdog start the lane again"""
    with Api(studio.port, {"/residency": said("guest"), "/state": {}}, status, body) as lane:
        run = studio.run(script=studio.canary)
    assert run.returncode == code, run.stdout + run.stderr + studio.log()
    (asked,) = lane.asked
    # Under the name that never loads anything, and as somebody whose cached prompt goes before anyone's conversation
    assert (asked["model"], asked["service_tier"], asked["max_tokens"]) == ("qwen4-if-loaded", "flex", 2)


def test_the_canary_starts_nothing_that_was_switched_off(studio):
    (studio.home / ".exo/hold-local-llm").write_text("")
    assert studio.run(script=studio.canary).returncode == 0
