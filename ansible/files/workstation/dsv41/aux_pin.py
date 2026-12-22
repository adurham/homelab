#!/usr/bin/python3
"""aux_pin.py [--revert] -- point the Hermes aux tasks that ride on the Qwen4 lanes at the hosted models while a
DeepSeek window is open (Qwen4 is paused then), and back at Qwen4 when home.

Default (no args): LOCAL -> CLOUD for every task in TASKS (what the broker calls before it pauses Qwen4).
--revert: CLOUD -> LOCAL (what the broker calls when the window is released / healed home).

Each aux block is rewritten textually (comments and order elsewhere survive); the new file is parsed with
yaml.safe_load and must equal "old doc with only these task blocks' route keys changed", and only then written.
Local blocks carry a fallback_chain (the task's old cloud route) so a Qwen4 hiccup falls back to cloud on its own;
the pinned cloud blocks carry none. Run with /usr/bin/python3 (PyYAML).

The local model id is the exo home lane's id (mlx-community/Qwen4-35B-A3B-oQ8e-mtp.REAL). wire_exo_home.py migrates
the config from the old fork model path to it in the cutover window; --revert rewrites local blocks to this id (so
run wire_exo_home.py before a revert that must match a running exo lane). AUX_PIN_QWEN_MODEL overrides it (tests).
"""
import copy
import os
import sys

import yaml

P = os.path.expanduser("~/.hermes/config.yaml")
QWEN = os.environ.get("AUX_PIN_QWEN_MODEL", "mlx-community/Qwen4-35B-A3B-oQ8e-mtp.REAL")
S1 = ("studio-mlx", "http://100.91.246.26:52600/v1")
S2 = ("studio-mlx-2", "http://100.66.38.13:52600/v1")
OLLAMA = "https://ollama.com/v1"
DS = ("ollama-cloud-team", "deepseek-v4.1-flash:1214", OLLAMA)
GEMMA = ("ollama-cloud-team", "gemma4:31b", OLLAMA)

# task: (local provider, local base_url, cloud route (provider, model, base_url))
TASKS = {
    "background_review": (S1[0], S1[1], DS),
    "memory_extraction": (S1[0], S1[1], DS),
    "moa_reference": (S1[0], S1[1], GEMMA),
    "title_generation": (S2[0], S2[1], DS),
    "profile_describer": (S2[0], S2[1], GEMMA),
    "monitor": (S2[0], S2[1], GEMMA),
    "memory_query_rewrite": (S2[0], S2[1], GEMMA),
}


def find_block(lines, task):
    """(start, end) line indices of the '  task:' block under auxiliary: (2-space indent keys)."""
    key = "  %s:" % task
    idx = [i for i, l in enumerate(lines) if l == key]
    if len(idx) != 1:
        sys.exit("ABORT: %r found %d times at 2-space indent (expected 1); nothing written" % (task, len(idx)))
    i = idx[0]
    j = i + 1
    while j < len(lines):
        l = lines[j]
        if l.strip() and len(l) - len(l.lstrip()) <= 2:
            break
        j += 1
    return i, j


ROUTE_KEYS = ("provider", "model", "base_url", "reasoning_effort", "fallback_chain")


def render(task, effort, extras, local_side):
    """extras: [(key, scalar)] of the task's other keys (timeouts...), kept verbatim."""
    lp, lurl, (cp, cm, curl) = TASKS[task]
    out = ["  %s:" % task]
    if local_side:
        out += [
            "    provider: %s" % lp,
            "    model: %s" % QWEN,
            "    base_url: %s" % lurl,
            "    reasoning_effort: %s" % effort,
        ]
        out += ["    %s: %s" % (k, v) for k, v in extras]
        out += [
            "    fallback_chain:",
            "      - provider: %s" % cp,
            "        model: %s" % cm,
            "        base_url: %s" % curl,
        ]
    else:
        out += [
            "    provider: %s" % cp,
            "    model: %s" % cm,
            "    base_url: %s" % curl,
            "    reasoning_effort: %s" % effort,
        ]
        out += ["    %s: %s" % (k, v) for k, v in extras]
    return out


revert = "--revert" in sys.argv
text = open(P).read()
old_doc = yaml.safe_load(text)
lines = text.splitlines()

# reasoning effort and any other per-task keys currently configured (timeouts...) are kept as-is
efforts = {t: (old_doc["auxiliary"][t].get("reasoning_effort") or "low") for t in TASKS}
extras = {t: [(k, v) for k, v in old_doc["auxiliary"][t].items() if k not in ROUTE_KEYS] for t in TASKS}

for task in TASKS:
    i, j = find_block(lines, task)
    lines[i:j] = render(task, efforts[task], extras[task], local_side=revert)
new_text = "\n".join(lines) + "\n"
new_doc = yaml.safe_load(new_text)

expect = copy.deepcopy(old_doc)
for task in TASKS:
    lp, lurl, (cp, cm, curl) = TASKS[task]
    blk = expect["auxiliary"][task]
    if revert:
        blk.update(provider=lp, model=QWEN, base_url=lurl)
        blk["fallback_chain"] = [{"provider": cp, "model": cm, "base_url": curl}]
    else:
        blk.update(provider=cp, model=cm, base_url=curl)
        blk.pop("fallback_chain", None)
if new_doc != expect:
    sys.exit("ABORT: the parsed result differs from 'old with %d task routes changed'; nothing written"
             % len(TASKS))
open(P, "w").write(new_text)
print("written: aux -> %s for %d tasks: %s" % ("local(Qwen4)" if revert else "hosted",
      len(TASKS), ", ".join(sorted(TASKS))))
