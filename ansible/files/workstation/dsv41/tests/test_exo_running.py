"""exo_running (m0/r1_env.sh) decides whether r1_restore stops the DeepSeek cluster lane before starting Qwen4."""

import os
import subprocess
from pathlib import Path

ENV_SH = Path(__file__).resolve().parents[1] / "m0" / "r1_env.sh"

HOME = ".venv/bin/python -m exo -v --force-master --api-port 52600"
DEEPSEEK = ".venv/bin/python -m exo -v --force-master"


def exo_running(tmp_path, listening: bool, processes: dict[int, str]) -> bool:
    """Run the real function with `on` running locally and lsof/pgrep/ps stubbed."""
    stubs = {
        "lsof": "exit 0" if listening else "exit 1",
        "pgrep": "\n".join(f"echo {pid}" for pid in processes) or "exit 1",
        "ps": 'for a in "$@"; do last=$a; done\ncase "$last" in\n'
        + "".join(f"{pid}) echo '{cmd}';;\n" for pid, cmd in processes.items())
        + "*) exit 1;;\nesac",
    }
    for name, body in stubs.items():
        path = tmp_path / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    function = next(line for line in ENV_SH.read_text().splitlines() if line.startswith("exo_running()"))
    script = f'on() {{ shift; sh -c "$1"; }}\n{function}\nexo_running 1\n'
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}")
    return subprocess.run(["bash", "-c", script], env=env).returncode == 0


def test_idle_deepseek_lane_listening_on_its_port_is_running(tmp_path):
    assert exo_running(tmp_path, listening=True, processes={10: DEEPSEEK})


def test_deepseek_process_not_yet_listening_is_running(tmp_path):
    assert exo_running(tmp_path, listening=False, processes={10: DEEPSEEK})


def test_home_lane_alone_is_not_the_cluster_lane(tmp_path):
    assert not exo_running(tmp_path, listening=False, processes={11: HOME})


def test_nothing_running(tmp_path):
    assert not exo_running(tmp_path, listening=False, processes={})
