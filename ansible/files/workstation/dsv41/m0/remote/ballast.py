#!/usr/bin/env python3
"""Start the memory ballast (a stand-in for a Qwen4 lane's footprint) as a detached process.   ballast.py GIB

The holder must not be killed by the cluster launcher: its graceful shutdown helper SIGTERMs every process whose command line matches `[p]ython.*exo`, and this
script lives under exo-r1-traces and runs from the exo venv. So the holder is written to ~/llm/ballast.py and started with the Qwen4 lane's own interpreter
(~/llm/current/bin/python): neither path contains `exo`. The holder prints one line to ~/exo-r1-traces/ballast.out when the memory is held, then sleeps until SIGTERM.
"""
import os
import subprocess
import sys

HOLD = '''#!/usr/bin/env python3
import signal
import sys
import time

import mlx.core as mx

gib = float(sys.argv[1])
chunk = 1 << 30  # 1 GiB per array
held = []
n = int(gib)
for _ in range(n):
    a = mx.ones((chunk // 2,), dtype=mx.float16)
    mx.eval(a)
    held.append(a)
rest = int((gib - n) * (1 << 30)) // 2
if rest > 0:
    a = mx.ones((rest,), dtype=mx.float16)
    mx.eval(a)
    held.append(a)
print(f"BALLAST {gib} GiB held, active {mx.get_active_memory() / 2**30:.1f} GiB", flush=True)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    time.sleep(30)
'''

home = os.path.expanduser("~")
script = f"{home}/llm/ballast.py"
with open(script, "w") as f:
    f.write(HOLD)
out = open(f"{home}/exo-r1-traces/ballast.out", "w")
subprocess.Popen(
    [f"{home}/llm/current/bin/python", script, sys.argv[1]],
    stdout=out,
    stderr=out,
    stdin=subprocess.DEVNULL,
    start_new_session=True,
    cwd=home,
)
