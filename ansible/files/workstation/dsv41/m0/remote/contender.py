#!/usr/bin/env python3
"""GPU load generators that imitate the Qwen4 lane, for the 1214 contention test. Runs on ONE Studio, in the exo venv. Stops itself after --seconds or on SIGTERM.

  --profile decode    a Qwen4 decode stream: a dependent chain of bandwidth-bound matvecs over ~84 MB bf16 matrices (bigger than the system-level cache,
                      so every pass streams from DRAM), a few small ops between them, one mx.eval per step like a token. Defaults mimic Qwen4-35B-A3B-oQ8e
                      at ~52 tok/s: ~3.3 GB read per step, one step every --period-ms 18.9 (the rest of the period the GPU idles, as a real server's does
                      between kernels). Resident memory is only ~0.7 GB because the same matrices are re-read --passes times per step.
  --profile prefill   a Qwen4 prefill: back-to-back mid-size bf16 GEMMs (2048x4096x4096, ~34 GFLOP, a few ms each, one in flight), run in bursts of
                      --on-s seconds separated by --off-s idle seconds (a 2K-token chunk is ~1 s, a 10K prompt ~5 s).
  --profile burner    the R1 worst case, kept for comparison: continuous 4096^3 GEMMs, two in flight, never idle.

Prints one summary line at the end (steps or GEMMs done, achieved step time / TFLOP/s / GB/s) so the load can be checked against its target.
"""
import argparse
import signal
import time

import mlx.core as mx

ap = argparse.ArgumentParser()
ap.add_argument("--profile", choices=("decode", "prefill", "burner"), required=True)
ap.add_argument("--seconds", type=float, default=120)
ap.add_argument("--period-ms", type=float, default=18.9, help="decode: one step per period (idle gap fills the rest)")
ap.add_argument("--mats", type=int, default=8, help="decode: number of resident matrices")
ap.add_argument("--passes", type=int, default=5, help="decode: reads of each matrix per step (8 x 84 MB x 5 = 3.4 GB)")
ap.add_argument("--rows", type=int, default=4096)
ap.add_argument("--cols", type=int, default=10240)
ap.add_argument("--on-s", type=float, default=5.0)
ap.add_argument("--off-s", type=float, default=5.0)
a = ap.parse_args()

stop = [False]
signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__(0, True))
signal.signal(signal.SIGINT, lambda *_: stop.__setitem__(0, True))
t_end = time.time() + a.seconds


def decode():
    mats = [mx.random.normal((a.rows, a.cols)).astype(mx.bfloat16) for _ in range(a.mats)]
    h0 = mx.random.normal((a.cols,)).astype(mx.bfloat16)
    mx.eval(*mats, h0)
    reps = -(-a.cols // a.rows)                 # y [rows] is tiled back up to [cols] so the chain stays dependent
    steps, busy = 0, 0.0
    period = a.period_ms / 1000.0
    t_start = time.time()
    next_t = time.perf_counter()
    while time.time() < t_end and not stop[0]:
        t0 = time.perf_counter()
        h = h0
        for _ in range(a.passes):
            for w in mats:
                y = w @ h
                h = mx.tile(y, reps)[: a.cols] * 0.5 + h0 * 0.5
        mx.eval(h)
        busy += time.perf_counter() - t0
        steps += 1
        if period > 0:
            # deadline scheduling: sleep the bulk of the gap, spin the last ~2 ms (timer sleeps overshoot by several ms on macOS)
            next_t += period
            gap = next_t - time.perf_counter()
            if gap > 0.004:
                time.sleep(gap - 0.003)
            while time.perf_counter() < next_t:
                pass
            if time.perf_counter() - next_t > 0.1:      # fell far behind: resynchronise instead of bursting to catch up
                next_t = time.perf_counter()
    wall = time.time() - t_start
    gb = steps * a.mats * a.passes * a.rows * a.cols * 2 / 1e9
    print(f"contender decode done: {steps} steps in {wall:.1f}s, GPU-busy {busy / max(steps, 1) * 1000:.1f} ms/step "
          f"({100 * busy / wall:.0f}% of the time), period {wall / max(steps, 1) * 1000:.1f} ms/step, {gb / wall:.0f} GB/s average read", flush=True)


def prefill():
    x = mx.random.normal((2048, 4096)).astype(mx.bfloat16)
    y = mx.random.normal((4096, 4096)).astype(mx.bfloat16)
    mx.eval(x, y)
    ops, on_time = 0, 0.0
    t_start = time.time()
    while time.time() < t_end and not stop[0]:
        t_burst = time.time() + a.on_s
        tb = time.perf_counter()
        while time.time() < min(t_burst, t_end) and not stop[0]:
            mx.eval(x @ y)
            ops += 1
        on_time += time.perf_counter() - tb
        end_idle = min(time.time() + a.off_s, t_end)
        while time.time() < end_idle and not stop[0]:
            time.sleep(0.05)
    wall = time.time() - t_start
    print(f"contender prefill done: {ops} GEMMs in {wall:.1f}s ({on_time:.1f}s busy), {ops * 2 * 2048 * 4096 * 4096 / max(on_time, 1e-9) / 1e12:.1f} TFLOP/s while busy", flush=True)


def burner():
    n = 4096
    x = mx.random.normal((n, n)).astype(mx.bfloat16)
    y = mx.random.normal((n, n)).astype(mx.bfloat16)
    mx.eval(x, y)
    pending, ops = [], 0
    t0 = time.time()
    while time.time() < t_end and not stop[0]:
        z = x @ y
        mx.async_eval(z)
        pending.append(z)
        ops += 1
        if len(pending) > 2:
            mx.eval(pending.pop(0))
    for z in pending:
        mx.eval(z)
    dt = time.time() - t0
    print(f"contender burner done: {ops} GEMMs in {dt:.1f}s = {ops * 2 * n ** 3 / dt / 1e12:.1f} TFLOP/s", flush=True)


{"decode": decode, "prefill": prefill, "burner": burner}[a.profile]()
