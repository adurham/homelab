#!/usr/bin/env python3
"""Fair Qwen4 serving benchmark: diverse prompts, >=512-token outputs, wall-clock aggregate, and a mid-decode stall test.

Modes:
  sweep  --streams 1,2,3,4,6 --max-tokens 512 : N concurrent diverse streams; aggregate = total completion tokens / wall time.
  stalls                                       : 2 background streams, then inject a ~6k and a ~23k prompt mid-decode;
                                                 reports injected TTFT + background max inter-token gap / rate during injection.
Body extra: --reasoning-effort VALUE (e.g. none) and/or --enable-thinking false (server-specific).
"""
import argparse
import json
import sys
import threading
import time
import urllib.request

TOPICS = [
    "the glacial geology of Patagonia",
    "how a sourdough starter works",
    "the history of the typewriter",
    "TCP congestion control algorithms",
    "medieval European bookbinding",
    "volcanic hazards in Iceland",
    "how vaccines train the immune system",
    "the economics of container shipping",
    "basic jazz harmony",
    "coral reef bleaching",
    "compiler register allocation",
    "Roman road construction",
]
WORDS = ("the quick brown fox jumps over a lazy dog while the studio cluster serves models token by token " * 60).split()
BODY_EXTRA = {}


def filler(n_words, salt=0):
    out = []
    w = len(WORDS)
    for i in range(n_words):
        out.append(WORDS[(i * 7 + salt) % w])
    return " ".join(out)


