"""dsv-mode beside an exo that loads DeepSeek itself (GET :52600/residency answers): it must not open a window, nor restore from one."""

import json
import os
import pathlib
import subprocess

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "dsv_mode.sh"


def dsv_mode(tmp_path, answer, *args, body=""):
    """With a curl that gives this HTTP status (and this body, where the status isn't asked for), and an ssh that only notes that it was called"""
    (tmp_path / "body").write_text(body)
    curl = f'case "$*" in *http_code*) printf {answer};; *) cat {tmp_path}/body;; esac'
    for name, text in {"curl": curl, "ssh": f"echo x >>{tmp_path}/ssh_calls; exit 255"}.items():
        tool = tmp_path / "bin" / name
        tool.parent.mkdir(exist_ok=True)
        tool.write_text(f"#!/bin/bash\n{text}\n")
        tool.chmod(0o755)
    env = {**os.environ, "HOME": str(tmp_path), "PATH": f"{tmp_path}/bin:{os.environ['PATH']}"}
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60, check=False)


@pytest.mark.parametrize("command", ["on", "off", "keep"])
def test_it_refuses_and_says_what_to_do_instead(tmp_path, command):
    run = dsv_mode(tmp_path, "200", command)
    assert run.returncode == 1
    assert "/residency/load/guest" in run.stderr
    assert not (tmp_path / "ssh_calls").exists()


@pytest.mark.parametrize("command", ["renew", "rearm"])
def test_the_daily_timer_does_not_fail(tmp_path, command):
    run = dsv_mode(tmp_path, "200", command)
    assert (run.returncode, "nothing to do" in run.stdout) == (0, True)


@pytest.mark.parametrize(
    ("resident", "copies", "said"), [("home", 1, "Qwen4 x1"), ("home", 2, "Qwen4 x2"), ("guest", 0, "DeepSeek")]
)
def test_status_says_what_exo_has_loaded(tmp_path, resident, copies, said):
    body = json.dumps({"state": "steady", "resident": resident, "alerts": 0, "models": {"home": {"instances": [{}] * copies}}})
    run = dsv_mode(tmp_path, "200", "status", body=body)
    assert run.stdout == f"now: exo decides (steady). Loaded: {said}. Alerts: 0\n"
    assert not (tmp_path / "ssh_calls").exists()


def test_with_the_build_before_it_works_as_it_did(tmp_path):
    run = dsv_mode(tmp_path, "404", "renew")
    assert run.returncode == 0 and "mode is not deepseek" in run.stdout
