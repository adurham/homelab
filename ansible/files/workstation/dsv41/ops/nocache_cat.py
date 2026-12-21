#!/usr/bin/env python3
"""nocache_cat.py FILE [MB_PER_S=80] -- write FILE to stdout in 8 MiB chunks without touching the page cache (F_NOCACHE) and at a capped rate.

For moving a big file off a Mac that is serving a lane (wired memory ~107 of 128 GB): a plain `cat` of 48 GB cycles the whole unified buffer cache and can push the runner's heap into the compressor.
The sha256 of exactly the bytes sent goes to stderr as `sha256 <hex> <bytes>`; the receiver hashes what it got and the two must match.
"""
import fcntl
import hashlib
import os
import sys
import time

path = sys.argv[1]
rate = (float(sys.argv[2]) if len(sys.argv) > 2 else 80.0) * 1e6
fd = os.open(path, os.O_RDONLY)
try:
    fcntl.fcntl(fd, fcntl.F_NOCACHE, 1)
except (OSError, AttributeError) as e:
    print("F_NOCACHE not set: %r" % (e,), file=sys.stderr)
h = hashlib.sha256()
n = 0
t0 = time.monotonic()
out = sys.stdout.buffer
while True:
    b = os.read(fd, 8 << 20)
    if not b:
        break
    h.update(b)
    out.write(b)
    n += len(b)
    ahead = n / rate - (time.monotonic() - t0)
    if ahead > 0:
        time.sleep(ahead)
out.flush()
print("sha256 %s %d" % (h.hexdigest(), n), file=sys.stderr)
