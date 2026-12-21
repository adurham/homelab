#!/usr/bin/python3
"""dsv-broker -- residency broker for the two Mac Studio lanes (M0, 2026-12-21).

HOME = the two Qwen4 lanes (mlx-vlm servers on :52600, Studio 1 LAN + Studio 2).
A DeepSeek window is opened on request (a lease), closed by itself (idle watcher /
cap that `dsv-mode on` arms) or by an explicit release: `dsv-mode off` hands the
Studios back to Qwen4 and proves both lanes generate.

Endpoints (HTTP on DSV_BROKER_HOST:DSV_BROKER_PORT, default 0.0.0.0:52420):
  GET  /status              JSON: home, deepseek up, qwen lane up, mode.json, window
  POST /window/open         {"idle_min": 60, "max_hours": 8}  opens a DeepSeek window
                            (blocking: 4-15 min; returns when the lane answers)
  POST /window/release      closes the window now (dsv-mode off -> Qwen4 home)
  POST /v1/chat/completions proxy to the DeepSeek endpoint while the window is open;
                            HTTP 503 {"error": "deepseek_window_closed"} otherwise (or,
                            with DSV_BROKER_AUTO_OPEN=1, opens a window then proxies)
  GET  /v1/models           same policy as chat completions

Aux tasks (background_review, memory_extraction) are pinned to the hosted
deepseek-v4.1-flash while a DeepSeek window is open or swapping, and reverted to
the local Qwen4 lane (aux_pin.py --revert) whenever the lane is home.

Env: DSV_BROKER_HOST, DSV_BROKER_PORT, DSV_DEEPSEEK_URL, DSV_QWEN1_URL,
DSV_BROKER_AUTO_OPEN (0), DSV_BROKER_IDLE_MIN (60), DSV_BROKER_MAX_HOURS (8),
DSV_MODE_BIN (~/.hermes/bin/dsv-mode), DSV_AUX_PIN (~/.hermes/scripts/dsv41/aux_pin.py).
"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HOME = os.path.expanduser("~")
BIND = os.environ.get("DSV_BROKER_HOST", "0.0.0.0")  # noqa: S104  # LAN/tailnet broker like the lane APIs (no auth)
PORT = int(os.environ.get("DSV_BROKER_PORT", "52420"))
DS_URL = os.environ.get("DSV_DEEPSEEK_URL", "http://192.168.86.77:52415")
QWEN1_URL = os.environ.get("DSV_QWEN1_URL", "http://192.168.86.77:52600")
MODE_JSON = os.path.join(HOME, ".hermes", "dsv-mode", "mode.json")
DSV_MODE = os.environ.get("DSV_MODE_BIN", os.path.join(HOME, ".hermes", "bin", "dsv-mode"))
AUX_PIN = os.environ.get("DSV_AUX_PIN", os.path.join(HOME, ".hermes", "scripts", "dsv41", "aux_pin.py"))
CONFIG = os.path.join(HOME, ".hermes", "config.yaml")
AUTO_OPEN = os.environ.get("DSV_BROKER_AUTO_OPEN", "0") == "1"
DEFAULT_IDLE_MIN = int(os.environ.get("DSV_BROKER_IDLE_MIN", "60"))
DEFAULT_MAX_HOURS = int(os.environ.get("DSV_BROKER_MAX_HOURS", "8"))
SWAP_TIMEOUT = int(os.environ.get("DSV_BROKER_SWAP_TIMEOUT", "1800"))

LOCK = threading.Lock()           # serialises open/release/auto-open
LOG_LOCK = threading.Lock()
WINDOW: dict = {}                 # last window: opened_at, idle_min, max_hours, reason, how


def log(msg: str) -> None:
    line = "%s [dsv-broker] %s\n" % (time.strftime("%F %T"), msg)
    with LOG_LOCK:
        sys.stderr.write(line)
        sys.stderr.flush()


def probe(url: str, timeout: float = 4.0) -> bool:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/v1/models", timeout=timeout) as r:  # noqa: S310
            return r.status == 200
    except Exception:
        return False


def exo_state() -> dict | None:
    """GET the exo cluster /state (None when the API is not answering)."""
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
    return {
        "home": "qwen",
        "state": mj.get("mode", "unknown"),
        "since": mj.get("since"),
        "deepseek": {"url": DS_URL, "up": deepseek_resident(), "exo_api": exo_state() is not None},
        "qwen": {"studio1_up": probe(QWEN1_URL)},
        "window": WINDOW or None,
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
            for nxt in lines[i + 1 :]:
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
    """Pin aux tasks to the hosted deepseek while a window is open/swapping, else revert to Qwen4."""
    if aux_pinned_hosted() == hosted:
        return
    try:
        r = run(["/usr/bin/python3", AUX_PIN] + ([] if hosted else ["--revert"]), timeout=60)
        log("aux_pin -> hosted=%s rc=%d %s" % (hosted, r.returncode, (r.stdout or r.stderr).strip()[:160]))
    except Exception as e:  # noqa: BLE001 - never break the broker on an aux pin miss
        log("aux_pin failed: %r" % (e,))


def open_window(idle_min: int, max_hours: int, reason: str, how: str) -> dict:
    with LOCK:
        if deepseek_resident():
            return {"ok": True, "state": "deepseek", "already": True}
        pin_aux(True)                      # before Qwen4 is paused: a paused lane silently fails aux work
        t0 = time.time()
        try:
            r = run([DSV_MODE, "on", "--idle", str(idle_min), "--max-hours", str(max_hours)], timeout=SWAP_TIMEOUT)
            rc = r.returncode
        except subprocess.TimeoutExpired:
            rc, r = 124, None
        took = round(time.time() - t0, 1)
        up = deepseek_resident()
        if rc == 0 and up:
            WINDOW.clear()
            WINDOW.update({"opened_at": time.strftime("%F %T"), "idle_min": idle_min, "max_hours": max_hours,
                           "reason": reason, "how": how, "took_s": took})
            log("window open (%s, %.0fs): idle %s min, cap %s h" % (reason, took, idle_min, max_hours))
            return {"ok": True, "state": "deepseek", "took_s": took}
        log("window open FAILED rc=%s up=%s: %s" % (rc, up, (r.stderr or "")[-300:] if r else "timeout"))
        # a failed open must end at home: dsv-mode on restores Qwen4 on its own failure paths; make sure
        if not probe(QWEN1_URL):
            try:
                run([DSV_MODE, "off"], timeout=SWAP_TIMEOUT)
            except Exception as e:  # noqa: BLE001
                log("cleanup off raised: %r" % (e,))
        pin_aux(mode_json().get("mode") == "deepseek")
        return {"ok": False, "state": mode_json().get("mode", "unknown"), "rc": rc,
                "detail": ((r.stderr or "")[-400:] if r else "timeout")}


def release_window() -> dict:
    with LOCK:
        if not deepseek_resident() and mode_json().get("mode") != "deepseek":
            pin_aux(False)
            return {"ok": True, "state": "qwen", "already": True}
        t0 = time.time()
        try:
            r = run([DSV_MODE, "off"], timeout=SWAP_TIMEOUT)
            rc = r.returncode
        except subprocess.TimeoutExpired:
            rc = 124
        took = round(time.time() - t0, 1)
        if probe(QWEN1_URL) and not deepseek_resident():
            WINDOW.clear()
            pin_aux(False)
            log("window released (%.0fs): Qwen4 home" % took)
            return {"ok": True, "state": "qwen", "took_s": took}
        return {"ok": False, "state": mode_json().get("mode", "unknown"), "rc": rc}


def reconciler() -> None:
    """Keep the aux pin in step with the lane even when the window closes itself (idle watcher / cap / rig)."""
    while True:
        time.sleep(15)
        try:
            st = snapshot()
            want_hosted = bool(st["deepseek"]["up"] or st["state"] in ("deepseek", "switching"))
            if aux_pinned_hosted() != want_hosted:
                pin_aux(want_hosted)
        except Exception as e:  # noqa: BLE001
            log("reconciler: %r" % (e,))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - base-class signature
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

    # ---- routes -----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/status":
            return self._json(200, snapshot())
        if path.startswith("/v1/") or path == "/health":
            return self._proxy("GET")
        return self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        raw = self._body()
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
            res = release_window()
            return self._json(200 if res.get("ok") else 502, res)
        if path.startswith("/v1/"):
            return self._proxy("POST", raw)
        return self._json(404, {"error": "not_found"})

    # ---- DeepSeek proxy ---------------------------------------------------
    def _proxy(self, method: str, body: bytes | None = None) -> None:
        # "DeepSeek up" = a RESIDENT instance. The idle-warm exo API answers 200 on /v1/models with zero instances;
        # probing /v1/models there made the broker proxy into exo's JIT loader (no admissible placement -> 503).
        if not deepseek_resident():
            if method == "POST" and AUTO_OPEN and not LOCK.locked():
                res = open_window(DEFAULT_IDLE_MIN, DEFAULT_MAX_HOURS, "auto-open", "auto")
                if not res.get("ok"):
                    return self._json(503, {"error": {"message": "deepseek_open_failed", "type": "broker", "detail": res}},
                                      {"Retry-After": "30"})
            else:
                return self._json(503, {"error": {
                    "message": "deepseek_window_closed",
                    "type": "broker",
                    "hint": "POST /window/open to lease a DeepSeek window; home is Qwen4",
                }}, {"Retry-After": "30"})
        u = urlsplit(DS_URL)
        hdrs = {k: v for k, v in self.headers.items()
                if k.lower() in ("content-type", "accept", "authorization", "user-agent")}
        if body is not None:
            hdrs["Content-Length"] = str(len(body))
        conn = http.client.HTTPConnection(u.hostname or "192.168.86.77", u.port or 80, timeout=1800)
        try:
            conn.request(method, self.path, body=body, headers=hdrs)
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
            else:                                   # SSE / streamed: chunked passthrough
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


def main() -> None:
    threading.Thread(target=reconciler, daemon=True).start()
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    log("listening on %s:%d (home=Qwen4; DS=%s; auto_open=%s)" % (BIND, PORT, DS_URL, AUTO_OPEN))
    srv.serve_forever()


if __name__ == "__main__":
    main()
