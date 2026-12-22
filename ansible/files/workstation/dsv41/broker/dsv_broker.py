#!/usr/bin/python3
"""dsv-broker v2 -- residency broker for the two Mac Studio lanes (2026-12-21).

HOME = the two Qwen4 lanes (exo single-node or the mlx-vlm fork on :52600, Studio 1 LAN + Studio 2).
A DeepSeek window is opened on request, closed when idle (broker's own idle timer:
no request for idle_min minutes, never before min-dwell), at the cap, or by an
explicit release: `dsv-mode off` hands the Studios back to Qwen4.

v2 (after Fable consult #2, 2026-12-21):
  * AUTH: every route needs `Authorization: Bearer <DSV_BROKER_TOKEN_FILE>` (default
    ~/.hermes/dsv-mode/broker.token). Missing/empty token file = refuse to start.
  * AUTO-OPEN only for POST /v1/chat/completions whose JSON `model` names DeepSeek
    (exact DSV_DEEPSEEK_MODEL or contains "deepseek"); /v1/models, /health and other
    models never open a window.
  * SINGLE-FLIGHT state machine home | opening | open | releasing: concurrent
    requests join the open in progress; release drains in-flight requests first;
    requests during a release get 503 Retry-After.
  * RECONCILE from the cluster: startup and the monitor thread adopt a resident
    instance as an open window and heal a stale `deepseek/switching` mode.json back
    to home, so no window state has to be persisted.
  * FAIL-HOME: any failed open or release restores Qwen4 (dsv-mode off; if the lanes
    still do not answer, a cold studio-llm.sh start on both Studios).
  * Events: one JSONL line per transition in ~/.hermes/dsv-mode/broker_events.jsonl.

Endpoints (http://DSV_BROKER_HOST:DSV_BROKER_PORT, default 0.0.0.0:52420):
  GET  /status              JSON: state, since, deepseek, qwen, window, auto_open
  POST /window/open         {"idle_min": 60, "max_hours": 8}  opens a window (blocking)
  POST /window/release      closes the window now (drain, then dsv-mode off)
  POST /v1/chat/completions proxy to DeepSeek while open (auto-opens for a DeepSeek model)
  GET  /v1/models           proxy while open; 503 otherwise

Aux tasks (background_review, memory_extraction) are pinned to the hosted
deepseek-v4.1-flash while a DeepSeek window is open or swapping, and reverted to
the local Qwen4 lane (aux_pin.py --revert) whenever the lane is home.
"""
from __future__ import annotations

import hmac
import http.client
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HOME = os.path.expanduser("~")
BIND = os.environ.get("DSV_BROKER_HOST", "0.0.0.0")  # noqa: S104 - LAN broker, bearer-token gated
PORT = int(os.environ.get("DSV_BROKER_PORT", "52420"))
DS_URL = os.environ.get("DSV_DEEPSEEK_URL", "http://192.168.86.77:52415")
DS_MODEL = os.environ.get("DSV_DEEPSEEK_MODEL", "LibertAIDAI/DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw")
QWEN1_URL = os.environ.get("DSV_QWEN1_URL", "http://192.168.86.77:52600")   # single master API of the 2-node exo Qwen4 cluster
QWEN_EXPECTED_INSTANCES = int(os.environ.get("DSV_QWEN_EXPECTED_INSTANCES", "2"))
STATE_DIR = os.path.join(HOME, ".hermes", "dsv-mode")
MODE_JSON = os.path.join(STATE_DIR, "mode.json")
EVENTS = os.path.join(STATE_DIR, "broker_events.jsonl")
TOKEN_FILE = os.environ.get("DSV_BROKER_TOKEN_FILE", os.path.join(STATE_DIR, "broker.token"))
DSV_MODE = os.environ.get("DSV_MODE_BIN", os.path.join(HOME, ".hermes", "bin", "dsv-mode"))
AUX_PIN = os.environ.get("DSV_AUX_PIN", os.path.join(HOME, ".hermes", "scripts", "dsv41", "aux_pin.py"))
CONFIG = os.path.join(HOME, ".hermes", "config.yaml")
S1_SSH = os.environ.get("DSV_S1_SSH", os.path.join(HOME, ".hermes", "bin", "s1"))
S2_SSH = os.environ.get("DSV_S2_SSH", "macstudio-m4-2")
AUTO_OPEN = os.environ.get("DSV_BROKER_AUTO_OPEN", "0") == "1"
DEFAULT_IDLE_MIN = int(os.environ.get("DSV_BROKER_IDLE_MIN", "60"))
DEFAULT_MAX_HOURS = int(os.environ.get("DSV_BROKER_MAX_HOURS", "8"))
SWAP_TIMEOUT = int(os.environ.get("DSV_BROKER_SWAP_TIMEOUT", "2400"))
DRAIN_TIMEOUT = int(os.environ.get("DSV_BROKER_DRAIN_TIMEOUT_S", "600"))
MIN_DWELL_S = int(os.environ.get("DSV_BROKER_MIN_DWELL_S", "300"))

