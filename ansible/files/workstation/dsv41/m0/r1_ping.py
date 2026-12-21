#!/usr/bin/env python3
"""One tiny generation against the cluster lane: proves the runners answer. Exit 0 and prints the reply head, else exit 1."""
import importlib.util
import os
import sys

spec = importlib.util.spec_from_file_location("r1_replay", os.path.join(os.path.dirname(os.path.abspath(__file__)), "r1_replay.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

api, model = sys.argv[1], sys.argv[2]
r = m.chat_stream(api, model, [{"role": "user", "content": "Reply with the single word: ready"}], 24, "low", 180)
if r["error"] or not r["chunks"]:
    print("PING FAIL:", r["error"] or "no tokens streamed", file=sys.stderr)
    sys.exit(1)
u = r.get("usage") or {}
print(f"PING OK ttft={r['ttft_s']:.2f}s chunks={r['chunks']} finish={r['finish']} usage={bool(u.get('prompt_tokens') and u.get('completion_tokens'))} "
      f"prompt_tokens={u.get('prompt_tokens')} completion_tokens={u.get('completion_tokens')} head={r['text'][:60]!r}")
