#!/usr/bin/env python3
"""Does a SPAWNED CHILD of this process get TCP access to the Thunderbolt subnet? (runs on a Studio)
  tb_spawn_test.py <host> <port>
Parent spawns a child with multiprocessing 'spawn' (what exo does for its runners); the child connects and does 20 request/response
round trips. Prints one line: OK with the median RTT, or the error. Exit code 0 on OK."""
import multiprocessing as mp
import socket
import statistics
import struct
import sys
import time


def child(host, port, q):
    try:
        t0 = time.perf_counter()
        s = socket.create_connection((host, port), timeout=10)
        conn_ms = 1000 * (time.perf_counter() - t0)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.settimeout(10)
        rts = []
        for i in range(20):
            t = time.perf_counter()
            s.sendall(struct.pack("<Q", i))
            got = b""
            while len(got) < 8:
                c = s.recv(8 - len(got))
                if not c:
                    raise ConnectionError("closed")
                got += c
            rts.append(1000 * (time.perf_counter() - t))
        q.put(f"OK connect {conn_ms:.1f} ms, median rtt {statistics.median(rts):.2f} ms, max {max(rts):.1f} ms")
    except Exception as e:  # noqa: BLE001
        q.put(f"FAIL {e!r}")


if __name__ == "__main__":
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    p = ctx.Process(target=child, args=(sys.argv[1], int(sys.argv[2]), q))
    p.start()
    res = q.get(timeout=40)
    p.join(5)
    print(res, flush=True)
    sys.exit(0 if res.startswith("OK") else 1)
