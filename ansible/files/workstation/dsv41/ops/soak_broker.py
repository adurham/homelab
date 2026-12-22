#!/usr/bin/python3
"""soak_broker.py -- unattended end-to-end soak + fault injection for the dsv-broker.

Each cycle sends ONE POST /v1/chat/completions (DeepSeek model) at home, so the broker
auto-opens the window, then releases it back to Qwen4 and checks the result. Optional faults
on the first cycles:
  broker-restart  systemctl --user restart dsv-broker ~30 s into the open (client loses the
                  request); the retry must succeed against the reconciled new broker.
  kill-runner     SIGKILL the loading exo runner on Studio 1 ~60 s into the open; the open
                  must fail cleanly, home_fallback must bring Qwen4 back, and the retry must work.
  kill-exo        SIGKILL the exo process 20 s after a window is open; the broker must notice
                  the window is lost and return to home; release then reports already-home.

Usage: soak_broker.py --cycles 12 [--faults broker-restart,kill-runner,kill-exo] [--out PATH]
Writes one JSONL line per cycle (also to stdout). Exit 0 only if every cycle passed.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request

HOME = os.path.expanduser("~")
MODEL = "LibertAIDAI/DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw"
BROKER = os.environ.get("DSV_BROKER_BASE", "http://127.0.0.1:52420")
TOKEN_FILE = os.path.join(HOME, ".hermes", "dsv-mode", "broker.token")
S1 = os.path.join(HOME, ".hermes", "bin", "s1")
S2 = "macstudio-m4-2"
QWEN1_HEALTH = "http://192.168.86.77:52600/v1/models"


def token() -> str:
    return open(TOKEN_FILE).read().strip()


def call(method: str, path: str, body: dict | None = None, timeout: float = 60.0) -> tuple[int, bytes]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BROKER + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token())
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:  # noqa: BLE001
        return 0, repr(e).encode()


def status() -> dict:
    code, raw = call("GET", "/status", timeout=15)
    try:
        return json.loads(raw)
    except Exception:
        return {"error": raw.decode(errors="replace")[:200], "code": code}


def chat(timeout: float = 1500.0) -> tuple[int, str, str]:
    code, raw = call("POST", "/v1/chat/completions", {
        "model": MODEL,
        "messages": [{"role": "user", "content": "What is 21+21? Reply with the number only."}],
        "max_tokens": 16,
    }, timeout=timeout)
    try:
        obj = json.loads(raw)
        txt = obj["choices"][0]["message"].get("content") or ""
        return code, txt.strip(), json.dumps(obj)[:300]
    except Exception:
        return code, "", raw.decode(errors="replace")[:300]


def qwen_ok() -> bool:
    """Qwen4 home lane healthy: /v1/models 200 and (exo) a Ready/Running resident runner; fork has no /state."""
    try:
        with urllib.request.urlopen(QWEN1_HEALTH, timeout=5) as r:  # noqa: S310
            if r.status != 200:
                return False
    except Exception:
        return False
    base = QWEN1_HEALTH.split("/v1/models", 1)[0]
    try:
        with urllib.request.urlopen(base + "/state", timeout=5) as r:  # noqa: S310
            state = json.loads(r.read())
    except Exception:
        return True  # fork lane: no /state endpoint
    instances = state.get("instances") if isinstance(state, dict) else None
    runners = state.get("runners") if isinstance(state, dict) else None
    if not isinstance(instances, dict) or not isinstance(runners, dict) or not instances:
        return False

    def up(status: object) -> bool:
        return isinstance(status, dict) and ("RunnerReady" in status or "RunnerRunning" in status)

    for inst in instances.values():
        if not isinstance(inst, dict):
            continue
        body = None
        for key in ("MlxRingInstance", "MlxJacclInstance"):
            if isinstance(inst.get(key), dict):
                body = inst[key]
                break
        if not isinstance(body, dict):
            continue
        runner_ids = list(((body.get("shardAssignments") or {}).get("runnerToShard") or {}).keys())
        if runner_ids and all(up(runners.get(r)) for r in runner_ids):
            return True
    return False


def ssh_kill(host: str, pattern: str) -> None:
    cmd = ([host] if host == S1 else ["ssh", "-o", "IdentitiesOnly=yes", host]) + \
          ["pkill -9 -f '%s' || true" % pattern]
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except Exception:  # noqa: BLE001
        pass


def wait_broker(timeout: float = 240.0) -> bool:
    """Wait until the broker answers /status again (e.g. after a restart) and the rig is at home."""
    end = time.time() + timeout
    while time.time() < end:
        st = status()
        if st.get("state") is not None:
            if st.get("state") == "home":
                return True
        time.sleep(3)
    return False


def run_cycle(i: int, fault: str, out: str) -> bool:
    t0 = time.time()
    rec: dict = {"cycle": i, "ts": time.strftime("%FT%T"), "fault": fault or "none", "ok": False}
    wait_broker(120)
    st0 = status()
    rec["state0"] = st0.get("state")
    if st0.get("state") != "home":
        # not at home before the cycle: release first
        call("POST", "/window/release", {}, timeout=600)
        wait_broker(120)
    timer = None
    if fault == "broker-restart":
        def _restart() -> None:
            time.sleep(30)
            subprocess.run(["systemctl", "--user", "restart", "dsv-broker.service"], capture_output=True, timeout=60)
        timer = threading.Thread(target=_restart, daemon=True)
        timer.start()
    elif fault == "kill-runner":
        def _kr() -> None:
            # the runner only exists once the load starts (~2 min into the open, after the 90 s quiesce drain)
            end = time.time() + 420
            while time.time() < end:
                time.sleep(5)
                try:
                    # the runner is a multiprocessing (spawn) child of `python -m exo -v`: its cmdline has
                    # multiprocessing.spawn / spawn_main, NOT the module name (pgrep exo.worker.runner never matched)
                    r = subprocess.run([S1, "pgrep -f multiprocessing.spawn | head -1"], capture_output=True,
                                       text=True, timeout=20)
                except Exception:  # noqa: BLE001
                    continue
                if r.returncode == 0 and r.stdout.strip():
                    time.sleep(20)
                    ssh_kill(S1, "multiprocessing.spawn")
                    return
        timer = threading.Thread(target=_kr, daemon=True)
        timer.start()
    code, txt, raw = chat()
    rec["open_code"], rec["reply"], rec["open_s"] = code, txt, round(time.time() - t0, 1)
    retried = False
    if code != 200:
        rec["first_error"] = raw[:200]
        # a fault cycle is allowed one retry (the broker must recover by itself)
        if fault in ("broker-restart", "kill-runner"):
            time.sleep(5)
            wait_broker(300)          # broker back (after its own restart/reconcile) and the rig at home
            t1 = time.time()
            code2, txt2, raw2 = chat()
            rec["retry_code"], rec["retry_reply"], rec["retry_s"] = code2, txt2, round(time.time() - t1, 1)
            code, txt, raw = code2, txt2, raw2
            retried = True
    rec["retried"] = retried
    ok = code == 200 and "42" in (txt or "")
    rec["chat_ok"] = ok
    if fault == "kill-exo" and ok:
        ssh_kill(S1, "exo")
        time.sleep(25)
        st = status()
        rec["after_kill_state"] = st.get("state")
        rec["after_kill_up"] = st.get("deepseek", {}).get("up")
    t2 = time.time()
    rcode, rraw = call("POST", "/window/release", {}, timeout=900)
    rec["release_code"], rec["release_s"] = rcode, round(time.time() - t2, 1)
    time.sleep(2)
    st = status()
    rec["state_end"] = st.get("state")
    rec["qwen_up"] = qwen_ok()
    rec["mode"] = st.get("mode")
    healthy_home = st.get("state") == "home" and rec["qwen_up"] and not st.get("deepseek", {}).get("up")
    if fault == "kill-exo" and ok:
        healthy_home = healthy_home and rec.get("after_kill_state") == "home" and not rec.get("after_kill_up")
    rec["ok"] = bool(ok and healthy_home and rcode == 200)
    rec["total_s"] = round(time.time() - t0, 1)
    with open(out, "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(json.dumps(rec), flush=True)
    return rec["ok"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cycles", type=int, default=10)
    ap.add_argument("--faults", default="")
    ap.add_argument("--out", default=os.path.join(HOME, ".hermes", "dsv-mode", "soak.jsonl"))
    ap.add_argument("--sleep", type=float, default=5.0)
    args = ap.parse_args()
    faults = [f.strip() for f in args.faults.split(",") if f.strip()]
    results = []
    for i in range(1, args.cycles + 1):
        fault = faults[i - 1] if i - 1 < len(faults) else ""
        ok = run_cycle(i, fault, args.out)
        results.append(ok)
        time.sleep(args.sleep)
    print("SOAK DONE: %d/%d cycles ok" % (sum(results), len(results)), flush=True)
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
