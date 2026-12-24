"""The workstation's two watching scripts of Hermes cron, really run: qwen_lane_watch.sh against a small stand-in for exo's API, on the lane that loads its
models on request and on the one before it, and local-lane-health.sh against a database of its own. One Qwen4 is a good state now; so are none, while
DeepSeek has the Studios, and two."""

import datetime
import http.server
import json
import pathlib
import sqlite3
import subprocess
import threading
import time

import pytest

FILES = pathlib.Path(__file__).resolve().parents[1]


class Exo:
    """exo's API as the watch asks it. `residency` None: the lane before, which has no such address"""

    def __init__(self):
        self.residency, self.nodes, self.down = None, 2, False
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = {"/residency": outer.residency, "/state": {"nodeIdentities": {str(n): {} for n in range(outer.nodes)}}}.get(self.path)
                code = 500 if outer.down else 404 if body is None else 200
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def said(resident="home", state="steady", **changes):
    models = {role: {"instances": [], "lastFailure": None} for role in ("home", "guest")}
    return {"state": state, "resident": resident, "models": models, "alerts": 0, "log": [], "stuckOn": [], "beatSecondsAgo": 0.4, "swapsInWindow": 2} | changes


@pytest.fixture
def watch(tmp_path):
    exo = Exo()
    lane, ssh = tmp_path / "lane.py", tmp_path / "ssh"
    # `look` and `cache N` of the real one: which Studio has an instance, and the most its runner has held
    lane.write_text(
        "import json, pathlib, sys\n"
        f"now = json.loads(pathlib.Path({str(tmp_path / 'lane.json')!r}).read_text())\n"
        "if sys.argv[1] == 'look':\n"
        "    for n in (1, 2):\n"
        "        print(f'Studio {n}: 1 exo process(es), memory in use 70 GB, {now[\"instances\"][n - 1]} instance(s)')\n"
        "        if now['instances'][n - 1]: print('  instance 0a1b2c3d: limit 8, RunnerReady, 0 request(s) in flight, 0 left over from killed runners')\n"
        "else:\n"
        "    gb = now['gb'][int(sys.argv[2]) - 1]\n"
        "    print(f'  highest: 3 cached prompts, {gb} GB'); sys.exit(3 if gb > 110 else 0)\n"
    )

    def run(residency, *, instances=(1, 0), gb=(66.0, 57.0), nodes=2, game=False, clock="1500", down=False):
        exo.residency, exo.nodes, exo.down = residency, nodes, down
        (tmp_path / "lane.json").write_text(json.dumps({"instances": instances, "gb": gb}))
        ssh.write_text(f"#!/bin/sh\nexit {1 if game else 0}\n")
        ssh.chmod(0o755)
        environment = {
            "PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "WATCH_API": f"http://127.0.0.1:{exo.server.server_port}", "WATCH_LANE": str(lane),
            "WATCH_SSH": str(ssh), "WATCH_NOW": clock, "WATCH_PAUSE": "0",
        }  # fmt: skip
        done = subprocess.run(["sh", str(FILES / "qwen_lane_watch.sh")], capture_output=True, text=True, env=environment, timeout=60, check=False)
        assert (done.returncode, done.stderr) == (0, ""), done.stderr
        return done.stdout.strip()

    yield run
    exo.server.shutdown()


@pytest.mark.parametrize(
    ("residency", "instances"),
    [
        (said(), (1, 0)),  # the state of rest
        (said(), (1, 1)),  # two requests overlapped
        (said("guest"), (1, 1)),  # DeepSeek has both
        (said(None, "moving"), (0, 0)),
        (None, (1, 1)),  # the lane before, two fixed ones
    ],
)
def test_a_good_lane_is_silent_but_for_one_line_in_the_morning(watch, residency, instances):
    assert watch(residency, instances=instances) == ""
    assert watch(residency, instances=instances, clock="0910").startswith("Qwen lane: fine.")


def test_deepseeks_memory_is_no_qwen4s(watch):
    """It holds 107 GiB of each Studio by design"""
    assert watch(said("guest"), instances=(1, 1), gb=(115.0, 115.0)) == ""
    assert "Studio 1's memory went over 110 GB" in watch(said(), gb=(115.0, 115.0))
    assert "Studio 2's" not in watch(said(), gb=(66.0, 115.0)), "no Qwen4 is there: the last one's log says nothing"


