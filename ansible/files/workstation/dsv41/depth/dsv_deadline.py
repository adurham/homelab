#!/usr/bin/env python3
"""dsv_deadline.py -- seconds left before the dsv-mode dead-man restores the Qwen4 lanes (mode.json: since + max_hours), or -1 when the mode is not 'deepseek'. A chain checks this before every lane
launch: the 14 h cap set at 02:12 expired at 16:12:52 in the middle of a queue and every later arm refused to launch ('a Qwen4 lane is answering')."""
import json
import os
import sys
import time

fp = os.path.expanduser("~/.hermes/dsv-mode/mode.json")
try:
    m = json.load(open(fp))
except Exception:  # noqa: BLE001
    print(-1)
    sys.exit(0)
if m.get("mode") != "deepseek":
    print(-1)
    sys.exit(0)
since = time.mktime(time.strptime(m["since"], "%Y-%m-%d %H:%M:%S"))
print(int(since + int(m.get("max_hours", 0)) * 3600 - time.time()))
