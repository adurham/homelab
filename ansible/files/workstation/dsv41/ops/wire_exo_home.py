#!/usr/bin/python3
"""wire_exo_home.py -- migrate ~/.hermes/config.yaml from the fork Qwen4 model path to the exo home-lane model id.

What it does (textually, preserving comments and ordering everywhere else):
  1. Rewrites every `model: /Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp` to
     `model: mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL` (the auxiliary tasks, session_search and the delegation
     roles that ride on studio-mlx / studio-mlx-2).
  2. Ensures the studio-mlx and studio-mlx-2 provider entries carry `request_class_header: X-MLX-Class`.
     Hermes already supports this per-provider header (agent/request_class.py + hermes_cli/config_providers.py):
     top-level turns are labelled interactive/normal/background, and auxiliary calls are labelled by task
     (background_review=background, memory_extraction=normal, ...), capped by the owning agent. exo reads it in
     src/exo/api/main.py via request_class_from_headers().
  3. Backs up the file, parse-checks the rewritten YAML, checks the parsed result equals "old document with only
     these fields changed", then atomically replaces the file. --check prints the plan and touches nothing.

Usage:
  /usr/bin/python3 wire_exo_home.py [--config PATH] [--check]

Do NOT run against the live config as part of preparing the change; run it in the cutover window after the Studios
serve the exo backend (or together with the ansible backend flip), then reload Hermes so it re-reads provider config.

NOTE: kept for the intermediate single-node exo step (model id + request_class_header on the two providers). The 2-node
exo cluster cutover uses ops/wire_exo_cluster.py instead (ONE studio-mlx provider at http://192.168.86.77:52600/v1,
removes studio-mlx-2 and rewrites every reference).
"""
from __future__ import annotations

import argparse
import copy
import os
import re
import shutil
import stat
import sys
import tempfile
import time

import yaml

OLD_QWEN = "/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp"
NEW_QWEN = "mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL"
HEADER = "X-MLX-Class"
PROVIDERS = ("studio-mlx", "studio-mlx-2")
DEFAULT_CONFIG = os.path.expanduser("~/.hermes/config.yaml")


def _replace_values(obj, old, new):
    """Deep-replace every scalar == old with new; returns (new_obj, changed_count)."""
    if isinstance(obj, dict):
        count = 0
        out = {}
        for k, v in obj.items():
            out[k], c = _replace_values(v, old, new)
            count += c
        return out, count
    if isinstance(obj, list):
        count = 0
        out = []
        for v in obj:
            nv, c = _replace_values(v, old, new)
            out.append(nv)
            count += c
        return out, count
    if obj == old:
        return new, 1
    return obj, 0


def _model_paths(obj, prefix=""):
    """Dotted paths of every `model` key (list indices as [i]) whose value is the old or new Qwen id."""
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            if k == "model" and isinstance(v, str) and v in (OLD_QWEN, NEW_QWEN):
                found.append(path)
            else:
                found.extend(_model_paths(v, path))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found.extend(_model_paths(v, f"{prefix}[{i}]"))
    return found


def _top_section(lines, name):
    start = None
    for i, line in enumerate(lines):
        if line.rstrip() == f"{name}:":
            start = i
            break
    if start is None:
        raise SystemExit(f"ABORT: no top-level `{name}:` block in the config; nothing written")
    end = len(lines)
    for j in range(start + 1, len(lines)):
        s = lines[j]
        if s.strip() and not s.lstrip().startswith("#") and len(s) - len(s.lstrip()) == 0:
            end = j
            break
    return start, end


def _provider_block(lines, prov):
    """(start, end) line indices of `  <prov>:` inside top-level providers:."""
    p_start, p_end = _top_section(lines, "providers")
    key = f"  {prov}:"
    idx = [i for i in range(p_start + 1, p_end) if lines[i].rstrip() == key]
    if len(idx) != 1:
        raise SystemExit(f"ABORT: provider {prov!r} found {len(idx)} times in providers: (expected 1); nothing written")
    start = idx[0]
    end = p_end
    for j in range(start + 1, p_end):
        s = lines[j]
        if s.strip() and not s.lstrip().startswith("#") and (len(s) - len(s.lstrip())) <= 2:
            end = j
            break
    return start, end


def _ensure_header(lines, prov):
    """Make provider <prov> carry request_class_header: X-MLX-Class. Returns action string."""
    start, end = _provider_block(lines, prov)
    for i in range(start + 1, end):
        m = re.match(r"^(\s*)request_class_header:\s*(.*?)\s*$", lines[i])
        if m:
            if m.group(2).strip().strip("'\"") == HEADER:
                return f"{prov}: request_class_header already {HEADER}"
            lines[i] = f"{m.group(1)}request_class_header: {HEADER}"
            return f"{prov}: request_class_header set to {HEADER}"
    insert_at = None
    indent = "    "
    for i in range(start + 1, end):
        s = lines[i]
        if not s.strip():
            continue
        indent = s[: len(s) - len(s.lstrip())]
        if re.match(r"^\s*base_url:", s):
            insert_at = i + 1
            break
        if insert_at is None and re.match(r"^\s*name:", s):
            insert_at = i + 1
    if insert_at is None:
        insert_at = start + 1
    lines.insert(insert_at, f"{indent}request_class_header: {HEADER}")
    return f"{prov}: added request_class_header: {HEADER}"


