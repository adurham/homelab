#!/usr/bin/env python3
"""Query the TP-Link ES208G (192.168.86.15, Omada Easy Smart, FW 1.0.7) over its HTTPS UI: log in once, read the live port table, log out.

Credentials come from 1Password at call time via `op read` (item "TP-Link ES208G", vault Personal) -- never stored on disk, never printed. Run it where
`op` is signed in (the MacBook); the workstation's op bridge is often down.

Usage:
    python3 query_es208g.py              # port table: link / speed / duplex
    python3 query_es208g.py --info       # plus model, firmware, MAC (one more request)
    python3 query_es208g.py --raw        # plus the raw /portCur.xml reply
    python3 query_es208g.py --selftest   # offline checks of the encoder and the parser (no network, no 1Password)

Not query_tplink.py: the ES208G is a different UI generation (HTTPS only, HTML fragments, no *Rpm.htm pages). The three things that cost an afternoon
(details in README.md, "TP-Link ES208G"):
  * The login body must be encoded the way a BROWSER encodes a form: `*` stays literal. Python's urlencode/quote send it as %2A, the switch answers "wrong
    user name or password" (errType 1) and counts a failure; five failures lock the page. A password containing `*` therefore fails from every script that
    uses urllib.parse.urlencode while working fine in a browser. A successful login resets the counter.
  * It is a tiny embedded box: every request needs a fresh connection (a reused keep-alive socket is closed without a reply) and after ~5 connections in a
    burst it refuses new ones (ECONNREFUSED) until its TIME_WAIT slots drain (~2 min). A run here uses 4 connections (5 with --info), spaced out.
  * Its certificate is self-signed with no IP SAN: the SHA-256 fingerprint is pinned (ES_CERT_SHA256 overrides it after a reset/firmware change).
"""
import hashlib
import http.client
import os
import re
import ssl
import subprocess
import sys
import time

HOST = os.environ.get("ES_HOST", "192.168.86.15")
OP_VAULT = os.environ.get("ES_OP_VAULT", "Personal")
OP_ITEM = os.environ.get("ES_OP_ITEM", "TP-Link ES208G")
PIN = os.environ.get("ES_CERT_SHA256", "147c594de9e19590526d78348a373464d03c9d828f8750aceb2a84fe09414837")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
GAP = 2           # seconds between connections
SPEED = {0: "auto", 1: "10M", 2: "100M", 3: "1000M"}      # speed_info in sys_portsetting.html
DUPLEX = {0: "Half", 1: "Full", 2: "Auto"}                 # duplex_info in the same page


def form_encode(pairs):
    """application/x-www-form-urlencoded exactly as a browser serializes it (WHATWG): A-Za-z0-9 * - . _ stay literal, space is +, the rest %XX.
    urllib.parse.urlencode differs on two characters: it escapes `*` and leaves `~` alone."""
    def enc(s):
        out = []
        for b in s.encode("utf-8"):
            c = chr(b)
            if b < 128 and (c.isalnum() or c in "*-._"):
                out.append(c)
            elif c == " ":
                out.append("+")
            else:
                out.append("%%%02X" % b)
        return "".join(out)
    return "&".join("%s=%s" % (enc(k), enc(v)) for k, v in pairs)


def parse_port_cur(text):
    """/portCur.xml is `link,..,&speed,..,&duplex,..,&flow,..,&` with one entry per port; speed/duplex are only meaningful while the link is up."""
    parts = [p for p in text.strip().split("&")]
    cols = [[int(x) for x in p.split(",") if x.strip() != ""] for p in parts[:4]]
    if len(cols) < 3 or not cols[0] or len({len(c) for c in cols[:3]}) != 1:
        raise ValueError("unexpected portCur.xml: %r" % text[:120])
    rows = []
    for i, up in enumerate(cols[0]):
        rows.append({"port": i + 1, "up": bool(up), "speed": SPEED.get(cols[1][i], "?") if up else "-", "duplex": DUPLEX.get(cols[2][i], "?") if up else "-"})
    return rows


def selftest():
    ok = form_encode([("a", "x*y~z !-._"), ("b", "é")]) == "a=x*y%7Ez+%21-._&b=%C3%A9"
    rows = parse_port_cur("1,0,1,1,0,0,0,1,&3,1,3,3,1,1,1,3,&1,0,1,1,0,0,0,1,&0,0,0,0,0,0,0,0,&")
    ok = ok and [r["port"] for r in rows if r["up"]] == [1, 3, 4, 8] and rows[0]["speed"] == "1000M" and rows[1]["speed"] == "-" and rows[0]["duplex"] == "Full"
    print("selftest", "OK" if ok else "FAILED")
    return 0 if ok else 1