COND = threading.Condition()
STATE = "home"                    # home | opening | open | releasing
STATE_SINCE = time.time()
HEALING = False                   # a reconcile `dsv-mode off` is running: an open must wait for it
INFLIGHT = 0                      # proxied requests in flight
LAST_ACTIVITY = time.time()
OPENED_AT = 0.0
WINDOW: dict = {}
LOG_LOCK = threading.Lock()
TOKEN = ""


def log(msg: str) -> None:
    line = "%s [dsv-broker] %s\n" % (time.strftime("%F %T"), msg)
    with LOG_LOCK:
        sys.stderr.write(line)
        sys.stderr.flush()


def event(kind: str, **fields: object) -> None:
    rec = {"ts": time.strftime("%FT%T"), "event": kind, "state": STATE, **fields}
    try:
        with LOG_LOCK, open(EVENTS, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    log("event %s %s" % (kind, json.dumps(fields)[:300]))


def probe(url: str, timeout: float = 4.0) -> bool:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/v1/models", timeout=timeout) as r:  # noqa: S310
            return r.status == 200
    except Exception:
        return False


def _runner_ready(status: object) -> bool:
    return isinstance(status, dict) and any(k in status for k in ("RunnerReady", "RunnerRunning"))


def _instance_body(inst: object) -> dict | None:
    if not isinstance(inst, dict):
        return None
    for key in ("MlxRingInstance", "MlxJacclInstance"):
        if isinstance(inst.get(key), dict):
            return inst[key]
    if isinstance(inst.get("shardAssignments"), dict):
        return inst
    return None


def _instance_nodes(body: dict) -> set:
    node_map = (body.get("shardAssignments") or {}).get("nodeToRunner")
    return set(node_map.keys()) if isinstance(node_map, dict) and node_map else set()


def exo_home_ready(state: object, min_instances: int = QWEN_EXPECTED_INSTANCES) -> bool:
    """True iff the exo /state holds MIN_INSTANCES (default 2) ready instances of the home model on distinct nodes.

    The home lane is ONE 2-node exo cluster behind the Studio 1 master API: readiness means at least 2 instances whose
    runners are all Ready/Running, placed on >=2 distinct nodes (nodeToRunner keys; fallback instance ids when absent).
    """
    if not isinstance(state, dict):
        return False
    instances = state.get("instances")
    runners = state.get("runners")
    if not isinstance(instances, dict) or not isinstance(runners, dict):
        return False
    ready = 0
    ready_nodes: set = set()
    for iid, inst in instances.items():
        body = _instance_body(inst)
        if not isinstance(body, dict):
            continue
        assignments = body.get("shardAssignments") or {}
        runner_ids = list((assignments.get("runnerToShard") or {}).keys())
        if runner_ids and all(_runner_ready(runners.get(r)) for r in runner_ids):
            ready += 1
            ready_nodes |= (_instance_nodes(body) or {"inst:%s" % iid})
    return ready >= min_instances and len(ready_nodes) >= min_instances


def qwen_lane_up(base_url: str = QWEN1_URL, timeout: float = 4.0) -> bool:
    """True iff the Qwen4 home cluster (:52600 on the Studio 1 master API) is serving.

    /v1/models answers on both backends. The exo backend answers it before the model is loaded, so when /state exists
    require the cluster shape: at least 2 ready instances on 2 distinct nodes (the worker Studio 2 has no API of its
    own, --no-api). The fork lane has no /state endpoint and its /v1/models 200 remains the health signal.
    """
    if not probe(base_url, timeout):
        return False
    try:
        with urllib.request.urlopen(base_url.rstrip("/") + "/state", timeout=timeout) as r:  # noqa: S310
            if r.status != 200:
                return True
            state = json.loads(r.read())
    except Exception:
        return True  # no /state endpoint (fork) or unreadable: keep the /v1/models answer
    return exo_home_ready(state)


def exo_state() -> dict | None:
    try:
        with urllib.request.urlopen(DS_URL.rstrip("/") + "/state", timeout=4) as r:  # noqa: S310
            if r.status != 200:
                return None
            return json.loads(r.read())
    except Exception:
        return None


def deepseek_resident() -> bool:
    """True iff the exo cluster has a resident instance (the API alone may be idle-warm)."""
    st = exo_state()
    return bool(st and st.get("instances"))


def mode_json() -> dict:
    try:
        with open(MODE_JSON) as f:
            return json.load(f)
    except Exception:
        return {}


def snapshot() -> dict:
    mj = mode_json()
    with COND:
        st, since, win, inflight = STATE, STATE_SINCE, dict(WINDOW), INFLIGHT
    return {
        "home": "qwen",
        "state": st,
        "since": time.strftime("%F %T", time.localtime(since)),
        "mode": mj.get("mode", "unknown"),
        "deepseek": {"url": DS_URL, "up": deepseek_resident(), "exo_api": exo_state() is not None},
        "qwen": {"studio1_up": qwen_lane_up(), "master_api": QWEN1_URL, "expected_instances": QWEN_EXPECTED_INSTANCES},
        "window": win or None,
        "inflight": inflight,
        "healing": HEALING,
        "auto_open": AUTO_OPEN,
    }


def aux_pinned_hosted() -> bool:
    """True when background_review is pinned to the hosted deepseek (ollama-cloud-team)."""
    try:
        lines = open(CONFIG).read().splitlines()
    except OSError:
        return False
    for i, line in enumerate(lines):
        if line.strip() == "background_review:" and line.startswith("  ") and not line.startswith("    "):
            indent = len(line) - len(line.lstrip())
            block = []
            for nxt in lines[i + 1:]:
                if not nxt.strip():
                    continue
                if len(nxt) - len(nxt.lstrip()) <= indent:
                    break
                block.append(nxt)
            return any("provider: ollama-cloud-team" in b for b in block)
    return False


def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    log("run: " + " ".join(cmd))
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def pin_aux(hosted: bool) -> None:
    if aux_pinned_hosted() == hosted:
        return
    try:
        r = run(["/usr/bin/python3", AUX_PIN] + ([] if hosted else ["--revert"]), timeout=60)
        log("aux_pin -> hosted=%s rc=%d %s" % (hosted, r.returncode, (r.stdout or r.stderr).strip()[:160]))
    except Exception as e:  # noqa: BLE001
        log("aux_pin failed: %r" % (e,))


def home_fallback() -> bool:
    """Fail-home: make sure Qwen4 answers. dsv-mode off first; if the lanes still do not answer, cold-start them."""
    try:
        run([DSV_MODE, "off"], timeout=SWAP_TIMEOUT)
    except Exception as e:  # noqa: BLE001
        log("home_fallback off raised: %r" % (e,))
    if qwen_lane_up():
        return True
    log("home_fallback: Qwen4 lane 1 still down after dsv-mode off -> cold studio-llm.sh start on both Studios")
    for host in (S1_SSH, S2_SSH):
        cmd = ([host] if os.path.basename(host) in ("s1", "s2") else ["ssh", host]) + \
              ["nohup bash ~/bin/studio-llm.sh >> ~/Library/Logs/studio-llm.cron.log 2>&1 < /dev/null &"]
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=40)
        except Exception as e:  # noqa: BLE001
            log("home_fallback start via %s raised: %r" % (host, e))
    deadline = time.time() + 300
    while time.time() < deadline:
        if qwen_lane_up():
            log("home_fallback: Qwen4 is back after a cold start")
            return True
        time.sleep(5)
    log("home_fallback: Qwen4 lane 1 STILL down after a cold start attempt")
    return False