def test_what_is_wrong_is_told(watch):
    assert "no model is loaded" in watch(said(None))
    assert "stood still for 90 s" in watch(said(beatSecondsAgo=90))
    assert "can't be stopped on studio-2" in watch(said(stuckOn=["studio-2"]))
    assert "doesn't answer" in watch(said(), down=True)


def test_an_alert_is_told_once(watch):
    log = [{"at": "2026-12-24T19:00:00Z", "event": "gave up for now", "alert": True, "why": "no progress"}]
    assert "1 new alert(s): 2026-12-24T19:00:00Z gave up for now no progress" in watch(said(alerts=1, log=log))
    assert watch(said(alerts=1, log=log)) == ""
    assert "1 new alert(s)" in watch(said(alerts=2, log=log * 2))
    assert watch(said()) == "", "exo has started again"


def test_a_pause_and_a_missing_studio_are_told_the_second_time(watch):
    for state, changes in ((said(None, "paused"), {}), (said(), {"nodes": 1})):
        assert watch(state, **changes) == ""
        assert watch(state, **changes) != ""
        assert watch(said()) == ""
    # Not while a game has it
    assert watch(said(), nodes=1, game=True) == watch(said(), nodes=1, game=True) == ""


def test_whoever_works_on_the_lane_can_silence_it(watch, tmp_path):
    quiet = tmp_path / ".hermes/cache/qwen-lane-quiet-until"
    quiet.parent.mkdir(parents=True, exist_ok=True)
    quiet.write_text(f"{time.time() + 600:.0f}\n")
    assert watch(said(None)) == ""
    quiet.write_text(f"{time.time() - 1:.0f}\n")
    assert "no model is loaded" in watch(said(None))


def test_the_lane_before_needs_both(watch):
    assert "Studio 2 has no model ready" in watch(None, instances=(1, 0))
    assert watch(None, instances=(1, 0), game=True) == ""


# --- the daily check of the helpers -------------------------------------------------------------------------------------------------------------------------


def health(home, journal, calls):
    """`calls`: task -> (local, all)"""
    (home / ".hermes").mkdir(exist_ok=True)
    database = home / ".hermes/state.db"
    database.unlink(missing_ok=True)
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE session_model_usage (session_id, task, billing_provider, billing_base_url, api_call_count, last_seen)")
        for task, (local, total) in calls.items():
            rows = [("studio-mlx", "http://192.168.86.77:52600/v1", local), ("ollama-cloud-team", "https://ollama.com/v1", total - local)]
            db.executemany("INSERT INTO session_model_usage VALUES (?, ?, ?, ?, ?, ?)", [(task, task, provider, url, count, time.time()) for provider, url, count in rows if count])
    (home / "journal").write_text("".join(json.dumps(entry) + "\n" for entry in journal))
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(home), "LANE_JOURNAL": str(home / "journal")}
    done = subprocess.run(["sh", str(FILES / "local-lane-health.sh")], capture_output=True, text=True, env=environment, timeout=60, check=False)
    assert (done.returncode, done.stderr) == (0, ""), done.stderr
    return done.stdout


def ago(hours, **entry):
    at = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=hours)
    return {"at": at.strftime("%Y-%m-%dT%H:%M:%SZ"), **entry}


GUEST, HOME = {"kind": "load", "to": "guest"}, {"kind": "load", "to": "home"}


def test_calls_that_went_to_the_cloud_while_deepseek_had_the_studios_are_no_fault(tmp_path):
    calls = {"background_review": (50, 100), "memory_extraction": (60, 100), "session_search": (10, 10)}
    assert "background_review served locally 50/100 (<80%, DeepSeek had the Studios 0%" in health(tmp_path, [], calls)
    twelve = [ago(30, event="begin", **GUEST), ago(30, event="end", **GUEST), ago(12, event="begin", **HOME), ago(12, event="end", **HOME)]
    assert health(tmp_path, twelve, calls) == ""
    # It still has them
    assert health(tmp_path, [ago(10, event="begin", **GUEST), ago(10, event="end", **GUEST)], calls) == ""
    # More went there than that explains
    told = health(tmp_path, twelve, calls | {"background_review": (20, 100)})
    assert "background_review served locally 20/100 (<40%, DeepSeek had the Studios 50%" in told and "memory_extraction" not in told
    # exo was started again: with Qwen4
    assert "had the Studios 4%" in health(tmp_path, [ago(20, event="begin", **GUEST), ago(19, event="started")], calls)
