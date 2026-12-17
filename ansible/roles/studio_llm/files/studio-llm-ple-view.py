#!/usr/bin/env python3
"""The n-gram offload view of the Qwen4 checkpoint, and the (reversible) swap that makes the lane serve it.   Managed by Ansible (role studio_llm).

  studio-llm-ple-view.py build  --src MODEL_DIR --view VIEW_DIR [--cache-rows N]
  studio-llm-ple-view.py swap   --src MODEL_DIR --view VIEW_DIR
  studio-llm-ple-view.py unswap --src MODEL_DIR
  studio-llm-ple-view.py status --src MODEL_DIR --view VIEW_DIR

A VIEW is a directory of HARD LINKS to the checkpoint's shard files (no weights are copied: zero new disk) plus a config.json / model.safetensors.index.json without the
n-gram embedding tensors and a ple-store.json manifest; the fork's `ple_storage` loader (patch 14 adds the threaded pread gather) then reads those rows from SSD on demand
instead of holding the 21.5 GiB table in memory. `build` is idempotent and ends by writing `.view-ok` (so a half-built view is never trusted).

`swap` makes MODEL_DIR a symlink to the view (the original directory is renamed to MODEL_DIR.REAL, with every file still there): the server is started with
`--model MODEL_DIR` and clients name the model by that very string (the server is pinned to it), so the path must not change. `unswap` puts the original directory back.
Both refuse to run while a server has the model open (the caller stops the lane first) and are no-ops when already in the wanted state.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys


def real(p: str) -> str:
    return os.path.realpath(os.path.expanduser(p))


def build(src: str, view: str, cache_rows: int) -> int:
    src = real(src)
    if not os.path.isfile(f"{src}/model.safetensors.index.json"):
        print(f"FAIL: {src} has no model.safetensors.index.json (is it already a swapped view? run `unswap` first)")
        return 1
    if os.path.exists(f"{view}/.view-ok"):
        print(f"view {view} already built")
        return 0
    from mlx_vlm.models.qwen4_exp.ple_storage import prepare_external_ple_model

    if os.path.isdir(view):
        shutil.rmtree(view)  # a half-built view (no .view-ok) is never reused
    r = prepare_external_ple_model(src, view, cache_rows=cache_rows)
    print("prepared", r["external_ple_manifest"], len(r["linked_weight_files"]), "weight files linked")
    # make the view self-contained: hard-link the shard files that hold only n-gram tensors, point the manifest at '.'
    orig_index = json.load(open(f"{src}/model.safetensors.index.json"))["weight_map"]
    view_index = json.load(open(f"{view}/model.safetensors.index.json"))["weight_map"]
    linked = []
    for f in sorted(set(orig_index.values())):
        a, b = f"{src}/{f}", f"{view}/{f}"
        if os.path.exists(b):
            if os.stat(a).st_ino != os.stat(b).st_ino:
                print(f"FAIL {f} exists in the view but is not the original's inode")
                return 1
            continue
        os.link(a, b)
        linked.append(f)
    for name in ("ple-store.json", "config.json"):
        if not os.path.exists(f"{view}/{name}.orig"):
            shutil.copy2(f"{view}/{name}", f"{view}/{name}.orig")
    m = json.load(open(f"{view}/ple-store.json"))
    m["source_root"] = "."
    with open(f"{view}/ple-store.json.tmp", "w") as f:
        json.dump(m, f, indent=2)
        f.write("\n")
    os.replace(f"{view}/ple-store.json.tmp", f"{view}/ple-store.json")
    cfg = json.load(open(f"{view}/config.json"))
    cfg["text_config"]["ple_storage"]["cache_rows"] = cache_rows
    with open(f"{view}/config.json.tmp", "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(f"{view}/config.json.tmp", f"{view}/config.json")
    # everything the manifest and the index name is present in the view, with the original's size
    need = {s[t]["file"] for s in m["shards"] for t in ("weight", "scales", "biases")} | set(view_index.values())
    bad = [f for f in sorted(need) if not os.path.exists(f"{view}/{f}") or os.path.getsize(f"{view}/{f}") != os.path.getsize(f"{src}/{f}")]
    if bad:
        print(f"FAIL missing or different in the view: {bad}")
        return 1
    # the drafter, tokenizer and every other non-shard file the server reads from the model directory
    for name in sorted(os.listdir(src)):
        if name.endswith(".safetensors") or os.path.exists(f"{view}/{name}"):
            continue
        a = f"{src}/{name}"
        if os.path.isfile(a):
            os.link(a, f"{view}/{name}")
    with open(f"{view}/.view-ok", "w") as f:
        f.write(f"built from {src}; {len(need)} files verified by name and size; ple_storage={cfg['text_config'].get('ple_storage')}\n")
    print(f"OK view {view}: {len(linked)} more shard file(s) hard-linked {linked}; {len(need)} files verified")
    return 0


def open_by_server(path: str) -> bool:
    """True when a process other than this one has a file under ``path`` open (lsof +D can be slow; the shard files are what matter)."""
    p = subprocess.run([shutil.which("lsof") or "/usr/sbin/lsof", "-t", "+D", path], capture_output=True, text=True)
    pids = [x for x in p.stdout.split() if x and int(x) != os.getpid()]
    return bool(pids)


def swap(src: str, view: str) -> int:
    src = os.path.expanduser(src)
    view = real(view)
    if os.path.islink(src):
        print(f"{src} already points at {os.path.realpath(src)}")
        return 0 if os.path.realpath(src) == view else 1
    if not os.path.exists(f"{view}/.view-ok"):
        print(f"FAIL: {view} is not a finished view (no .view-ok)")
        return 1
    if open_by_server(src):
        print(f"FAIL: a process has {src} open; stop the lane first")
        return 1
    if os.path.exists(f"{src}.REAL"):
        print(f"FAIL: {src}.REAL exists already")
        return 1
    os.rename(src, f"{src}.REAL")
    os.symlink(view, src)
    print(f"{src} -> {view} (original kept as {src}.REAL)")
    return 0


def unswap(src: str) -> int:
    src = os.path.expanduser(src)
    if not os.path.islink(src):
        print(f"{src} is not a link: nothing to undo")
        return 0
    if not os.path.isdir(f"{src}.REAL"):
        print(f"FAIL: {src}.REAL is missing; leaving the link")
        return 1
    if open_by_server(os.path.realpath(src)):
        print(f"FAIL: a process has the model open; stop the lane first")
        return 1
    os.unlink(src)
    os.rename(f"{src}.REAL", src)
    print(f"{src} is the original directory again")
    return 0


def status(src: str, view: str) -> int:
    src = os.path.expanduser(src)
    state = "swapped" if os.path.islink(src) else "stock"
    built = os.path.exists(f"{view}/.view-ok")
    print(f"model path is {state}; view built: {built}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("build", "swap", "unswap", "status"))
    ap.add_argument("--src", required=True)
    ap.add_argument("--view", default="")
    ap.add_argument("--cache-rows", type=int, default=0)
    a = ap.parse_args()
    if a.cmd == "build":
        return build(a.src, os.path.expanduser(a.view), a.cache_rows)
    if a.cmd == "swap":
        return swap(a.src, a.view)
    if a.cmd == "unswap":
        return unswap(a.src)
    return status(a.src, os.path.expanduser(a.view))


if __name__ == "__main__":
    sys.exit(main())