def _wait_state_not(want: str, timeout: float) -> str:
    """COND held by caller: wait until STATE != want (or timeout). Returns STATE."""
    end = time.time() + timeout
    while STATE == want and time.time() < end:
        COND.wait(1.0)
    return STATE


def open_window(idle_min: int, max_hours: int, reason: str, how: str) -> dict:
    """Single-flight open: a concurrent caller joins the open in progress."""
    global STATE, STATE_SINCE, OPENED_AT, LAST_ACTIVITY, WINDOW
    with COND:
        while HEALING:
            COND.wait(2.0)
        if STATE == "opening":
            _wait_state_not("opening", SWAP_TIMEOUT + 60)
        if STATE == "releasing":
            _wait_state_not("releasing", SWAP_TIMEOUT)
            if STATE == "open":
                return {"ok": True, "state": "deepseek", "already": True}
        if STATE == "open" and deepseek_resident():
            return {"ok": True, "state": "deepseek", "already": True}
        STATE, STATE_SINCE = "opening", time.time()
        COND.notify_all()
    pin_aux(True)                      # before Qwen4 is paused: a paused lane silently fails aux work
    t0 = time.time()
    rc = 124
    detail = "timeout"
    try:
        r = run([DSV_MODE, "on", "--idle", str(idle_min), "--max-hours", str(max_hours)], timeout=SWAP_TIMEOUT)
        rc, detail = r.returncode, ((r.stderr or "")[-400:])
    except subprocess.TimeoutExpired:
        pass
    except Exception as e:  # noqa: BLE001
        detail = repr(e)
    took = round(time.time() - t0, 1)
    up = deepseek_resident()
    if rc == 0 and up:
        with COND:
            STATE, STATE_SINCE = "open", time.time()
            OPENED_AT = LAST_ACTIVITY = time.time()
            WINDOW = {"opened_at": time.strftime("%F %T"), "idle_min": idle_min, "max_hours": max_hours,
                      "reason": reason, "how": how, "took_s": took}
            COND.notify_all()
        event("open", reason=reason, how=how, took_s=took, idle_min=idle_min, max_hours=max_hours)
        return {"ok": True, "state": "deepseek", "took_s": took}
    event("open_failed", reason=reason, how=how, rc=rc, detail=detail[-200:])
    ok_home = home_fallback()
    with COND:
        STATE, STATE_SINCE = "home", time.time()
        WINDOW = {}
        COND.notify_all()
    pin_aux(False)
    return {"ok": False, "state": mode_json().get("mode", "unknown"), "rc": rc, "detail": detail,
            "home_restored": ok_home}


