#!/usr/bin/python3
"""qwen_tp_bench.py -- OpenAI-compatible streaming benchmark for the Qwen4 TP test (Fable's measurement list).

Stdlib only. Modes:
  single : one stream, long output -> TTFT, decode tok/s.
  sweep  : N streams in parallel for each N in --streams (1,2,3,4,6,8) -> per-stream and aggregate tok/s.
  ttft   : prompt sizes in --sizes (default 8000,30000) tokens; first turn and a follow-up turn (prefix cache).

Usage: qwen_tp_bench.py --url http://192.168.86.77:52415/v1 --model <id> --mode sweep --streams 1,2,3,4,6,8 \
                         --max-tokens 512 --out bench.jsonl
"""
import argparse
import json
import threading
import time
import urllib.request

WORDS = ("the quick brown fox jumps over a lazy dog while the studio cluster serves models token by token " * 40).split()
BODY_EXTRA = {}


def filler(n_tokens, salt=0):
    # ~1.3 tokens/word for BPE on this corpus: ask for n_tokens via repeated words, salted so prompts differ
    k = max(1, int(n_tokens / 1.3))
    w = [WORDS[(i * 7 + salt) % len(WORDS)] for i in range(k)]
    return " ".join(w)


def stream_chat(url, model, messages, max_tokens, api_key="", timeout=1200, body_extra=None):
    b = {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": True, "temperature": 0}
    if body_extra is None:
        body_extra = BODY_EXTRA
    if body_extra:
        b.update(body_extra)
    body = json.dumps(b).encode()
    hdr = {"Content-Type": "application/json"}
    if api_key:
        hdr["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(url.rstrip("/") + "/chat/completions", data=body, headers=hdr)
    t0 = time.time()
    ttft = None
    first_any = None
    content_chunks = 0
    reason_chunks = 0
    last = t0
    usage = None
    stats = None
    out = []
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith(": generation_stats "):
                try:
                    stats = json.loads(line[len(": generation_stats "):])
                except Exception:
                    pass
                continue
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                j = json.loads(data)
            except Exception:
                continue
            if j.get("usage"):
                usage = j["usage"]
            ch = (j.get("choices") or [{}])[0]
            delta = ch.get("delta") or {}
            txt = delta.get("content")
            if txt or delta.get("reasoning_content"):
                if first_any is None:
                    first_any = time.time() - t0
            if delta.get("reasoning_content"):
                reason_chunks += 1
                out.append(delta["reasoning_content"])
                last = time.time()
            if txt:
                if ttft is None:
                    ttft = time.time() - t0
                content_chunks += 1
                out.append(txt)
                last = time.time()
    end = time.time()
    toks = (usage or {}).get("completion_tokens") or content_chunks
    decode_s = max(1e-6, last - (t0 + (ttft or 0)))
    return {"ttft_s": round(ttft or 0, 3), "ttft_any_s": round(first_any or 0, 3), "decode_s": round(decode_s, 3),
            "tokens": toks, "reasoning_tokens": (usage or {}).get("completion_tokens_details", {}).get("reasoning_tokens"),
            "decode_tps": round((max(1, toks - 1)) / decode_s, 2), "total_s": round(end - t0, 3),
            "generation_stats": stats, "text_head": "".join(out)[:80]}


def run_single(args):
    msgs = [{"role": "user", "content": "Write a detailed 900-word explanation of how a hybrid linear-attention "
                                        "mixture-of-experts language model computes a token. Prose only."}]
    return [dict(mode="single", **stream_chat(args.url, args.model, msgs, args.max_tokens, args.api_key))]


def run_sweep(args):
    results = []
    for n in [int(x) for x in args.streams.split(",")]:
        slots = [None] * n
        barrier = threading.Barrier(n)

        def worker(i):
            msgs = [{"role": "user", "content": "List %d distinct facts about macOS performance tuning, one per line, "
                                                "numbered. Start at fact %d so each answer is different." % (n, i)}]
            try:
                barrier.wait(timeout=60)
                slots[i] = stream_chat(args.url, args.model, msgs, args.max_tokens, args.api_key)
            except Exception as e:  # noqa: BLE001
                slots[i] = {"error": str(e)[:200]}

        th = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        t0 = time.time()
        for t in th:
            t.start()
        for t in th:
            t.join()
        wall = time.time() - t0
        ok = [s for s in slots if s and "error" not in s]
        agg = round(sum(s["tokens"] for s in ok) / wall, 2) if ok else 0
        results.append(dict(mode="sweep", streams=n, wall_s=round(wall, 2), aggregate_tps=agg,
                            per_stream=[round(s.get("decode_tps", 0), 1) for s in ok],
                            ttft=[s.get("ttft_s") for s in ok],
                            errors=[s["error"] for s in slots if s and "error" in s]))
        print(json.dumps(results[-1]))
    return results


def run_ttft(args):
    results = []
    for size in [int(x) for x in args.sizes.split(",")]:
        base = filler(size) + "\n\nQuestion: in one sentence, what is this text about?"
        msgs = [{"role": "user", "content": base}]
        r1 = stream_chat(args.url, args.model, msgs, 64, args.api_key)
        msgs = msgs + [{"role": "assistant", "content": r1["text_head"] or "It is a word list."},
                       {"role": "user", "content": "Now answer again in five words."}]
        r2 = stream_chat(args.url, args.model, msgs, 32, args.api_key)
        results.append(dict(mode="ttft", prompt_tokens_target=size, first=r1, followup=r2))
        print(json.dumps(results[-1]))
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--mode", choices=["single", "sweep", "ttft"], default="single")
    ap.add_argument("--streams", default="1,2,3,4,6,8")
    ap.add_argument("--sizes", default="8000,30000")
    ap.add_argument("--max-tokens", type=int, default=1024)
    ap.add_argument("--api-key", default="")
    ap.add_argument("--reasoning-effort", default="")
    ap.add_argument("--enable-thinking", default="")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    if a.reasoning_effort:
        BODY_EXTRA["reasoning_effort"] = a.reasoning_effort
    if a.enable_thinking:
        BODY_EXTRA["enable_thinking"] = a.enable_thinking.lower() in ("1", "true", "yes")
    rows = {"single": run_single, "sweep": run_sweep, "ttft": run_ttft}[a.mode](a)
    if a.out:
        with open(a.out, "a") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
    print("done:", len(rows), "rows")


if __name__ == "__main__":
    main()
