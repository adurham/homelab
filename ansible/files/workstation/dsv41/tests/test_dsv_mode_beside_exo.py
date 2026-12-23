"""dsv-mode beside an exo that loads DeepSeek itself (GET :52600/residency answers): it must not open a window, nor restore from one."""

import os
import pathlib
import subprocess

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "dsv_mode.sh"


def dsv_mode(tmp_path, answer, *args):
    """With a curl that gives this HTTP status, and an ssh that only notes that it was called"""
    for name, text in {"curl": f"printf {answer}", "ssh": f"echo x >>{tmp_path}/ssh_calls; exit 255"}.items():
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


def test_with_the_build_before_it_works_as_it_did(tmp_path):
    run = dsv_mode(tmp_path, "404", "renew")
    assert run.returncode == 0 and "mode is not deepseek" in run.stdout