def release_window(reason: str = "explicit") -> dict:
    """Single-flight release: drain in-flight proxy requests first, then dsv-mode off."""
    global STATE, STATE_SINCE, WINDOW
    with COND:
        if STATE == "opening":
            _wait_state_not("opening", SWAP_TIMEOUT + 60)
        if STATE == "releasing":
            _wait_state_not("releasing", DRAIN_TIMEOUT + SWAP_TIMEOUT)
            return {"ok": STATE == "home", "state": STATE, "already": True}
        if STATE == "home" and not deepseek_resident() and mode_json().get("mode") != "deepseek":
            pin_aux(False)
            return {"ok": True, "state": "qwen", "already": True}
        STATE, STATE_SINCE = "releasing", time.time()
        COND.notify_all()
        end = time.time() + DRAIN_TIMEOUT
        while INFLIGHT > 0 and time.time() < end:
            COND.wait(1.0)
        if INFLIGHT > 0:
            event("release_drain_timeout", reason=reason, inflight=INFLIGHT)
    t0 = time.time()
    rc = 124
    try:
        r = run([DSV_MODE, "off"], timeout=SWAP_TIMEOUT)
        rc = r.returncode
    except subprocess.TimeoutExpired:
        pass
    except Exception as e:  # noqa: BLE001
        rc = 1
        log("release off raised: %r" % (e,))
    took = round(time.time() - t0, 1)
    res = deepseek_resident()
    qwen_ok = qwen_lane_up()
    if res:
        with COND:
            STATE, STATE_SINCE = "open", time.time()
            COND.notify_all()
        event("release_failed", reason=reason, took_s=took, rc=rc)
        return {"ok": False, "state": "deepseek", "rc": rc, "took_s": took}
    if not qwen_ok:
        qwen_ok = home_fallback()
    with COND:
        STATE, STATE_SINCE = "home", time.time()
        WINDOW = {}
        COND.notify_all()
    pin_aux(False)
    event("release", reason=reason, took_s=took, home=qwen_ok)
    if not qwen_ok:
        return {"ok": False, "state": "qwen_down", "rc": rc}
    return {"ok": True, "state": "qwen", "took_s": took}


