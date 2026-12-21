#!/usr/bin/env python3
"""R2b: what does per-layer expert-miss handling cost INSIDE MLX, on top of the SSD time R2 measured?  Runs on a Studio.

A synthetic DSv4.1-shaped decode pass (40 layers, hidden 5120, 384 experts, top-6, expert FFN 2304 split in half per TP rank, 4-bit affine)
with an expert slot pool of S slots per layer-set. Four modes on the SAME kernels:

  lazy    no host sync at all (what the all-resident lane does): the floor
  sync    after each layer's router the indices are pulled to the host (graph break) and mapped to slots; no misses
  miss    sync + the real miss schedule: for each missing expert one uncached SSD read (random 16 KiB-aligned offset in the old lane's
          shards), staged, copied into MLX arrays and scattered into the pool slots, layer by layer, before the expert matmuls run
  missov  like miss, but the reads of layer l's misses are issued by a background thread one layer EARLY (perfect prediction), to bound
          what overlap could give (SSD time hidden behind the previous layer's GPU work)

  r2b_bench.py --schedule schedule_f0.59.npz --dir <shards dir> [--passes 60] [--modes lazy,sync,miss,missov] [--expert-mib 9.4]

Each mode prints one JSON line: pass ms (mean/p95), ms per token (tokens per pass from the schedule), and the CPU-side split of the miss path.
The attention/dense part of a layer is a chain of quantized matmuls sized to ~2 ms/layer of GPU time (the lane's 30.4 ms/token over 40 layers
at ~3 tokens per pass); the expert FFN and gather_qmm calls are real shapes.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import fcntl
import glob
import json
import mmap
import os
import time

import mlx.core as mx
import numpy as np

D, F, E, TOPK, GS, BITS, L = 5120, 2304, 384, 6, 64, 4, 40
FH = F // 2
F_NOCACHE = getattr(fcntl, "F_NOCACHE", 48)

# per-expert arrays (TP-half): name -> (shape without the slot axis, dtype)
SPEC = {
    "gw": ((FH, D // 8), mx.uint32), "gs": ((FH, D // GS), mx.bfloat16), "gb": ((FH, D // GS), mx.bfloat16),
    "uw": ((FH, D // 8), mx.uint32), "us": ((FH, D // GS), mx.bfloat16), "ub": ((FH, D // GS), mx.bfloat16),
    "dw": ((D, FH // 8), mx.uint32), "ds": ((D, FH // GS), mx.bfloat16), "db": ((D, FH // GS), mx.bfloat16),
}
NP = {mx.uint32: np.uint32, mx.bfloat16: np.uint16}


def nbytes(shape, dt):
    return int(np.prod(shape)) * (4 if dt == mx.uint32 else 2)


EXPERT_BYTES = sum(nbytes(s, d) for s, d in SPEC.values())
OFFS, o = {}, 0
for k, (s, d) in SPEC.items():
    OFFS[k] = o
    o += nbytes(s, d)


def make_pool(S):
    return {k: mx.zeros((S,) + s, dtype=d) for k, (s, d) in SPEC.items()}


def qmm_filler(x, ws):
    for w, s, b in ws:
        x = mx.quantized_matmul(x, w, s, b, transpose=True, group_size=GS, bits=BITS) * 0.01 + x
    return x


def experts(x, slots, pool):
    xe = mx.expand_dims(x, (-2, -3))  # [B,1,1,1,D]
    kw = dict(rhs_indices=slots, transpose=True, group_size=GS, bits=BITS)
    g = mx.gather_qmm(xe, pool["gw"], pool["gs"], pool["gb"], **kw)
    u = mx.gather_qmm(xe, pool["uw"], pool["us"], pool["ub"], **kw)
    h = g * mx.sigmoid(g) * u
    d = mx.gather_qmm(h, pool["dw"], pool["ds"], pool["db"], **kw)  # [B,1,k,1,D]
    return d.sum(axis=2).squeeze(2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--schedule", required=True)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--passes", type=int, default=60)
    ap.add_argument("--slots", type=int, default=226)
    ap.add_argument("--modes", default="lazy,sync,miss,missov")
    ap.add_argument("--filler", type=int, default=40, help="dense quantized matmuls per layer")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--start-conv", type=int, default=1)
    ap.add_argument("--seed", type=int, default=3)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    S = a.slots
    z = np.load(a.schedule)
    miss, tok, conv = z["miss"], z["tok"], z["conv"]
    idx = np.nonzero(conv >= a.start_conv)[0][: a.passes]
    files = sorted(glob.glob(os.path.join(os.path.expanduser(a.dir), "*.safetensors")))
    fds, sizes = [], []
    for p in files:
        fd = os.open(p, os.O_RDONLY)
        fcntl.fcntl(fd, F_NOCACHE, 1)
        fds.append(fd)
        sizes.append(os.fstat(fd).st_size)
    rng = np.random.default_rng(a.seed)
    prob = np.array(sizes, dtype=np.float64) / np.sum(sizes)
    B = (EXPERT_BYTES + 16383) // 16384 * 16384
    MAXN = 24
    stage = [mmap.mmap(-1, MAXN * B), mmap.mmap(-1, MAXN * B)]  # two staging areas (current layer / prefetched layer)
    ex = cf.ThreadPoolExecutor(max_workers=a.workers)
    pools = [make_pool(S) for _ in range(3)]
    mx.eval([v for p in pools for v in p.values()])
    fw = [(mx.zeros((D, D // 8), dtype=mx.uint32), mx.ones((D, D // GS), dtype=mx.bfloat16), mx.zeros((D, D // GS), dtype=mx.bfloat16)) for _ in range(4)]
    gate_w = (mx.random.normal((D, E)) * 0.02).astype(mx.bfloat16)
    mx.eval(fw[0], gate_w)

    def read_task(area, i, fi, off):  # one uncached read of one expert into slice i of a staging area
        mv = memoryview(stage[area])[i * B:(i + 1) * B]
        os.preadv(fds[fi], [mv], off)

    def issue(area, n):
        futs = []
        for i in range(n):
            fi = int(rng.choice(len(fds), p=prob))
            off = int(rng.integers(0, max(sizes[fi] - B, 1)) // 16384 * 16384)
            futs.append(ex.submit(read_task, area, i, fi, off))
        return futs

    def stage_to_pool(area, n, pool):
        t0 = time.perf_counter()
        base = np.frombuffer(stage[area], dtype=np.uint8, count=n * B).reshape(n, B)
        tslots = mx.array(rng.choice(S, size=n, replace=False).astype(np.int32))
        for k, (s, d) in SPEC.items():
            raw = np.ascontiguousarray(base[:, OFFS[k]:OFFS[k] + nbytes(s, d)]).view(NP[d]).reshape((n,) + s)
            arr = mx.array(raw)
            if d == mx.bfloat16:
                arr = arr.view(mx.bfloat16)
            pool[k][tslots] = arr
        return time.perf_counter() - t0

    results = []
    for mode in a.modes.split(","):
        pass_ms, tok_l, t_io, t_stage, t_total_miss = [], [], 0.0, 0.0, 0
        pend = None
        for pi, q in enumerate(list(idx)):
            x = mx.random.normal((3, 1, D)).astype(mx.bfloat16)
            t0 = time.perf_counter()
            for l in range(L):
                pool = pools[l % 3]
                x = qmm_filler(x, [fw[(l + j) % 4] for j in range(a.filler)])
                logits = (x @ gate_w).astype(mx.float32)
                inds = mx.argpartition(-logits, kth=TOPK - 1, axis=-1)[..., :TOPK]  # [3,1,6]
                if mode == "lazy":
                    slots = (inds % S).astype(mx.uint32)
                else:
                    mx.eval(inds)
                    ind_np = np.array(inds)
                    slots_np = (ind_np % S).astype(np.uint32)
                    n = min(int(miss[q, l]), MAXN) if mode in ("miss", "missov") else 0
                    if n:
                        t1 = time.perf_counter()
                        if mode == "missov" and pend is not None and pend[0] == (pi, l):
                            area, futs = 1, pend[1]      # reads for this layer were issued one layer ago
                        else:
                            area, futs = 0, issue(0, n)
                        for f in futs:
                            f.result()
                        t_io += time.perf_counter() - t1
                        t_stage += stage_to_pool(area, n, pool)
                        t_total_miss += n
                    pend = None
                    if mode == "missov" and l + 1 < L:  # perfect prediction: the next layer's reads start now, behind this layer's GPU work
                        nn_ = min(int(miss[q, l + 1]), MAXN)
                        if nn_:
                            pend = ((pi, l + 1), issue(1, nn_))
                    slots = mx.array(slots_np)
                x = x + experts(x, slots, pool)
                if mode == "lazy":
                    mx.async_eval(x)  # pipelined like the real decode loop: layer l+1 is built while layer l runs
            mx.eval(x)
            pass_ms.append((time.perf_counter() - t0) * 1e3)
            tok_l.append(float(tok[q]))
        pm = np.array(pass_ms[3:])  # drop warmup
        tk = np.array(tok_l[3:])
        res = {"mode": mode, "slots": S, "passes": len(pm), "pass_ms_mean": round(float(pm.mean()), 1), "pass_ms_p95": round(float(np.percentile(pm, 95)), 1),
               "ms_per_token": round(float(pm.sum() / tk.sum()), 2), "tok_s": round(float(tk.sum() / pm.sum() * 1000), 1),
               "io_wait_ms_per_pass": round(t_io * 1e3 / max(len(pass_ms), 1), 1), "stage_scatter_ms_per_pass": round(t_stage * 1e3 / max(len(pass_ms), 1), 1),
               "misses_per_pass": round(t_total_miss / max(len(pass_ms), 1), 1), "ts": time.strftime("%H:%M:%S")}
        print(json.dumps(res), flush=True)
        results.append(res)
    if a.out:
        with open(os.path.expanduser(a.out), "a") as fh:
            for r in results:
                fh.write(json.dumps(r) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
