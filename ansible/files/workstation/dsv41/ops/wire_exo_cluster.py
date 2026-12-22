#!/usr/bin/python3
"""wire_exo_cluster.py -- collapse the Hermes config onto ONE studio-mlx provider for the 2-node exo Qwen4 cluster.

What it does (textually, preserving comments and ordering everywhere else; backs up + parse-checks):
  1. Ensures the single `providers.studio-mlx` provider points at the Studio 1 master API of the exo cluster:
         base_url: http://192.168.86.77:52600/v1
         request_class_header: X-MLX-Class
  2. Removes the `providers.studio-mlx-2` provider entry (the Studio 2 worker runs --no-api; there is ONE API/provider).
  3. Rewrites every reference to `studio-mlx-2` (auxiliary tasks, session_search, delegation model_map options,
     roles/task/agent routing, descriptions, ...) to `studio-mlx`; dedupes model_map options that become identical.
  4. Rewrites every Studio :52600 base_url (100.91.246.26 or 100.66.38.13) to the master API, and the retired fork model
     path (/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp) to
     `mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL` (folding in what wire_exo_home.py did).
  5. The parsed result must equal "old document with only those changes"; --check prints the plan and touches nothing.

This supersedes ops/wire_exo_home.py for the cluster cutover; wire_exo_home.py is kept for the intermediate single-node
exo step (model id + header on the two providers) and its tests stay valid.

Usage:
  /usr/bin/python3 wire_exo_cluster.py [--config PATH] [--check]

Do NOT run against the live config as part of preparing the change; run it in the cutover window after the Studios serve
the exo cluster, then reload Hermes so it re-reads provider config.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time

import yaml

PROVIDER = "studio-mlx"
OLD_PROVIDER = "studio-mlx-2"
MASTER_BASE = "http://192.168.86.77:52600/v1"
OLD_STUDIO_BASES = (
    "http://100.91.246.26:52600/v1",
    "http://100.66.38.13:52600/v1",
)
OLD_QWEN = "/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp"
NEW_QWEN = "mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL"
HEADER = "X-MLX-Class"
DEFAULT_CONFIG = os.path.expanduser("~/.hermes/config.yaml")


def _rewrite_doc(obj, path, changes):
    """Deep rewrite scalars / provider refs; records paths and counts in changes."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            out[k], _ = _rewrite_doc(v, f"{path}.{k}" if path else str(k), changes)
        return out, changes
    if isinstance(obj, list):
        out = []
        for i, v in enumerate(obj):
            nv, _ = _rewrite_doc(v, f"{path}[{i}]", changes)
            out.append(nv)
        return out, changes
    if isinstance(obj, str):
        new = obj
        if OLD_PROVIDER in new:
            changes["provider_refs"].append((path, obj, new.replace(OLD_PROVIDER, PROVIDER)))
            new = new.replace(OLD_PROVIDER, PROVIDER)
        for old_url in OLD_STUDIO_BASES:
            if old_url in new:
                changes["base_urls"].append((path, new, new.replace(old_url, MASTER_BASE)))
                new = new.replace(old_url, MASTER_BASE)
        if OLD_QWEN in new:
            changes["models"].append((path, new, new.replace(OLD_QWEN, NEW_QWEN)))
            new = new.replace(OLD_QWEN, NEW_QWEN)
        return new, changes
    return obj, changes


def _dedupe_list(items):
    seen = set()
    unique = []
    removed = []
    for i, item in enumerate(items):
        key = json.dumps(item, sort_keys=True, default=str)
        if key in seen:
            name = item.get("name", f"[{i}]") if isinstance(item, dict) else f"[{i}]"
            removed.append((i, name))
        else:
            seen.add(key)
            unique.append(item)
    return unique, removed


def _top_section(lines, name):
    start = None
    for i, line in enumerate(lines):
        if line.rstrip() == f"{name}:":
            start = i
            break
    if start is None:
        return None, None
    end = len(lines)
    for j in range(start + 1, len(lines)):
        s = lines[j]
        if s.strip() and not s.lstrip().startswith("#") and len(s) - len(s.lstrip()) == 0:
            end = j
            break
    return start, end