def reconcile_once(first: bool = False) -> None:
    """Drive STATE from reality, keep aux pin in step, and enforce idle / cap when open."""
    global STATE, STATE_SINCE, OPENED_AT, WINDOW, HEALING
    res = deepseek_resident()
    mj = mode_json().get("mode")
    with COND:
        st = STATE
        if st == "home" and res:
            STATE, STATE_SINCE, OPENED_AT = "open", time.time(), time.time()
            WINDOW = {"opened_at": time.strftime("%F %T"), "idle_min": DEFAULT_IDLE_MIN,
                      "max_hours": DEFAULT_MAX_HOURS, "reason": "adopted", "how": "reconcile", "took_s": 0}
            COND.notify_all()
            event("startup_adopt" if first else "adopted", idle_min=DEFAULT_IDLE_MIN, max_hours=DEFAULT_MAX_HOURS)
        elif st == "open" and not res and mj not in ("switching",):
            STATE, STATE_SINCE, WINDOW = "home", time.time(), {}
            COND.notify_all()
            event("window_lost")
        busy = st in ("opening", "releasing")
    if not busy and not res and mj in ("deepseek", "switching"):
        # stale mode.json from a crashed/interrupted transition: heal it, but never while our own open/release runs
        with COND:
            HEALING = True
            COND.notify_all()
        log("reconcile: mode.json=%s without a resident instance -> restoring Qwen4" % mj)
        try:
            run([DSV_MODE, "off"], timeout=SWAP_TIMEOUT)
        except Exception as e:  # noqa: BLE001
            log("reconcile off raised: %r" % (e,))
        finally:
            with COND:
                HEALING = False
                COND.notify_all()
    want_hosted = bool(res or STATE in ("opening", "open") or mj in ("deepseek", "switching"))
    if aux_pinned_hosted() != want_hosted:
        pin_aux(want_hosted)
    with COND:
        why = ""
        if STATE == "open" and res and INFLIGHT == 0:
            now = time.time()
            idle_min = int(WINDOW.get("idle_min", DEFAULT_IDLE_MIN) or DEFAULT_IDLE_MIN)
            max_h = float(WINDOW.get("max_hours", DEFAULT_MAX_HOURS) or DEFAULT_MAX_HOURS)
            due_idle = (now - LAST_ACTIVITY) > idle_min * 60 and (now - OPENED_AT) >= MIN_DWELL_S
            due_cap = (now - OPENED_AT) > max_h * 3600
            why = "idle" if due_idle else ("cap" if due_cap else "")
    if why:
        log("auto-release (%s): idle %s min, cap %s h" % (why, WINDOW.get("idle_min"), WINDOW.get("max_hours")))
        threading.Thread(target=release_window, args=(why,), daemon=True).start()


def monitor() -> None:
    while True:
        time.sleep(10)
        try:
            reconcile_once()
        except Exception as e:  # noqa: BLE001
            log("monitor: %r" % (e,))


