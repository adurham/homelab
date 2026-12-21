#!/usr/bin/env python3
"""R2: replay the real expert-miss schedule against the SSD, layer-serially, with uncached direct reads. Runs on a Studio.

  r2_replay.py --schedule schedule_f0.59.npz --dir ~/.exo/models/<model dir with *.safetensors> --read-mib 8.0 [--split 1] [--passes 400]
               [--start-conv 1] [--layer-ms auto|N] [--label X] [--out results.jsonl] [--max-seconds 150] [--seed 1]

For every decode pass and every layer with misses, the layer's missing experts are read in parallel (one worker per expert, each expert
`--read-mib` MiB at a random 16 KiB-aligned offset in a random shard, `--split` parallel sub-reads per expert) and the pass waits for all of
them before the next layer starts (a miss is discovered only when that layer's router runs). Between layers it sleeps the layer's modelled
compute time (--layer-ms auto = 30.4 ms/token * tokens-per-pass / 40) so the SSD sees the real duty cycle. Reads bypass the page cache
(F_NOCACHE). Nothing is written except one JSON line of results.

Reports per decode token: blocking IO ms (mean, p50, p95 over passes), effective GB/s while blocked, and the modelled decode tok/s at the
measured compute (33.6 ms/token at 100K, 30.4 pooled) plus the 3.3 ms hook.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import fcntl
import glob
import json
import mmap
import os
import threading
import time

import numpy as np

F_NOCACHE = getattr(fcntl, "F_NOCACHE", 48)
tls = threading.local()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--schedule", required=True)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--read-mib", type=float, required=True)
    ap.add_argument("--split", type=int, default=1)
    ap.add_argument("--passes", type=int, default=400)
    ap.add_argument("--start-conv", type=int, default=1)
    ap.add_argument("--layer-ms", default="auto")
    ap.add_argument("--label", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--max-seconds", type=float, default=150.0)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--workers", type=int, default=24)
    ap.add_argument("--stopfile", default="")
    a = ap.parse_args()

    z = np.load(a.schedule)
    miss, tok, conv = z["miss"], z["tok"], z["conv"]
    idx = np.nonzero(conv >= a.start_conv)[0][: a.passes]
    L = miss.shape[1]
    files = sorted(glob.glob(os.path.join(os.path.expanduser(a.dir), "*.safetensors")))
    fds = []
    sizes = []
    for p in files:
        fd = os.open(p, os.O_RDONLY)
        fcntl.fcntl(fd, F_NOCACHE, 1)
        fds.append(fd)
        sizes.append(os.fstat(fd).st_size)
    sizes_np = np.array(sizes, dtype=np.float64)
    prob = sizes_np / sizes_np.sum()
    rng = np.random.default_rng(a.seed)
    sub_bytes = int(a.read_mib * 1024 * 1024) // a.split // 16384 * 16384
    use_preadv = hasattr(os, "preadv")

    def read_one(fi: int, off: int) -> int:
        buf = getattr(tls, "buf", None)
        if buf is None:
            tls.buf = buf = mmap.mmap(-1, sub_bytes)
            tls.mv = memoryview(buf)
        if use_preadv:
            return os.preadv(fds[fi], [tls.mv[:sub_bytes]], off)
        return len(os.pread(fds[fi], sub_bytes, off))

    ex = cf.ThreadPoolExecutor(max_workers=a.workers)
    io_ms = []
    toks = []
    nbytes = 0
    blocked_s = 0.0
    nlayers_io = 0
    t_start = time.perf_counter()
    done_passes = 0
    for q in idx:
        if a.stopfile and os.path.exists(a.stopfile):
            break
        if time.perf_counter() - t_start > a.max_seconds:
            break
        pass_io = 0.0
        gap = (30.4 * float(tok[q]) / L) if a.layer_ms == "auto" else float(a.layer_ms)
        for l in range(L):
            n = int(miss[q, l])
            if n:
                futs = []
                for _ in range(n):
                    fi = int(rng.choice(len(fds), p=prob))
                    off = int(rng.integers(0, max(int(sizes[fi]) - a.split * sub_bytes, 1)) // 16384 * 16384)
                    for s in range(a.split):
                        futs.append(ex.submit(read_one, fi, off + s * sub_bytes))
                t0 = time.perf_counter()
                for f in futs:
                    f.result()
                dt = time.perf_counter() - t0
                pass_io += dt * 1e3
                blocked_s += dt
                nbytes += n * a.split * sub_bytes
                nlayers_io += 1
            if gap > 0:
                time.sleep(gap / 1000.0)
        io_ms.append(pass_io)
        toks.append(float(tok[q]))
        done_passes += 1
    wall = time.perf_counter() - t_start
    io = np.array(io_ms)
    tk = np.array(toks)
    per_tok = io / np.maximum(tk, 1e-9)
    mean_io_per_tok = float(io.sum() / max(tk.sum(), 1e-9))
    res = {
        "label": a.label, "schedule": os.path.basename(a.schedule), "read_mib": a.read_mib, "split": a.split, "passes": done_passes,
        "preadv": use_preadv, "wall_s": round(wall, 1), "tokens": round(float(tk.sum()), 1),
        "io_ms_per_token_mean": round(mean_io_per_tok, 2),
        "io_ms_per_token_p50": round(float(np.percentile(per_tok, 50)), 2) if len(per_tok) else None,
        "io_ms_per_token_p95": round(float(np.percentile(per_tok, 95)), 2) if len(per_tok) else None,
        "gbps_effective": round(nbytes / max(blocked_s, 1e-9) / 1e9, 2),
        "layers_with_io": nlayers_io, "gib_read": round(nbytes / 2**30, 1), "ts": time.strftime("%H:%M:%S"),
    }
    for name, comp in (("tps_at_100k", 33.6), ("tps_pooled", 30.4)):
        res[name] = round(1000.0 / (comp + 3.3 + mean_io_per_tok), 1)
        res[name + "_p95"] = round(1000.0 / (comp + 3.3 + (float(np.percentile(per_tok, 95)) if len(per_tok) else 0.0)), 1)
    line = json.dumps(res)
    print(line, flush=True)
    if a.out:
        with open(os.path.expanduser(a.out), "a") as fh:
            fh.write(line + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
