#!/usr/bin/env python3
"""TCP request/response probe between the two Studios (diagnostic). Mimics the JACCL side channel: tiny messages, one TCP connection.
  server:  tcp_pingpong.py server <port>
  client:  tcp_pingpong.py client <host> <port> [n=300]
Prints connect time and round-trip stats (ms), including the worst stalls."""
import socket
import statistics
import struct
import sys
import time


def recvn(s, n):
    buf = b""
    while len(buf) < n:
        c = s.recv(n - len(buf))
        if not c:
            raise ConnectionError("peer closed")
        buf += c
    return buf


if sys.argv[1] == "server":
    ls = socket.socket()
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind(("0.0.0.0", int(sys.argv[2])))  # noqa: S104  # LAN test peer
    ls.listen(1)
    ls.settimeout(90)
    c, a = ls.accept()
    c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    print("accepted from", a, flush=True)
    try:
        while True:
            c.sendall(recvn(c, 8))
    except ConnectionError:
        print("client done", flush=True)
else:
    host, port = sys.argv[2], int(sys.argv[3])
    n = int(sys.argv[4]) if len(sys.argv) > 4 else 300
    t0 = time.time()
    try:
        s = socket.create_connection((host, port), timeout=20)
    except Exception as e:  # noqa: BLE001
        print(f"CONNECT FAILED after {time.time() - t0:.1f}s: {e!r}")
        sys.exit(1)
    print(f"connect {1000 * (time.time() - t0):.1f} ms", flush=True)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    s.settimeout(30)
    rt = []
    for i in range(n):
        t = time.perf_counter()
        s.sendall(struct.pack("<Q", i))
        recvn(s, 8)
        rt.append(1000 * (time.perf_counter() - t))
    s.close()
    rt_sorted = sorted(rt)
    print(f"{n} round trips: median {statistics.median(rt):.1f} ms, p90 {rt_sorted[int(0.9 * n)]:.1f}, p99 {rt_sorted[int(0.99 * n)]:.1f}, "
          f"max {rt_sorted[-1]:.1f} ms; >200 ms: {sum(1 for x in rt if x > 200)}; >1000 ms: {sum(1 for x in rt if x > 1000)}")
