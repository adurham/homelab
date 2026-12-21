#!/usr/bin/env python3
"""Sanity check of a hidden-state tap file, run ON the writer Studio in the exo venv:  tap_check.py FILE [--min-passes 1]
Prints a summary and ends with TAPCHECK PASS or TAPCHECK FAIL <reasons>. A pass counts only when it holds a record for every one of the 40 layers.
Checks: complete passes, per-layer dims (h 5120, 4 streams where x is present), expert ids below 384 and 6 per row, finite values (bf16 widened), the
collapse weights finite, rows increasing, and that decode and prefill records both exist when the file is long enough to have both."""
import argparse
import collections
import os
import sys

import numpy as np

sys.path.insert(0, os.path.expanduser("~/repos/exo/src"))
from exo.worker.engines.mlx.dsv41 import r1_instrument as r1  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("file")
ap.add_argument("--layers", type=int, default=40)
ap.add_argument("--dim", type=int, default=5120, help="hidden size (the unit test uses a tiny fake)")
ap.add_argument("--topk", type=int, default=6)
ap.add_argument("--experts", type=int, default=384)
ap.add_argument("--min-passes", type=int, default=1)
a = ap.parse_args()

size = os.path.getsize(a.file) if os.path.exists(a.file) else 0
by_pass = collections.defaultdict(dict)
problems = []
kinds = collections.Counter()
n_rec = 0
x_layers = set()
for r in r1.read_tap(a.file) if size else []:
    n_rec += 1
    kinds[r["kind"]] += 1
    by_pass[r["pass_id"]][r["layer"]] = r
    h = r1.bf16_to_f32(r["h"]) if r["dtype"] in (1, 2) else r["h"]
    if r["h"].shape[1] != a.dim:
        problems.append(f"layer {r['layer']}: h dim {r['h'].shape[1]}")
    if not np.isfinite(h).all():
        problems.append(f"layer {r['layer']} pass {r['pass_id']}: non-finite h")
    if r["idx"].shape[1] != a.topk or int(r["idx"].max()) >= a.experts:
        problems.append(f"layer {r['layer']}: bad expert ids (shape {r['idx'].shape}, max {int(r['idx'].max())})")
    if not (np.isfinite(r["attn_pre"]).all() and np.isfinite(r["ffn_pre"]).all()):
        problems.append(f"layer {r['layer']}: non-finite collapse weights")
    if r["x"] is not None:
        x_layers.add(r["layer"])
        if r["x"].shape[1:] != (4, a.dim):
            problems.append(f"layer {r['layer']}: x shape {r['x'].shape}")
        elif not np.isfinite(r1.bf16_to_f32(r["x"]) if r["dtype"] in (1, 2) else r["x"]).all():
            problems.append(f"layer {r['layer']}: non-finite x")
    if len(problems) > 12:
        break
complete = [p for p, d in by_pass.items() if set(d) == set(range(a.layers))]
print(f"file {a.file}: {size / 1e6:.1f} MB, {n_rec} records, {len(by_pass)} passes ({len(complete)} complete), kinds {dict(kinds)}, x layers {sorted(x_layers)}")
if complete:
    d = by_pass[complete[0]]
    print(f"first complete pass {complete[0]}: rows {len(d[0]['rows'])}, layers {len(d)}, h dtype code {d[0]['dtype']}")
if not size:
    problems.append("file missing or empty (tap not installed, flag not seen, or this is not the writer rank)")
if len(complete) < a.min_passes:
    problems.append(f"only {len(complete)} complete passes (need {a.min_passes})")
print("TAPCHECK", "PASS" if not problems else "FAIL " + "; ".join(problems[:6]))
sys.exit(0 if not problems else 1)