def _provider_block(lines, prov):
    """(start, end) line indices of `  <prov>:` inside providers:, or (None, None)."""
    p_start, p_end = _top_section(lines, "providers")
    if p_start is None:
        raise SystemExit("ABORT: no top-level providers: block; nothing written")
    key = f"  {prov}:"
    idx = [i for i in range(p_start + 1, p_end) if lines[i].rstrip() == key]
    if not idx:
        return None, None
    if len(idx) > 1:
        raise SystemExit(f"ABORT: provider {prov!r} found {len(idx)} times in providers: (expected <=1); nothing written")
    start = idx[0]
    end = p_end
    for j in range(start + 1, p_end):
        s = lines[j]
        if s.strip() and not s.lstrip().startswith("#") and (len(s) - len(s.lstrip())) <= 2:
            end = j
            break
    return start, end


def _set_provider_field(lines, prov, field, value):
    """Set field: value inside provider block; returns action string."""
    start, end = _provider_block(lines, prov)
    if start is None:
        raise SystemExit(f"ABORT: providers.{prov} is missing; nothing written")
    pat = re.compile(r"^(\s*)" + re.escape(field) + r":\s*(.*?)\s*$")
    for i in range(start + 1, end):
        m = pat.match(lines[i])
        if m:
            if m.group(2).strip().strip("'\"") == value:
                return f"{prov}.{field}: already {value}"
            lines[i] = f"{m.group(1)}{field}: {value}"
            return f"{prov}.{field}: set to {value}"
    insert_at = None
    indent = "    "
    for i in range(start + 1, end):
        s = lines[i]
        if not s.strip():
            continue
        indent = s[: len(s) - len(s.lstrip())]
        if re.match(r"^\s*base_url:", s) or re.match(r"^\s*name:", s):
            insert_at = i + 1
        if re.match(r"^\s*base_url:", s):
            break
    if insert_at is None:
        insert_at = start + 1
    lines.insert(insert_at, f"{indent}{field}: {value}")
    return f"{prov}.{field}: added {value}"


def _find_options_block(lines):
    """Return (start_idx, end_idx, item_indent) for delegation...model_map.options item lines."""
    d_start, d_end = _top_section(lines, "delegation")
    if d_start is None:
        return None, None, None
    # find model_map: inside delegation
    mm = None
    for i in range(d_start + 1, d_end):
        if re.match(r"^\s*model_map:\s*$", lines[i]):
            mm = i
            break
    if mm is None:
        return None, None, None
    mm_indent = len(lines[mm]) - len(lines[mm].lstrip())
    opt = None
    for i in range(mm + 1, d_end):
        s = lines[i]
        if s.strip() and not s.lstrip().startswith("#") and (len(s) - len(s.lstrip())) <= mm_indent:
            break
        if re.match(r"^\s*options:\s*$", s):
            opt = i
            break
    if opt is None:
        return None, None, None
    opt_indent = len(lines[opt]) - len(lines[opt].lstrip())
    first = None
    for i in range(opt + 1, d_end):
        s = lines[i]
        if not s.strip() or s.lstrip().startswith("#"):
            continue
        if len(s) - len(s.lstrip()) <= opt_indent:
            break
        m = re.match(r"^(\s*)-\s+", s)
        if m:
            first = i
            item_indent = len(m.group(1))
            break
    if first is None:
        return None, None, None
    end = len(lines)
    for i in range(first + 1, d_end):
        s = lines[i]
        if not s.strip() or s.lstrip().startswith("#"):
            continue
        if len(s) - len(s.lstrip()) <= opt_indent:
            end = i
            break
    return first, end, item_indent


