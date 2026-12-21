#!/usr/bin/python3
"""aux_pin.py [--revert] -- point the two Hermes aux tasks that rode on the paused Qwen4 lane (background_review, memory_extraction) at the hosted DeepSeek (ollama-cloud-team deepseek-v4.1-flash:1214), or back.

Surgical text replacement (no re-serialisation, comments and order survive): each old block must occur exactly once; the new text is parsed with yaml.safe_load and must equal the old parse with ONLY those six values changed;
only then is the file written. Backup first: ~/.hermes/config.yaml.bak-20261220-auxpin. Run with /usr/bin/python3 (PyYAML)."""
import copy
import os
import sys

import yaml

P = os.path.expanduser("~/.hermes/config.yaml")
QWEN = "/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp"
LOCAL = ("studio-mlx", QWEN, "http://100.91.246.26:52600/v1")
CLOUD = ("ollama-cloud-team", "deepseek-v4.1-flash:1214", "https://ollama.com/v1")
NOTE = "  # 2026-12-20: Qwen4 is paused while DeepSeek is the default lane (dsv-mode keep); was provider studio-mlx / Qwen4 oQ8e-mtp / http://100.91.246.26:52600/v1. Revert: /usr/bin/python3 ~/.hermes/scripts/dsv41/aux_pin.py --revert\n"


def block(task: str, v: tuple, note: bool) -> str:
    return "%s  %s:\n    provider: %s\n    model: %s\n    base_url: %s\n" % (NOTE if note else "", task, *v)


revert = "--revert" in sys.argv
src, dst = (CLOUD, LOCAL) if revert else (LOCAL, CLOUD)
text = open(P).read()
old_doc = yaml.safe_load(text)
new_text = text
for task in ("background_review", "memory_extraction"):
    old = block(task, src, note=revert)               # on revert the cloud block carries the note line above it
    new = block(task, dst, note=not revert)
    if new_text.count(old) != 1:
        sys.exit("ABORT: %s block found %d times (expected exactly once); nothing written" % (task, new_text.count(old)))
    new_text = new_text.replace(old, new)
new_doc = yaml.safe_load(new_text)
expect = copy.deepcopy(old_doc)
for task in ("background_review", "memory_extraction"):
    expect["auxiliary"][task].update(provider=dst[0], model=dst[1], base_url=dst[2])
if new_doc != expect:
    sys.exit("ABORT: the parsed result differs from 'old with those six values changed'; nothing written")
open(P, "w").write(new_text)
print("written: %s -> %s for background_review and memory_extraction; everything else parses identical" % (src[0], dst[0]))