def transform(text):
    """Return (new_text, report) for the config text. Raises SystemExit on an inconsistent document."""
    old_doc = yaml.safe_load(text)
    if not isinstance(old_doc, dict):
        raise SystemExit("ABORT: config did not parse to a mapping; nothing written")
    providers = old_doc.get("providers")
    if not isinstance(providers, dict):
        raise SystemExit("ABORT: no providers mapping; nothing written")
    for prov in PROVIDERS:
        if not isinstance(providers.get(prov), dict):
            raise SystemExit(f"ABORT: providers.{prov} is missing; nothing written")

    expected = copy.deepcopy(old_doc)
    expected, model_values_changed = _replace_values(expected, OLD_QWEN, NEW_QWEN)
    for prov in PROVIDERS:
        expected["providers"][prov]["request_class_header"] = HEADER

    lines = text.splitlines()
    before_paths = _model_paths(old_doc)
    old_count = sum(1 for p in before_paths if _get_path(old_doc, p) == OLD_QWEN)
    new_count = sum(1 for p in before_paths if _get_path(old_doc, p) == NEW_QWEN)
    if model_values_changed != old_count:
        raise SystemExit(
            f"ABORT: {old_count} `model` values equal the old path but {model_values_changed} scalar(s) matched anywhere; nothing written"
        )

    # 1. textual model replacement line by line (only scalar model lines; comments stay)
    pat = re.compile(r"^([ \t]*model:[ \t]*)(['\"]?)" + re.escape(OLD_QWEN) + r"\2([ \t]*(?:#.*)?)$")
    replaced = 0
    for i, line in enumerate(lines):
        m = pat.match(line)
        if m:
            lines[i] = f"{m.group(1)}{m.group(2)}{NEW_QWEN}{m.group(2)}{m.group(3)}"
            replaced += 1
    if replaced != old_count:
        raise SystemExit(
            f"ABORT: replaced {replaced} model line(s) textually but the document holds {old_count}; nothing written"
        )

    # 2. provider request-class header
    header_actions = [_ensure_header(lines, prov) for prov in PROVIDERS]

    new_text = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    try:
        new_doc = yaml.safe_load(new_text)
    except yaml.YAMLError as exc:
        raise SystemExit(f"ABORT: rewritten YAML does not parse ({exc}); nothing written")
    if new_doc != expected:
        raise SystemExit("ABORT: parsed result differs from 'old document with only model ids and provider headers changed'; nothing written")

    report = {
        "old_path": OLD_QWEN,
        "new_model": NEW_QWEN,
        "models_replaced": replaced,
        "already_new_models": new_count,
        "model_paths": [p for p in before_paths],
        "headers": header_actions,
        "changed": new_text != text,
    }
    return new_text, report


def _get_path(doc, path):
    cur = doc
    for part in re.findall(r"[^.\[\]]+|\[\d+\]", path):
        if part.startswith("["):
            cur = cur[int(part[1:-1])]
        else:
            cur = cur[part]
    return cur


def main(argv=None):
    ap = argparse.ArgumentParser(description="Migrate ~/.hermes/config.yaml to the exo home-lane Qwen4 model id.")
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="config path (default: ~/.hermes/config.yaml)")
    ap.add_argument("--check", action="store_true", help="print the plan; exit 1 if changes would be made, 0 if already wired")
    args = ap.parse_args(argv)
    path = os.path.abspath(os.path.expanduser(args.config))
    try:
        with open(path) as f:
            text = f.read()
    except OSError as exc:
        raise SystemExit(f"ABORT: cannot read {path}: {exc}")
    new_text, rep = transform(text)
    print(f"config: {path}")
    print(f"model: {rep['old_path']} -> {rep['new_model']}")
    print(f"model occurrences to rewrite: {rep['models_replaced']} (already on the new id: {rep['already_new_models']})")
    for p in rep["model_paths"]:
        print(f"  {p}")
    for h in rep["headers"]:
        print(f"header: {h}")
    if args.check:
        if rep["changed"]:
            print("CHECK: changes needed (nothing written)")
            return 1
        print("CHECK: already wired (nothing to do)")
        return 0
    if not rep["changed"]:
        print("already wired; nothing written")
        return 0
    backup = f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    if os.path.exists(backup):
        backup = f"{backup}-{os.getpid()}"
    shutil.copy2(path, backup)
    mode = stat.S_IMODE(os.stat(path).st_mode)
    fd, tmp = tempfile.mkstemp(prefix=".config.yaml.", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as f:
            f.write(new_text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    print(f"backup: {backup}")
    print("written: config now uses the exo home model id and request-class headers")
    return 0


if __name__ == "__main__":
    sys.exit(main())
