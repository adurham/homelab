#!/usr/bin/env python3
"""GPU load generator for the R1 contention ("flip") test. Runs on ONE Studio, in the exo venv.

Stands in for a Qwen4 prefill burst on that node: a steady stream of medium bf16 matmuls (a few ms
each, like prefill kernels) with two in flight so the GPU never idles. Memory use is ~0.2 GB.
Stops itself after --seconds, or on SIGTERM.
"""
import argparse
import signal
import time

import mlx.core as mx

ap = argparse.ArgumentParser()
ap.add_argument("--seconds", type=float, default=300)
ap.add_argument("--n", type=int, default=4096, help="matmul size (4096 -> ~137 GFLOP, a few ms)")
ap.add_argument("--inflight", type=int, default=2)
a = ap.parse_args()

stop = [False]
signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__(0, True))
x = mx.random.normal((a.n, a.n)).astype(mx.bfloat16)
y = mx.random.normal((a.n, a.n)).astype(mx.bfloat16)
mx.eval(x, y)
t_end, pending, ops = time.time() + a.seconds, [], 0
t0 = time.time()
while time.time() < t_end and not stop[0]:
    z = x @ y
    mx.async_eval(z)
    pending.append(z)
    ops += 1
    if len(pending) > a.inflight:
        mx.eval(pending.pop(0))
for z in pending:
    mx.eval(z)
dt = time.time() - t0
print(f"burner done: {ops} matmuls of {a.n}^3 in {dt:.1f}s = {ops * 2 * a.n ** 3 / dt / 1e12:.1f} TFLOP/s", flush=True)