def stream_chat(url, model, messages, max_tokens, api_key="", timeout=1200, body_extra=None, on_token=None):
    """Stream one chat completion; returns timings. on_token(time_monotonic, count) is called per content token chunk."""
    b = {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": True, "temperature": 0}
    if body_extra is None:
        body_extra = BODY_EXTRA
    if body_extra:
        b.update(body_extra)
    data = json.dumps(b).encode()
    hdr = {"Content-Type": "application/json"}
    if api_key:
        hdr["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(url.rstrip("/") + "/chat/completions", data=data, headers=hdr)
    t0 = time.monotonic()
    first_tok = None
    last_tok = None
    times = []
    usage = None
    stats = None
    chunks = 0
    text = []
    error = None
    try:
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
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    j = json.loads(payload)
                except Exception:
                    continue
                if j.get("usage"):
                    usage = j["usage"]
                if j.get("error"):
                    error = str(j["error"])[:160]
                    break
                ch = (j.get("choices") or [{}])[0]
                delta = ch.get("delta") or {}
                tok = delta.get("content")
                if tok is None:
                    tok = delta.get("reasoning_content")
                if tok:
                    now = time.monotonic()
                    if first_tok is None:
                        first_tok = now
                    last_tok = now
                    chunks += 1
                    if len(text) < 4:
                        text.append(tok)
                    times.append(now)
                    if on_token is not None:
                        on_token(now, chunks)
    except Exception as e:  # noqa: BLE001
        error = repr(e)[:200]
    end = time.monotonic()
    toks = (usage or {}).get("completion_tokens") or chunks
    gaps = [(times[i] - times[i - 1]) for i in range(1, len(times))]
    return {
        "tokens": toks,
        "ttft_s": None if first_tok is None else round(first_tok - t0, 3),
        "first_mono": first_tok,
        "last_mono": last_tok,
        "start_mono": t0,
        "end_mono": end,
        "total_s": round(end - t0, 3),
        "decode_tps": None if (not toks or first_tok is None or last_tok is None or last_tok <= first_tok)
        else round(max(1, toks - 1) / (last_tok - first_tok), 2),
        "max_gap_ms": None if not gaps else round(max(gaps) * 1000, 1),
        "times": times,
        "error": error,
        "stats": stats,
        "text_head": "".join(text)[:60],
    }


def msg(topic):
    return [{"role": "user", "content": f"Explain {topic} in detail."}]


def run_sweep(a):
    rows = []
    for n in [int(x) for x in a.streams.split(",")]:
        res = [None] * n
        barrier = threading.Barrier(n + 1)

        def worker(i):
            barrier.wait()
            res[i] = stream_chat(a.url, a.model, msg(TOPICS[i % len(TOPICS)]), a.max_tokens, a.api_key)

        ths = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in ths:
            t.start()
        barrier.wait()
        t_start = time.monotonic()
        for t in ths:
            t.join()
        wall = time.monotonic() - t_start
        total_toks = sum((r or {}).get("tokens") or 0 for r in res)
        row = {
            "mode": "sweep",
            "streams": n,
            "max_tokens": a.max_tokens,
            "wall_s": round(wall, 2),
            "total_tokens": total_toks,
            "aggregate_wall_tps": round(total_toks / wall, 1) if wall > 0 else 0,
            "per_stream_decode_tps": [r.get("decode_tps") for r in res if r],
            "per_stream_tokens": [r.get("tokens") for r in res if r],
            "ttft": [r.get("ttft_s") for r in res if r],
            "max_gap_ms": [r.get("max_gap_ms") for r in res if r],
            "errors": [r.get("error") for r in res if r and r.get("error")],
        }
        rows.append(row)
        print(json.dumps(row), flush=True)
    return rows


def run_stalls(a):
    # two background streams; inject 6k then 23k prompts mid-decode
    bg = [None, None]
    marks = [[], []]
    lock = threading.Lock()
    started = [threading.Event(), threading.Event()]
    got30 = [threading.Event(), threading.Event()]

    def cb(i):
        def f(now, count):
            with lock:
                marks[i].append(now)
            if count == 1:
                started[i].set()
            if count >= 30:
                got30[i].set()
        return f

    def bg_worker(i):
        bg[i] = stream_chat(a.url, a.model, msg(TOPICS[i]), a.max_tokens, a.api_key, on_token=cb(i))

    ths = [threading.Thread(target=bg_worker, args=(i,)) for i in range(2)]
    for t in ths:
        t.start()
    started[0].wait(120)
    started[1].wait(120)
    got30[0].wait(180)
    got30[1].wait(180)

    def inject(n_words, label, salt):
        pr = filler(n_words, salt=salt) + "\n\nIn two sentences, say what that passage is about."
        m = [{"role": "user", "content": pr}]
        t_inj = time.monotonic()
        r = stream_chat(a.url, a.model, m, 48, a.api_key)
        t_end = time.monotonic()
        return {"label": label, "t_inj": t_inj, "t_end": t_end,
                "ttft_s": r["ttft_s"], "tokens": r["tokens"], "total_s": r["total_s"],
                "error": r["error"], "stats_prompt_tokens": (r.get("stats") or {}).get("prompt_tokens")}

    i6 = inject(8000, "6k", 1)
    i23 = inject(30000, "23k", 2)
    for t in ths:
        t.join()
    out = {"mode": "stalls", "max_tokens": a.max_tokens, "injections": [{k: v for k, v in i.items() if k not in ("t_inj", "t_end")} for i in (i6, i23)],
           "bg": []}
    inj_start = i6["t_inj"]
    inj_end = i23["t_end"]
    for i in range(2):
        r = bg[i] or {}
        ts = marks[i]
        # rate during injection: tokens emitted in [inj_start, inj_end] / duration
        during = [t for t in ts if inj_start <= t <= inj_end]
        during_s = max(1e-6, min(inj_end, (ts[-1] if ts else inj_end)) - max(inj_start, (ts[0] if ts else inj_start)))
        gaps = [(ts[j] - ts[j - 1]) for j in range(1, len(ts))]
        gaps_inj = [(during[j] - during[j - 1]) for j in range(1, len(during))]
        out["bg"].append({
            "tokens": r.get("tokens"), "decode_tps": r.get("decode_tps"), "ttft_s": r.get("ttft_s"),
            "max_gap_ms_all": round(max(gaps) * 1000, 1) if gaps else None,
            "max_gap_ms_during_inject": round(max(gaps_inj) * 1000, 1) if gaps_inj else None,
            "tokens_during_inject": len(during),
            "tps_during_inject": round(len(during) / during_s, 1) if during else None,
            "error": r.get("error"),
        })
    print(json.dumps(out), flush=True)
    return [out]


def run_ttft(a):
    rows = []
    for size in [int(x) for x in a.sizes.split(",")]:
        pr = filler(size, salt=3) + "\n\nIn two sentences, say what that passage is about."
        m = [{"role": "user", "content": pr}]
        first = stream_chat(a.url, a.model, m, 48, a.api_key)
        follow = stream_chat(a.url, a.model, m + [{"role": "assistant", "content": "ok."}, {"role": "user", "content": "Say DONE."}], 32, a.api_key)
        row = {"mode": "ttft", "prompt_words": size, "first": {k: v for k, v in first.items() if k not in ("times", "first_mono", "last_mono", "start_mono", "end_mono")},
               "followup": {k: v for k, v in follow.items() if k not in ("times", "first_mono", "last_mono", "start_mono", "end_mono")}}
        rows.append(row)
        print(json.dumps(row), flush=True)
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--mode", choices=["sweep", "stalls", "ttft"], required=True)
    ap.add_argument("--streams", default="1,2,3,4,6")
    ap.add_argument("--max-tokens", type=int, default=512)
    ap.add_argument("--sizes", default="8000,30000")
    ap.add_argument("--api-key", default="")
    ap.add_argument("--reasoning-effort", default="")
    ap.add_argument("--enable-thinking", default="")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    if a.reasoning_effort:
        BODY_EXTRA["reasoning_effort"] = a.reasoning_effort
    if a.enable_thinking:
        BODY_EXTRA["enable_thinking"] = a.enable_thinking.lower() in ("1", "true", "yes")
    fn = {"sweep": run_sweep, "stalls": run_stalls, "ttft": run_ttft}[a.mode]
    rows = fn(a)
    if a.out:
        with open(a.out, "a") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    sys.exit(main())
