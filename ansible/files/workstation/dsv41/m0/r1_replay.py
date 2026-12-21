#!/usr/bin/env python3
"""Replay the R1 corpus against the live cluster lane and log per-request timings.

Stdlib only. Two modes:
  bench  no tracing; timings only (the baseline numbers).
  trace  flips <flagdir>/ENABLE on BOTH Studios around every request and records the
         byte offsets of each rank's trace file before/after, so the simulator can slice
         exactly the records one request produced.

Per request it logs: prompt tokens (server usage when present, else the corpus estimate),
completion tokens, TTFT, decode tok/s (from first to last streamed token, usage-corrected),
finish reason, and (trace mode) the offsets. A chain's first request is a cold prefill; the
rest extend it and are served from the prefix cache when the lane has one.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import http.client
import json
import os
import subprocess
import sys
import time
import urllib.parse

SYSTEM = (
    "You are an engineering agent working through a long task with tools. The transcript so far "
    "is below as chat turns: tool results arrive as user turns. Continue the work."
)


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


def build_messages(chain: dict, k: int, salt: str = "") -> list[dict]:
    # the nonce leads the prompt, so a new salt makes the whole chain a cache miss again (cold prefill)
    nonce = chain["nonce"] + (f"-{salt}" if salt else "")
    msgs = [{"role": "system", "content": f"[run {nonce}] {SYSTEM}"}]
    for b in chain["blocks"][: chain["cuts"][k]]:
        msgs.append({"role": b["role"], "content": b["text"]})
    return msgs


def chat_stream(api: str, model: str, messages: list[dict], max_tokens: int, effort: str | None,
                timeout: float) -> dict:
    u = urllib.parse.urlparse(api)
    body = {"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": 0.0,
            "stream": True, "stream_options": {"include_usage": True}}
    if effort:
        body["reasoning_effort"] = effort
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    t0 = time.perf_counter()
    res: dict = {"error": None, "ttft_s": None, "decode_s": None, "chunks": 0, "usage": None,
                 "finish": None, "text": "", "reasoning_chars": 0, "content_chars": 0, "ts": []}
    try:
        conn.request("POST", "/v1/chat/completions", json.dumps(body), {"Content-Type": "application/json"})
        r = conn.getresponse()
        if r.status != 200:
            res["error"] = f"HTTP {r.status}: {r.read()[:300]!r}"
            return res
        t_first = t_last = None
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                ev = json.loads(data)
            except Exception:  # noqa: S112  # skip a keep-alive / non-JSON SSE line
                continue
            if ev.get("usage"):
                res["usage"] = ev["usage"]
            for ch in ev.get("choices") or []:
                d = ch.get("delta") or {}
                rc, cc = d.get("reasoning_content") or "", d.get("content") or ""
                piece = cc or rc
                if piece:
                    now = time.perf_counter()
                    if t_first is None:
                        t_first = now  # first non-empty reasoning, content or answer delta (a role-only chunk does not count)
                    t_last = now
                    res["chunks"] += 1
                    res["reasoning_chars"] += len(rc)
                    res["content_chars"] += len(cc)
                    if len(res["ts"]) < 4000:
                        res["ts"].append(round(now - t0, 3))
                    if len(res["text"]) < 240:
                        res["text"] += piece
                if ch.get("finish_reason"):
                    res["finish"] = ch["finish_reason"]
        if t_first is not None:
            res["ttft_s"] = t_first - t0
            res["decode_s"] = (t_last - t_first) if t_last else 0.0
        res["wall_s"] = time.perf_counter() - t0
    except Exception as e:  # noqa: BLE001
        res["error"] = repr(e)
        res["wall_s"] = time.perf_counter() - t0
    finally:
        conn.close()
    return res


def ssh(cmd_prefix: list[str], remote: str, timeout: float = 25) -> str:
    p = subprocess.run(cmd_prefix + [remote], capture_output=True, text=True, timeout=timeout)
    return p.stdout.strip()


def offsets(hosts: list[list[str]], flagdir: str) -> dict:
    """{filename: size} across both Studios (rank files live on different hosts)."""
    out: dict = {}
    def one(h):
        txt = ssh(h, f"stat -f '%N %z' {flagdir}/trace_rank*.bin {flagdir}/tap_rank*.bin 2>/dev/null")
        return txt
    with cf.ThreadPoolExecutor(len(hosts)) as ex:
        for txt in ex.map(one, hosts):
            for ln in txt.splitlines():
                parts = ln.rsplit(" ", 1)
                if len(parts) == 2 and parts[1].isdigit():
                    out[os.path.basename(parts[0])] = int(parts[1])
    return out


def set_flag(hosts: list[list[str]], flagdir: str, name: str, on: bool, content: str | None = None) -> None:
    """Flag files are polled for existence; the TAP flag also carries the prefill row stride as its content."""
    if on and content is not None:
        cmd = f"mkdir -p {flagdir} && printf '%s\\n' {content} > {flagdir}/{name}"
    else:
        cmd = f"mkdir -p {flagdir} && touch {flagdir}/{name}" if on else f"rm -f {flagdir}/{name}"
    with cf.ThreadPoolExecutor(len(hosts)) as ex:
        list(ex.map(lambda h: ssh(h, cmd), hosts))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--corpus", required=True)
    ap.add_argument("--out", required=True, help="directory for requests.jsonl")
    ap.add_argument("--mode", choices=("bench", "trace", "tap"), default="bench",
                    help="tap: hold <flagdir>/TAP (content = --tap-stride) around every request and record the tap files' sizes like trace mode does")
    ap.add_argument("--tap-stride", type=int, default=8, help="tap mode: every Nth row of a prefill chunk is recorded (decode rows always are)")
    ap.add_argument("--kinds", default="", help="comma list of kinds to run (default all)")
    ap.add_argument("--chains", default="", help="comma list of chain ids (overrides --kinds)")
    ap.add_argument("--limit-per-kind", type=int, default=0)
    ap.add_argument("--max-followups", type=int, default=99)
    ap.add_argument("--max-tokens", type=int, default=500)
    ap.add_argument("--effort", default=None)
    ap.add_argument("--timeout", type=float, default=2400)
    ap.add_argument("--ssh1", default="", help="ssh prefix for Studio 1 (trace mode), e.g. 'ssh -o BatchMode=yes user@host'")
    ap.add_argument("--ssh2", default="")
    ap.add_argument("--flagdir", default="~/exo-r1-traces")
    ap.add_argument("--label", default="")
    ap.add_argument("--salt", default="", help="appended to every chain nonce; a new salt forces cold prefills")
    ap.add_argument("--stop-at", type=float, default=0.0, help="epoch seconds: start no new request after this time")
    ap.add_argument("--hook", action="store_true", help="also hold <flagdir>/HOOK for the whole run (refusal-edit hook on)")
    a = ap.parse_args()

    chains = [json.loads(ln) for ln in open(a.corpus)]
    if a.chains:
        want = set(a.chains.split(","))
        chains = [c for c in chains if c["chain_id"] in want]
    elif a.kinds:
        want = set(a.kinds.split(","))
        chains = [c for c in chains if c["kind"] in want]
    if a.limit_per_kind:
        seen: dict = {}
        keep = []
        for c in chains:
            seen[c["kind"]] = seen.get(c["kind"], 0) + 1
            if seen[c["kind"]] <= a.limit_per_kind:
                keep.append(c)
        chains = keep
    os.makedirs(a.out, exist_ok=True)
    hosts = [h.split() for h in (a.ssh1, a.ssh2) if h]
    if a.mode in ("trace", "tap") and len(hosts) != 2:
        print("trace and tap mode need --ssh1 and --ssh2", file=sys.stderr)
        return 2
    flag_name = "TAP" if a.mode == "tap" else "ENABLE"
    if a.hook and hosts:
        set_flag(hosts, a.flagdir, "HOOK", True)
    outp = os.path.join(a.out, "requests.jsonl")
    n_req = sum(min(len(c["cuts"]), a.max_followups + 1) for c in chains)
    log(f"{len(chains)} chains, {n_req} requests, mode={a.mode}, label={a.label!r}")
    done = 0
    try:
        with open(outp, "a") as f:
            for c in chains:
                for k in range(min(len(c["cuts"]), a.max_followups + 1)):
                    if a.stop_at and time.time() > a.stop_at:
                        log("--stop-at reached: not starting any further request")
                        return 0
                    msgs = build_messages(c, k, a.salt)
                    rec = {"label": a.label, "chain": c["chain_id"], "kind": c["kind"], "k": k,
                           "est_prompt_tokens": c["cum_tokens"][k], "max_tokens": a.max_tokens,
                           "t_start": time.time()}
                    if a.mode in ("trace", "tap"):
                        rec["off_before"] = offsets(hosts, a.flagdir)
                        set_flag(hosts, a.flagdir, flag_name, True, str(a.tap_stride) if a.mode == "tap" else None)
                        time.sleep(1.0)  # both ranks re-read the flag on their first call after idle; this only removes ssh skew
                    res = chat_stream(a.api, a.model, msgs, a.max_tokens, a.effort, a.timeout)
                    if a.mode in ("trace", "tap"):
                        set_flag(hosts, a.flagdir, flag_name, False)
                        time.sleep(0.8)  # let both ranks see the flag drop before the next stat
                        rec["off_after"] = offsets(hosts, a.flagdir)
                    usage = res.get("usage") or {}
                    ptok = usage.get("prompt_tokens")
                    ctok = usage.get("completion_tokens")
                    rec["usage_ok"] = bool(ptok and ctok)
                    if not ctok:
                        ctok = res["chunks"]  # last resort; under speculative decoding a chunk can carry several tokens
                    est = c["cum_tokens"]
                    new_est = est[0] if k == 0 else est[k] - est[k - 1]
                    rec.update({"prompt_tokens": ptok, "completion_tokens": ctok, "chunks": res["chunks"], "cold": k == 0,
                                "new_tokens_est": new_est, "reasoning_chars": res["reasoning_chars"],
                                "content_chars": res["content_chars"],
                                "ttft_s": res["ttft_s"], "decode_s": res["decode_s"], "wall_s": res.get("wall_s"),
                                "finish": res["finish"], "error": res["error"], "head": res["text"][:160]})
                    if res["ttft_s"]:
                        # cold: the whole prompt is prefilled. warm: only the appended blocks are (if the prefix cache hit);
                        # prompt/TTFT on a warm request would credit the cached prefix to the GPU, so both are reported.
                        rec["prefill_tps_full"] = (ptok or est[k]) / res["ttft_s"]
                        rec["prefill_tps_new"] = new_est / res["ttft_s"]
                        rec["prefill_tps"] = rec["prefill_tps_full"] if k == 0 else rec["prefill_tps_new"]
                    if res["decode_s"] and ctok and ctok > 1:
                        rec["decode_tps"] = (ctok - 1) / res["decode_s"]
                    with open(os.path.join(a.out, "streams.jsonl"), "a") as sf:  # per-chunk timestamps, for the raw record
                        sf.write(json.dumps({"chain": c["chain_id"], "k": k, "label": a.label, "ts": res["ts"]}) + "\n")
                    f.write(json.dumps(rec) + "\n")
                    f.flush()
                    done += 1
                    log(f"[{done}/{n_req}] {c['chain_id']} k={k} prompt~{ptok or rec['est_prompt_tokens']} "
                        f"ttft={res['ttft_s'] and round(res['ttft_s'], 1)}s "
                        f"decode={rec.get('decode_tps') and round(rec['decode_tps'], 1)} tok/s "
                        f"out={ctok} fin={res['finish']} err={res['error']}")
                    if res["error"]:
                        log("request failed; skipping the rest of this chain")
                        break
    finally:
        if hosts:
            set_flag(hosts, a.flagdir, "ENABLE", False)
            set_flag(hosts, a.flagdir, "TAP", False)
            if a.hook:
                set_flag(hosts, a.flagdir, "HOOK", False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