def is_deepseek_model(body: bytes | None) -> bool:
    if not body:
        return False
    try:
        obj = json.loads(body)
    except Exception:
        return False
    m = obj.get("model") if isinstance(obj, dict) else None
    return isinstance(m, str) and (m == DS_MODEL or "deepseek" in m.lower())


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        log("http %s %s" % (self.address_string(), format % args))

    def _json(self, code: int, obj: dict, extra: dict | None = None) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n > 0 else b""

    def _authed(self) -> bool:
        h = (self.headers.get("Authorization") or "").strip()
        if not h.lower().startswith("bearer "):
            return False
        return hmac.compare_digest(h[7:].strip().encode(), TOKEN.encode())

    def _deny(self) -> None:
        return self._json(401, {"error": {"message": "unauthorized", "type": "broker"}},
                          {"WWW-Authenticate": 'Bearer realm="dsv-broker"'})

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if not self._authed():
            return self._deny()
        if path == "/status":
            return self._json(200, snapshot())
        if path.startswith("/v1/"):
            return self._proxy("GET", b"", allow_open=False)
        return self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        raw = self._body()
        if not self._authed():
            return self._deny()
        if path == "/window/open":
            try:
                args = json.loads(raw or b"{}")
            except Exception:
                return self._json(400, {"error": "bad_json"})
            idle = int(args.get("idle_min", DEFAULT_IDLE_MIN))
            maxh = int(args.get("max_hours", DEFAULT_MAX_HOURS))
            res = open_window(idle, maxh, str(args.get("reason", "lease")), "explicit")
            return self._json(200 if res.get("ok") else 502, res)
        if path == "/window/release":
            res = release_window("explicit")
            return self._json(200 if res.get("ok") else 502, res)
        if path == "/v1/chat/completions":
            return self._proxy("POST", raw, allow_open=True)
        if path.startswith("/v1/"):
            return self._proxy("POST", raw, allow_open=False)
        return self._json(404, {"error": "not_found"})

    # ---- DeepSeek proxy ---------------------------------------------------
    def _proxy(self, method: str, body: bytes | None, allow_open: bool) -> None:
        global INFLIGHT, LAST_ACTIVITY
        open_ok = allow_open and is_deepseek_model(body)
        with COND:
            if STATE == "releasing":
                return self._json(503, {"error": {"message": "deepseek_window_releasing", "type": "broker"}},
                                  {"Retry-After": "30"})
            INFLIGHT += 1
            LAST_ACTIVITY = time.time()
            need_open = STATE != "open" or not deepseek_resident()
        try:
            if need_open:
                if open_ok and AUTO_OPEN:
                    res = open_window(DEFAULT_IDLE_MIN, DEFAULT_MAX_HOURS, "auto-open", "auto")
                    if not res.get("ok"):
                        return self._json(503, {"error": {"message": "deepseek_open_failed", "type": "broker",
                                                          "detail": res}}, {"Retry-After": "30"})
                else:
                    return self._json(503, {"error": {
                        "message": "deepseek_window_closed",
                        "type": "broker",
                        "hint": "POST /window/open to lease a DeepSeek window; home is Qwen4",
                    }}, {"Retry-After": "30"})
            u = urlsplit(DS_URL)
            hdrs = {k: v for k, v in self.headers.items()
                    if k.lower() in ("content-type", "accept", "user-agent")}
            if body is not None:
                hdrs["Content-Length"] = str(len(body))
            conn = http.client.HTTPConnection(u.hostname or "192.168.86.77", u.port or 80, timeout=1800)
            try:
                conn.request(method, self.path, body=body if body else None, headers=hdrs)
                r = conn.getresponse()
                self.send_response(r.status)
                ctype = r.getheader("Content-Type")
                clen = r.getheader("Content-Length")
                if ctype:
                    self.send_header("Content-Type", ctype)
                if clen is not None:
                    data = r.read()
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    while True:
                        chunk = r.read1(65536)
                        if not chunk:
                            break
                        self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except Exception as e:  # noqa: BLE001
                self._json(502, {"error": {"message": "deepseek_proxy_error", "type": "broker", "detail": repr(e)}})
            finally:
                conn.close()
        finally:
            with COND:
                INFLIGHT = max(0, INFLIGHT - 1)
                LAST_ACTIVITY = time.time()
                COND.notify_all()


def _load_token() -> str:
    try:
        with open(TOKEN_FILE) as f:
            tok = f.read().strip()
    except OSError:
        tok = ""
    return tok


def main() -> None:
    global TOKEN
    TOKEN = _load_token()
    if not TOKEN:
        log("FATAL: no bearer token in %s -- refusing to start (run install.sh to generate it)" % TOKEN_FILE)
        sys.exit(2)

    def startup() -> None:
        try:
            reconcile_once(first=True)
        except Exception as e:  # noqa: BLE001
            log("startup reconcile: %r" % (e,))
        monitor()

    threading.Thread(target=startup, daemon=True).start()
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    log("listening on %s:%d (home=Qwen4; DS=%s; auto_open=%s; state=%s)" % (BIND, PORT, DS_URL, AUTO_OPEN, STATE))
    srv.serve_forever()


if __name__ == "__main__":
    main()