def _dedupe_options_lines(lines, removed_indices):
    """Remove duplicate option blocks (indices from the pre-dedupe options list). Returns (lines, removed_names)."""
    if not removed_indices:
        return lines, []
    start, end, item_indent = _find_options_block(lines)
    if start is None:
        raise SystemExit("ABORT: could not locate model_map options list to dedupe; nothing written")
    # split [start:end] into item blocks at item_indent '- '
    blocks = []
    cur_start = start
    for i in range(start + 1, end):
        s = lines[i]
        if s.strip() and not s.lstrip().startswith("#") and len(s) - len(s.lstrip()) == item_indent and s.lstrip().startswith("- "):
            blocks.append((cur_start, i))
            cur_start = i
    blocks.append((cur_start, end))
    removed_names = []
    drop = set()
    remove_positions = set()
    for pos, (a, b) in enumerate(blocks):
        if pos in removed_indices:
            drop.add(pos)
            remove_positions.update(range(a, b))
            block_text = "\n".join(line[item_indent:] for line in lines[a:b])
            try:
                parsed = yaml.safe_load(block_text)
                if isinstance(parsed, dict):
                    removed_names.append(parsed.get("name", f"[{pos}]"))
                else:
                    removed_names.append(f"[{pos}]")
            except yaml.YAMLError:
                removed_names.append(f"[{pos}]")
    new_lines = [line for i, line in enumerate(lines) if i not in remove_positions]
    return new_lines, removed_names


def _diff_doc(old, new, path=""):
    out = []
    if type(old) is not type(new):
        return [path or "<root>"]
    if isinstance(old, dict):
        for k in old.keys() | new.keys():
            p = f"{path}.{k}" if path else str(k)
            if k not in old or k not in new:
                out.append(p)
            else:
                out.extend(_diff_doc(old[k], new[k], p))
    elif isinstance(old, list):
        if len(old) != len(new):
            out.append(path or "<list>")
        else:
            for i, (a, b) in enumerate(zip(old, new)):
                out.extend(_diff_doc(a, b, f"{path}[{i}]"))
    elif old != new:
        out.append(path or "<root>")
    return out


def transform(text):
    """Return (new_text, report); raises SystemExit on an inconsistent document."""
    old_doc = yaml.safe_load(text)
    if not isinstance(old_doc, dict):
        raise SystemExit("ABORT: config did not parse to a mapping; nothing written")
    providers = old_doc.get("providers")
    if not isinstance(providers, dict):
        raise SystemExit("ABORT: no providers mapping; nothing written")
    if not isinstance(providers.get(PROVIDER), dict):
        raise SystemExit(f"ABORT: providers.{PROVIDER} is missing; nothing written")
    had_old_provider = OLD_PROVIDER in providers
    if had_old_provider and not isinstance(providers.get(OLD_PROVIDER), dict):
        raise SystemExit(f"ABORT: providers.{OLD_PROVIDER} is not a mapping; nothing written")

    expected = copy.deepcopy(old_doc)
    changes = {"provider_refs": [], "base_urls": [], "models": []}
    before_provider = copy.deepcopy(providers[PROVIDER])
    before_old_provider = copy.deepcopy(providers.get(OLD_PROVIDER))
    expected, changes = _rewrite_doc(expected, "", changes)
    if had_old_provider:
        expected["providers"].pop(OLD_PROVIDER, None)
        # A field inside the removed provider block is reported as part of the removal, not as a rewrite.
        prefix = f"providers.{OLD_PROVIDER}"
        for key in ("provider_refs", "base_urls", "models"):
            changes[key] = [c for c in changes[key] if not (c[0] == prefix or c[0].startswith(prefix + "."))]
    prov = expected["providers"][PROVIDER]
    prov["base_url"] = MASTER_BASE
    prov["request_class_header"] = HEADER

    options_removed = []
    old_options = None
    try:
        old_options = (((old_doc.get("delegation") or {}).get("backends") or {}).get("model_map") or {}).get("options")
        new_options = (((expected.get("delegation") or {}).get("backends") or {}).get("model_map") or {}).get("options")
        if isinstance(new_options, list):
            unique, removed = _dedupe_list(new_options)
            if removed:
                options_removed = removed
                ((expected["delegation"]["backends"]["model_map"]))["options"] = unique
    except Exception:  # noqa: BLE001
        pass

    lines = text.splitlines()
    removed_block = False
    if had_old_provider:
        s, e = _provider_block(lines, OLD_PROVIDER)
        if s is None:
            raise SystemExit(f"ABORT: providers.{OLD_PROVIDER} exists in YAML but its text block was not found; nothing written")
        del lines[s:e]
        removed_block = True

    base_action = _set_provider_field(lines, PROVIDER, "base_url", MASTER_BASE)
    header_action = _set_provider_field(lines, PROVIDER, "request_class_header", HEADER)

    # Global textual rewrites (comments keep up; the parsed-doc equality check below catches any drift).
    for i, line in enumerate(lines):
        new_line = line.replace(OLD_PROVIDER, PROVIDER).replace(OLD_QWEN, NEW_QWEN)
        for old_url in OLD_STUDIO_BASES:
            new_line = new_line.replace(old_url, MASTER_BASE)
        lines[i] = new_line

    if options_removed:
        removed_idx = {i for i, _name in options_removed}
        lines, removed_names = _dedupe_options_lines(lines, removed_idx)
        options_removed = [(i, removed_names[pos] if pos < len(removed_names) else name)
                           for pos, (i, name) in enumerate(options_removed)]

    new_text = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    try:
        new_doc = yaml.safe_load(new_text)
    except yaml.YAMLError as exc:
        raise SystemExit(f"ABORT: rewritten YAML does not parse ({exc}); nothing written")
    if new_doc != expected:
        diffs = _diff_doc(expected, new_doc)
        raise SystemExit("ABORT: parsed result differs from expected transformation (paths: %s); nothing written"
                         % ", ".join(diffs[:12]))

    changed_fields = _diff_doc(old_doc, new_doc)
    report = {
        "removed_block": removed_block,
        "before_provider": before_provider,
        "before_old_provider": before_old_provider,
        "after_provider": copy.deepcopy(new_doc["providers"][PROVIDER]),
        "provider_refs": changes["provider_refs"],
        "base_urls": changes["base_urls"],
        "models": changes["models"],
        "base_action": base_action,
        "header_action": header_action,
        "options_removed": options_removed,
        "changed_fields": changed_fields,
        "changed": new_text != text,
        "had_old_provider": had_old_provider,
    }
    return new_text, report


