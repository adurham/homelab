#!/usr/bin/python3
"""End a DeepSeek window on this Studio when it is over, whatever became of the workstation that opened it. Cron, every minute, on both Studios.

A window is what the hold file ~/.exo/hold-local-llm says (dsv-mode writes it, the same on both):
    window=<id>          without this line it is somebody's own hold, and nothing here touches it
    phase=opening|open
    until=<epoch>        open: when the window ends at the latest. opening: how long the step it is in may take
    idle_min=<minutes>   it also ends after so long without a request; 0 = never

It is over when `until` has passed or a game has this Studio, and once it is open also when DeepSeek isn't there any more or nobody has used it for
idle_min minutes. This then starts `studio-exo-llm.sh --home`: DeepSeek parks its conversations and goes, Qwen4 comes back. The other Studio's guard
finds DeepSeek gone and does the same there.

One run looks every 10 s for most of its minute. What it has to remember between runs is in window-guard.json next to the hold file.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import shlex
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

GONE_S = 8  # DeepSeek isn't in the cluster: in two looks, 10 s apart
SILENT_S = 180  # the API doesn't answer
LOADING_S = 600  # DeepSeek is there but not ready: exo starts a runner that died again, which takes about 2 minutes
UNSEEN_S = 30  # a node that died without a word stays in the state for minutes; a live one is heard from about once a second


def read_window(hold: Path) -> dict | None:
    """The window the hold file describes; None without one."""
    try:
        lines = dict(line.split("=", 1) for line in hold.read_text().splitlines() if "=" in line)
    except (OSError, UnicodeDecodeError):
        return None
    if not lines.get("window"):
        return None

    def number(name: str, otherwise: int) -> int:
        value = lines.get(name, "")
        return int(value) if value.isdigit() else otherwise

    # Without a readable end it is over: a window that nothing ends would keep Qwen4 away for good
    return {
        "id": lines["window"],
        "phase": lines.get("phase", ""),
        "until": number("until", 0),
        "idle_min": number("idle_min", 0),
    }


def presence(state: dict, model: str, now: float) -> str:
    """ready, loading or gone: what the cluster's state says about this model."""
    runners = state.get("runners") or {}

    def unseen(node: str) -> bool:
        try:
            at = datetime.fromisoformat(state["lastSeen"][node].replace("Z", "+00:00"))
        except (KeyError, TypeError, AttributeError, ValueError):
            return False
        return now - at.astimezone(timezone.utc).timestamp() > UNSEEN_S

    for tagged in (state.get("instances") or {}).values():
        body = next((v for k, v in tagged.items() if k.startswith("Mlx")), tagged)
        assignments = body.get("shardAssignments") or {}
        if assignments.get("modelId") != model:
            continue
        of_node = assignments.get("nodeToRunner") or {}
        if any(unseen(node) for node in of_node):
            return "gone"  # it lost a Studio, and needs both
        up = [bool({"RunnerReady", "RunnerRunning"} & set(runners.get(r) or {})) for r in of_node.values()]
        return "ready" if up and all(up) else "loading"
    return "gone"


def usage(metrics: str, model: str) -> tuple[float, float]:
    """Requests this API is answering now, and how many the model has answered."""
    samples = re.findall(r"^(exo_requests_in_flight|exo_generation_requests_total)(\{.*\})? ([0-9.e+]+)$", metrics, re.M)
    running = sum(float(value) for name, _, value in samples if name == "exo_requests_in_flight")
    answered = sum(float(value) for name, labels, value in samples if name != "exo_requests_in_flight" and f'model_id="{model}"' in labels)
    return running, answered


