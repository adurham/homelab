#!/bin/sh
# Hermes cron, every 30 minutes: is the Studios' model lane well? Silent while it is, and one line around 09:00. Reads only.
#
# Knows both lanes. exo that loads its models on request (GET /residency answers): one Qwen4 on Studio 1 is its state of rest, a second one on Studio 2
# comes and goes, and DeepSeek has both Studios while it is used, so only what its controller itself calls wrong is a problem. The lane before it: two
# fixed Qwen4, one on each Studio.
#
# For trying it out: WATCH_NOW=HHMM, WATCH_LIMIT=GB, WATCH_API=URL, WATCH_LANE=lane.py (memory from the logs), WATCH_STATE=FILE, WATCH_SSH=ssh
exec python3 - <<'PY'
import json
import os
import pathlib
import re
import subprocess
import time
import urllib.error
import urllib.request

HOME = pathlib.Path.home()
API = os.environ.get("WATCH_API", "http://192.168.86.77:52600")
LANE = os.environ.get("WATCH_LANE", str(HOME / "repos/dynload-20261223/deploy/lane.py"))
STATE = pathlib.Path(os.environ.get("WATCH_STATE", str(HOME / ".hermes/cache/qwen-lane-watch.json")))
QUIET = HOME / ".hermes/cache/qwen-lane-quiet-until"  # whoever works on the lane puts a time (seconds since 1970) there
LIMIT = os.environ.get("WATCH_LIMIT", "110")
now = int(os.environ.get("WATCH_NOW", time.strftime("%H%M")))
bad, notes = [], []
if QUIET.exists() and time.time() < float(QUIET.read_text().strip() or 0):
    raise SystemExit(0)


def get(path):
    """The answer, None for a 404. Three tries: exo stands still for some seconds while it writes a dump"""
    for attempt in range(3):
        try:
            with urllib.request.urlopen(API + path, timeout=15) as answer:
                return json.loads(answer.read())
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            problem = error
        except (OSError, ValueError) as error:
            problem = error
        time.sleep(float(os.environ.get("WATCH_PAUSE", "10")) * (attempt < 2))
    raise OSError(f"{API} doesn't answer ({problem})")


def lane(*words):
    done = subprocess.run(["python3", LANE, *words], capture_output=True, text=True, timeout=90, check=False)
    return done.returncode, done.stdout + done.stderr


def game():
    """Whether a game has Studio 2 (or it can't be reached at all)"""
    command = [os.environ.get("WATCH_SSH", "ssh"), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "macstudio-m4-2", "~/bin/studio-llm-rig-check.sh >/dev/null 2>&1"]
    return subprocess.run(command, capture_output=True, timeout=60, check=False).returncode != 0


def memory(studio):
    """The most its present Qwen4 has held, from its log"""
    code, said = lane("cache", str(studio), "--stop-at", LIMIT)
    peak = re.findall(r"highest: .*prompts, ([\d.]+) GB", said)
    notes.append(f"Studio {studio} {peak[-1] if peak else 'unread'} GB")
    if code == 3:
        bad.append(f"Studio {studio}'s memory went over {LIMIT} GB.")
    elif code:
        bad.append(f"Studio {studio}'s memory log could not be read.")


def on_request(said):
    before = json.loads(STATE.read_text()) if STATE.exists() else {}
    if said["beatSecondsAgo"] > 60:
        bad.append(f"exo's controller has stood still for {said['beatSecondsAgo']:.0f} s.")
    if said["resident"] is None and said["state"] not in ("moving", "starting", "paused"):
        failure = said["models"]["home"]["lastFailure"]
        bad.append(f"no model is loaded and none is being loaded (last failure: {failure}).")
    if said["stuckOn"]:
        bad.append(f"a model's process can't be stopped on {', '.join(said['stuckOn'])}.")
    paused = said["state"] == "paused"
    if paused and before.get("paused"):
        bad.append(f"loading models has been paused for more than half an hour (done? curl -X POST {API}/residency/resume).")
    # The count starts again with exo
    new = said["alerts"] - (before.get("alerts", 0) if said["alerts"] >= before.get("alerts", 0) else 0)
    if new > 0:
        told = [" ".join(str(it[key]) for key in ("at", "event", "why") if it.get(key)) for it in said["log"] if it.get("alert")]
        bad.append(f"{new} new alert(s): {'; '.join(told[-new:]) or 'no longer in its log'}.")
    state = get("/state")
    if len(state.get("nodeIdentities") or {}) < 2 and before.get("alone") and not game():
        bad.append("Studio 2 has been out of the cluster for half an hour, without a game: DeepSeek and a second Qwen4 can't be had.")
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"alerts": said["alerts"], "paused": paused, "alone": len(state.get("nodeIdentities") or {}) < 2}))
    if said["resident"] == "home":
        _, look = lane("look")
        for studio in (1, 2):
            found = re.search(rf"^Studio {studio}: .*, (\d+) instance", look, re.MULTILINE)
            if found and found.group(1) != "0":
                memory(studio)
    names = {"home": "Qwen4", "guest": "DeepSeek", None: "nothing"}
    return f"{names[said['resident']]} loaded ({said['state']}), {said['swapsInWindow']} swaps in the last hour"


def two_fixed():
    _, look = lane("look")
    for studio in (1, 2):
        memory(studio)
        if studio == 2 and game():
            continue
        part = look.split(f"Studio {studio}:", 1)[-1].split("Studio ", 1)[0]
        if not re.search(r"Runner(Ready|Running)", part):
            bad.append(f"Studio {studio} has no model ready.")
    return "two fixed Qwen4"


try:
    said = get("/residency")
    what = on_request(said) if said is not None else two_fixed()
except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as error:
    what = "unknown"
    bad.append(f"it can't be looked at: {type(error).__name__}: {error}.")
if bad:
    print(f"Qwen lane problem: {' '.join(bad)} Now: {what}. Peak memory: {', '.join(notes) or 'not looked at'}.")
elif 900 <= now < 930:
    print(f"Qwen lane: fine. {what}. Peak memory: {', '.join(notes) or 'nothing of Qwen4 loaded'} (limit {LIMIT}).")
PY