class Switch:
    def __init__(self, host):
        self.host = host
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE   # self-signed device certificate: authenticated by the SHA-256 pin in request() instead of a CA chain
        self.cookies = {}

    def request(self, method, path, body=None, extra=None):
        conn = http.client.HTTPSConnection(self.host, 443, context=self.ctx, timeout=25)
        try:
            conn.connect()
            der = conn.sock.getpeercert(True) if conn.sock else None
            seen = hashlib.sha256(der or b"").hexdigest()
            if not der or seen != PIN:
                raise SystemExit("certificate fingerprint %s is not the pinned one (set ES_CERT_SHA256 if the switch was reset or upgraded)" % seen)
            h = {"User-Agent": UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9", "Connection": "close", "Referer": "https://%s/" % self.host}
            if self.cookies:
                h["Cookie"] = "; ".join("%s=%s" % kv for kv in self.cookies.items())
            if extra:
                h.update(extra)
            conn.request(method, path, body=body, headers=h)
            r = conn.getresponse()
            data = r.read().decode("utf-8", "replace")
            for k, v in r.getheaders():
                if k.lower() == "set-cookie":
                    nv = v.split(";", 1)[0]
                    if "=" in nv:
                        self.cookies[nv.split("=", 1)[0]] = nv.split("=", 1)[1]
            return r, data
        finally:
            conn.close()

    def get(self, path, tries=3, pause=70):
        """GET with a wait-and-retry when the switch has run out of connection slots (never used for the login POST)."""
        for i in range(tries):
            try:
                return self.request("GET", path)
            except (ConnectionRefusedError, ConnectionResetError, TimeoutError, http.client.RemoteDisconnected) as e:
                print("  %s: %s -- waiting %d s for the switch's connection slots (%d/%d)" % (path, type(e).__name__, pause, i + 1, tries), file=sys.stderr)
                time.sleep(pause)
        raise SystemExit("giving up on %s" % path)


def counters(html):
    a = re.search(r"var attempt\s*=\s*(\d+)", html)
    w = re.search(r"var waitTime\s*=\s*(\d+)", html)
    e = re.findall(r'errType\s*=\s*"([^"]*)"', html)
    return (int(a.group(1)) if a else None, int(w.group(1)) if w else None, e[-1] if e else None)


def op_read(field):
    r = subprocess.run(["op", "read", "op://%s/%s/%s" % (OP_VAULT, OP_ITEM, field)], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise SystemExit("1Password lookup failed for %s/%s (is `op` signed in on this machine?)" % (OP_ITEM, field))
    return r.stdout.rstrip("\r\n")


def logout(sw):
    q = "; ".join("%s=%s" % kv for kv in sw.cookies.items()) + "; HttpOnly"      # what the page's own Logout() sends
    try:
        sw.request("GET", "/logout.cgi?" + q.replace(" ", "%20"))
    except Exception as e:  # noqa: BLE001
        print("logout request failed (the session times out by itself): %s" % e, file=sys.stderr)


def main(argv):
    if "--selftest" in argv:
        return selftest()
    want_info, want_raw = "--info" in argv, "--raw" in argv
    sw = Switch(HOST)
    r, page = sw.get("/")
    attempt, wait, _ = counters(page)
    if "displayPassword" not in page:
        print("%s did not show the login form (HTTP %s): not logging in" % (HOST, r.status), file=sys.stderr)
        return 3
    if attempt is None or attempt >= 3 or (wait or 0) > 0:
        print("login page shows attempt=%s waitTime=%s: too close to the lockout, not trying" % (attempt, wait), file=sys.stderr)
        return 2
    user, pw = op_read("username"), op_read("password")
    body = form_encode([("username", user), ("password", pw), ("logon", "Login")]).encode("ascii")
    del pw
    time.sleep(GAP)
    r, reply = sw.request("POST", "/logon.cgi", body=body, extra={"Content-Type": "application/x-www-form-urlencoded", "Origin": "https://%s" % HOST})
    if "displayPassword" in reply:
        a2, _, e2 = counters(reply)
        print("login REJECTED (failure counter now %s, errType %s)" % (a2, e2), file=sys.stderr)
        return 1
    try:
        time.sleep(GAP)
        r, xml = sw.get("/portCur.xml")
        if not re.match(r"^[0-9,&\s]+$", xml):
            print("session not accepted for /portCur.xml (HTTP %s, %d bytes)" % (r.status, len(xml)), file=sys.stderr)
            return 4
        info = {}
        if want_info:
            time.sleep(GAP)
            _, html = sw.get("/sys_SystemInfoRpm.html")
            info = dict(re.findall(r'(\w+):\["([^"]*)"\]', html))
    finally:
        logout(sw)
    rows = parse_port_cur(xml)
    print("ES208G %s%s" % (HOST, ("  FW %s  %s  MAC %s" % (info.get("firmwareStr"), info.get("hardwareStr"), info.get("macStr"))) if info else ""))
    print("port  link  speed  duplex")
    for p in rows:
        print("%4d  %-4s  %-5s  %s" % (p["port"], "up" if p["up"] else "down", p["speed"], p["duplex"]))
    slow = [p["port"] for p in rows if p["up"] and p["speed"] != "1000M"]
    print("%d of %d ports up; below 1000M: %s" % (sum(p["up"] for p in rows), len(rows), slow or "none"))
    if want_raw:
        print("portCur.xml:", xml.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
