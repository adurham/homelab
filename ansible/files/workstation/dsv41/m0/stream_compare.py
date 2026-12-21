#!/usr/bin/env python3
"""Compare two stream_probe.py runs: are the answers byte-identical, and how do the speeds differ?

  stream_compare.py REF_DIR TEST_DIR [--json OUT]

Exit 0 when every probe both runs completed has the same text and token count (probes missing from one side are reported, not counted), 1 on any difference, 2 when nothing could be compared.
"""
from __future__ import annotations

import argparse
import json
import os
import sys


def load(d: str) -> dict:
    out: dict = {}
    p = os.path.join(d, "results.jsonl")
    if not os.path.exists(p):
        return out
    with open(p) as f:
        for ln in f:
            if ln.strip():
                r = json.loads(ln)
                out[r["id"]] = r
    return out


def first_diff(a: str, b: str) -> int:
    n = min(len(a), len(b))
    for i in range(n):
        if a[i] != b[i]:
            return i
    return n


def fmt(x, nd=1):
    return "-" if x is None else f"{x:.{nd}f}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ref")
    ap.add_argument("test")
    ap.add_argument("--json", default="")
    a = ap.parse_args()
    ref, test = load(a.ref), load(a.test)
    rows, same, diff = [], 0, 0
    print(f"{'probe':14} {'same':5} {'tokens ref/test':>16} {'ttft s r/t':>14} {'prefill tok/s r/t':>20} {'decode tok/s r/t':>18} {'late decode r/t':>18}")
    for pid in sorted(set(ref) | set(test), key=lambda k: (list(ref) + list(test)).index(k)):
        r, t = ref.get(pid), test.get(pid)
        if not r or not t:
            print(f"{pid:14} {'-':5} only in {'ref' if r else 'test'}")
            continue
        if r.get("error") or t.get("error"):
            print(f"{pid:14} {'ERR':5} ref error {r.get('error')!r:.60} | test error {t.get('error')!r:.60}")
            diff += 1
            continue
        # the token count is only comparable when the server reported usage (otherwise it is the number of streamed chunks, which varies with timing)
        usage = r.get("prompt_tokens") is not None and t.get("prompt_tokens") is not None
        eq = r["text"] == t["text"] and (not usage or r["completion_tokens"] == t["completion_tokens"])
        same += eq
        diff += not eq
        rows.append({"id": pid, "same": eq, "ref": {k: r.get(k) for k in ("completion_tokens", "ttft_s", "prefill_tps", "decode_tps", "decode_tps_late")},
                     "test": {k: t.get(k) for k in ("completion_tokens", "ttft_s", "prefill_tps", "decode_tps", "decode_tps_late")}})
        print(
            f"{pid:14} {'YES' if eq else 'NO':5} {r['completion_tokens']:>7}/{t['completion_tokens']:<8} {fmt(r.get('ttft_s'))+'/'+fmt(t.get('ttft_s')):>14} "
            f"{fmt(r.get('prefill_tps'), 0)+'/'+fmt(t.get('prefill_tps'), 0):>20} {fmt(r.get('decode_tps'))+'/'+fmt(t.get('decode_tps')):>18} "
            f"{fmt(r.get('decode_tps_late'))+'/'+fmt(t.get('decode_tps_late')):>18}"
        )
        if not eq:
            i = first_diff(r["text"], t["text"])
            print(f"      first difference at char {i} of {len(r['text'])}/{len(t['text'])}:\n        ref : {r['text'][max(0, i - 40): i + 60]!r}\n        test: {t['text'][max(0, i - 40): i + 60]!r}")
    print(f"identical {same}, different {diff}")
    if a.json:
        with open(a.json, "w") as f:
            json.dump({"identical": same, "different": diff, "rows": rows}, f, indent=1)
    if same + diff == 0:
        return 2
    return 1 if diff else 0


if __name__ == "__main__":
    sys.exit(main())