def _print_report(path, rep):
    print(f"config: {path}")
    print(f"provider: {PROVIDER} -> base_url {rep['after_provider'].get('base_url')}, "
          f"request_class_header {rep['after_provider'].get('request_class_header')}")
    print(f"  before: {json.dumps(rep['before_provider'], sort_keys=True)}")
    print(f"  after:  {json.dumps(rep['after_provider'], sort_keys=True)}")
    if rep["had_old_provider"]:
        print(f"provider removed: {OLD_PROVIDER} ({json.dumps(rep['before_old_provider'], sort_keys=True)})")
    else:
        print(f"provider removed: {OLD_PROVIDER} (already absent)")
    print(f"provider references rewritten: {len(rep['provider_refs'])}")
    for p, before, after in rep["provider_refs"]:
        print(f"  {p}: {before!r} -> {after!r}")
    print(f"base_url values rewritten: {len(rep['base_urls'])}")
    for p, before, after in rep["base_urls"]:
        print(f"  {p}: {before} -> {after}")
    print(f"model values rewritten: {len(rep['models'])}")
    for p, before, after in rep["models"]:
        print(f"  {p}: {before} -> {after}")
    print(f"provider field actions: {rep['base_action']}; {rep['header_action']}")
    print(f"model_map options deduped: {len(rep['options_removed'])}")
    for i, name in rep["options_removed"]:
        print(f"  option[{i}] {name} (identical after provider collapse; removed)")
    print(f"changed fields total: {len(rep['changed_fields'])}")
    if rep["changed_fields"] and len(rep["changed_fields"]) <= 40:
        for p in rep["changed_fields"]:
            print(f"  changed: {p}")
    elif rep["changed_fields"]:
        for p in rep["changed_fields"][:40]:
            print(f"  changed: {p}")
        print(f"  ... and {len(rep['changed_fields']) - 40} more")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Collapse ~/.hermes/config.yaml onto ONE studio-mlx exo cluster provider.")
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
    _print_report(path, rep)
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
    print("written: Hermes config now has ONE studio-mlx provider (master API) and no studio-mlx-2 references")
    return 0


if __name__ == "__main__":
    sys.exit(main())
