#!/usr/bin/env python3
"""One fixed probe set against the cluster lane at temperature 0: the prompts are the R1 / tap corpus chains (same nonce every run unless --salt), and the FULL answer text,
token counts and timings are written to <out>/results.jsonl so two lanes can be compared exactly (stream_compare.py).

  stream_probe.py --api http://HOST:52415 --model MODEL --out DIR --label LABEL [--salt S] [--only id1,id2] [--stop-at EPOCH]

Stdlib only; reuses chat_stream/build_messages of r1_replay.py (the code every earlier window measured with).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sys
import time

BIN = os.path.dirname(os.path.abspath(__file__))
R1_CORPUS = "/mnt/vault/dsv41-1214-4bit/r1/corpus/corpus.jsonl"
TAP_CORPUS = "/mnt/vault/dsv41-1214-m0/window/tap_corpus.jsonl"

# (id, corpus, chain, cut k, max_tokens, reasoning effort). Short first, so a broken lane shows early; the warm follow-up reuses the c8k-01 prefix; the 33K prompt is last.
PROBES = [
    ("agent1k", R1_CORPUS, "c1k-01", 0, 300, None),
    ("agent8k", R1_CORPUS, "c8k-01", 0, 300, None),
    ("prose1", TAP_CORPUS, "prose-01", 0, 400, "none"),
    ("prose2", TAP_CORPUS, "prose-02", 0, 400, "none"),
    ("prose3", TAP_CORPUS, "prose-03", 0, 400, "none"),
    ("prose4", TAP_CORPUS, "prose-04", 0, 400, "none"),
    ("prose5", TAP_CORPUS, "prose-05", 0, 400, "none"),
    ("prose6", TAP_CORPUS, "prose-06", 0, 400, "none"),
    ("agent8k_warm", R1_CORPUS, "c8k-01", 1, 300, None),
    ("agent32k", R1_CORPUS, "c32k-01", 0, 300, None),
    # the same prose prompts again, right AFTER the 33K prompt: decode on whatever the pool holds once a long prefill has passed
    ("post1", TAP_CORPUS, "prose-02", 0, 400, "none"),
    ("post2", TAP_CORPUS, "prose-01", 0, 400, "none"),
]


def load_replay():
    spec = importlib.util.spec_from_file_location("r1_replay", os.path.join(BIN, "r1_replay.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


def chains_of(path: str) -> dict:
    with open(path) as f:
        return {c["chain_id"]: c for c in (json.loads(ln) for ln in f if ln.strip())}


def second_half_rate(ts: list, ctok: int | None) -> float | None:
    """Tokens per second over the second half of the streamed chunks (the first half carries the cold-pool misses of a fresh lane)."""
    if not ts or len(ts) < 8 or not ctok:
        return None
    half = len(ts) // 2
    dt = ts[-1] - ts[half]
    if dt <= 0:
        return None
    per_chunk = ctok / len(ts)
    return (len(ts) - 1 - half) * per_chunk / dt


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--salt", default="")
    ap.add_argument("--only", default="", help="comma list of probe ids")
    ap.add_argument("--timeout", type=float, default=1500)
    ap.add_argument("--stop-at", type=float, default=0.0, help="epoch seconds: start no new probe after this time")
    a = ap.parse_args()

    rp = load_replay()
    want = set(filter(None, a.only.split(",")))
    cache: dict = {}
    os.makedirs(a.out, exist_ok=True)
    rc = 0
    with open(os.path.join(a.out, "results.jsonl"), "a") as out, open(os.path.join(a.out, "streams.jsonl"), "a") as streams:
        for pid, corpus, chain_id, k, max_tokens, effort in PROBES:
            if want and pid not in want:
                continue
            if a.stop_at and time.time() > a.stop_at:
                log("--stop-at reached: no further probe")
                break
            if corpus not in cache:
                cache[corpus] = chains_of(corpus)
            chain = cache[corpus].get(chain_id)
            if chain is None or k >= len(chain["cuts"]):
                log(f"probe {pid}: chain {chain_id} k={k} is not in {corpus}; skipped")
                rc = 2
                continue
            msgs = rp.build_messages(chain, k, a.salt)
            t_start = time.time()
            res = rp.chat_stream(a.api, a.model, msgs, max_tokens, effort, a.timeout)
            usage = res.get("usage") or {}
            ptok, ctok = usage.get("prompt_tokens"), usage.get("completion_tokens") or res["chunks"]
            text = res["text"] or ""
            rec = {
                "label": a.label,
                "id": pid,
                "chain": chain_id,
                "k": k,
                "max_tokens": max_tokens,
                "prompt_tokens": ptok,
                "completion_tokens": ctok,
                "chunks": res["chunks"],
                "ttft_s": res["ttft_s"],
                "decode_s": res["decode_s"],
                "finish": res["finish"],
                "error": res["error"],
                "text_sha": hashlib.sha256(text.encode()).hexdigest()[:16],
                "text": text,
                "t_start": t_start,
            }
            if res["ttft_s"] and ptok:
                rec["prefill_tps"] = ptok / res["ttft_s"]
            if res["decode_s"] and ctok and ctok > 1:
                rec["decode_tps"] = (ctok - 1) / res["decode_s"]
            r2 = second_half_rate(res.get("ts") or [], ctok)
            if r2:
                rec["decode_tps_late"] = r2
            out.write(json.dumps(rec) + "\n")
            out.flush()
            streams.write(json.dumps({"id": pid, "ts": res.get("ts") or []}) + "\n")
            streams.flush()
            log(
                f"{pid}: prompt {ptok} ttft {res['ttft_s'] and round(res['ttft_s'], 1)} s "
                f"prefill {rec.get('prefill_tps') and round(rec['prefill_tps'])} tok/s | out {ctok} decode "
                f"{rec.get('decode_tps') and round(rec['decode_tps'], 1)} tok/s (late {rec.get('decode_tps_late') and round(rec['decode_tps_late'], 1)}) "
                f"fin {res['finish']} err {res['error']} sha {rec['text_sha']}"
            )
            if res["error"]:
                rc = 1
                log("a probe failed: stopping this probe set (the lane may be down)")
                break
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
