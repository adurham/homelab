"""idle_age.sh (runs on a Studio): seconds since the home lane last finished a request, from studio-llm.log."""

import os
import subprocess
import sys
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "m0" / "remote" / "idle_age.sh"
ON, OFF = "\x1b[1m", "\x1b[0m"

# The script uses BSD `date -j -f`; this stands in for it where the tests run on Linux.
SHIM = f"""#!{sys.executable}
import sys, time
a = sys.argv[1:]
if a[:1] == ["-j"]:
    print(int(time.mktime(time.strptime(a[3], a[2]))))
else:
    print(int(time.time()))
"""


def line(seconds_ago, message, colour=True):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - seconds_ago))
    level, msg = (f"{ON}INFO    {OFF}", f"{ON}{message}{OFF}") if colour else ("INFO    ", message)
    return f"[ {stamp}.000 | {level} | exo.worker.runner.runner:handle_generation_tasks:812 ] {msg}\n"


def age(tmp_path, text):
    shim = tmp_path / "date"
    shim.write_text(SHIM)
    shim.chmod(0o755)
    log = tmp_path / "studio-llm.log"
    log.write_text(text)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "STUDIO_LLM_LOG": str(log)}
    out = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=True)
    return int(out.stdout.strip())


def test_coloured_ready_line_gives_its_age(tmp_path):
    got = age(tmp_path, line(900, "runner running") + line(600, "runner ready"))
    assert 599 <= got <= 605


def test_coloured_running_line_is_busy(tmp_path):
    assert age(tmp_path, line(600, "runner ready") + line(500, "runner running")) == 0


def test_uncoloured_lines_still_count(tmp_path):
    assert age(tmp_path, line(300, "runner running", colour=False)) == 0


def test_request_text_mentioning_the_words_is_ignored(tmp_path):
    chatter = line(5, "Master indexing event: TaskCreated(content='log says ] runner running today')", colour=False)
    got = age(tmp_path, line(600, "runner ready") + chatter)
    assert 599 <= got <= 605


def test_no_transition_in_the_log(tmp_path):
    assert age(tmp_path, "nothing here\n") == 99999