def decide(window: dict, seen: dict, memory: dict, now: float) -> tuple[str | None, dict]:
    """Why the window is over (None: it isn't), and what to remember.

    seen: rig (a game has this Studio), exo (it runs here), deepseek (ready, loading, gone; None: no answer), usage (None: not known here)."""
    memory = dict(memory) if memory.get("window") == window["id"] else {"window": window["id"], "used_at": now}
    for since, is_so in (
        ("gone_since", seen["deepseek"] == "gone" or not seen["exo"]),
        ("silent_since", seen["deepseek"] is None),
        ("loading_since", seen["deepseek"] == "loading"),
    ):
        memory[since] = (memory.get(since) or now) if is_so else None
    if seen["usage"] is not None:
        running, answered = seen["usage"]
        if running or answered != memory.get("answered"):
            memory["used_at"] = now
        memory["answered"] = answered

    def lasts(since: str, seconds: float) -> bool:
        return memory[since] is not None and now - memory[since] >= seconds

    if seen["rig"]:
        return "a game has this Studio", memory
    if now >= window["until"]:
        return "its time is up" if window["phase"] == "open" else "it never finished opening", memory
    if window["phase"] != "open":
        memory["used_at"] = now
        return None, memory
    if lasts("gone_since", GONE_S):
        return "DeepSeek isn't loaded any more" if seen["exo"] else "exo isn't running on this Studio", memory
    if lasts("silent_since", SILENT_S):
        return f"the cluster's API hasn't answered for {SILENT_S // 60} minutes", memory
    if lasts("loading_since", LOADING_S):
        return f"DeepSeek hasn't been ready for {LOADING_S // 60} minutes", memory
    if seen["usage"] is not None and window["idle_min"] and now - memory["used_at"] >= window["idle_min"] * 60:
        return f"no request for {window['idle_min']} minutes", memory
    return None, memory


def look(args: argparse.Namespace, now: float) -> dict:
    def get(path: str) -> str | None:
        try:
            with urllib.request.urlopen(args.api + path, timeout=5) as answer:
                return answer.read().decode()
        except (OSError, ValueError):
            return None

    state, metrics = get("/state"), get("/metrics") if args.master else None
    try:
        deepseek = None if state is None else presence(json.loads(state), args.model, now)
    except ValueError:
        deepseek = None
    exo = subprocess.run(["pgrep", "-f", f"[-]m exo .*--api-port {args.port}"], stdout=subprocess.DEVNULL, check=False).returncode == 0
    return {
        "rig": (args.state_dir / "rig-hold").exists(),
        "exo": exo,
        "deepseek": deepseek,
        "usage": None if metrics is None else usage(metrics, args.model),
    }


def main() -> int:
    home = Path.home()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", required=True, help="the model a window is for")
    parser.add_argument("--api", required=True, help="the cluster's API, seen from this Studio")
    parser.add_argument("--port", type=int, default=52600, help="the lane's port, to know its exo process by")
    parser.add_argument("--master", action="store_true", help="the API runs here: this guard also watches whether anybody uses the window")
    parser.add_argument("--state-dir", type=Path, default=home / ".exo")
    parser.add_argument("--log", type=Path, default=home / "Library/Logs/studio-llm.log")
    parser.add_argument("--go-home", default=f"{home}/bin/studio-llm-start.sh --home", help="the command that ends a window here")
    parser.add_argument("--looks", type=int, default=5)
    parser.add_argument("--every", type=float, default=10)
    args = parser.parse_args()
    hold, remembered = args.state_dir / "hold-local-llm", args.state_dir / "window-guard.json"
    if read_window(hold) is None:
        return 0

    lock = open(args.state_dir / "window-guard.lock", "w")  # noqa: SIM115 - held until this process ends
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # the previous minute's run is still at it
    for turn in range(args.looks):
        if turn:
            time.sleep(args.every)
        window, now = read_window(hold), time.time()
        if window is None:
            return 0
        try:
            memory = json.loads(remembered.read_text())
        except (OSError, ValueError):
            memory = {}
        over, memory = decide(window, look(args, now), memory, now)
        remembered.write_text(json.dumps(memory))
        if over:
            with args.log.open("a") as log:
                log.write(f"{time.strftime('%F %T')} window-guard: window {window['id']} is over: {over}. Going home\n")
            subprocess.run(shlex.split(args.go_home), stdin=subprocess.DEVNULL, check=False)
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
