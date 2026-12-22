# studio_llm role

Installs and converges the Studio local-inference lane: one Qwen4-35B-A3B server per Mac Studio on `:52600`
(OpenAI-compatible), plus the watchdog canary, the rig-first guard (Studio 2), the LAN route guard and the
start wrapper. Deploy with `ansible-playbook ansible/deploy_studio_llm.yml`; read the operating/measurement notes in
`docs/studio-llm-lanes.md`.

## Backends (`studio_llm_backend`)

| value | server | model id | notes |
|---|---|---|---|
| `fork` (default) | `mlx_vlm.server` from the pinned `adurham/mlx-vlm` release (`v0.8.3+adurham.9`) + MTP drafter | `/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp` | existing path; all fork templates render byte-for-byte as before |
| `exo` | exo single-node from `~/repos/exo-qwen4-mtp` (`tools_qwen4/run_single_node.sh`, no MTP) using `~/repos/exo/.venv/bin/python` + `PYTHONPATH=<checkout>/src:<checkout>/mlx-lm` | `mlx-community/Qwen4-35B-A3B-oQ8e-mtp.REAL` (weights dir `~/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp.REAL`) | installs `~/bin/studio-exo-llm.sh`; `~/bin/studio-llm.sh` becomes a shim to it |

Common to both: `~/bin/studio-llm-start.sh` (cron self-ssh start), lock `~/.exo/studio-llm.lock`, hold
`~/.exo/hold-local-llm`, log `~/Library/Logs/studio-llm.log`, other-lane guard on ports 52415/52416, wired limit,
route guard. The exo backend uses its own ports/namespace per Studio (`--zenoh-port 52614 --discovery-port 52613`,
`QWEN4_HOME_S1` / `QWEN4_HOME_S2`), disjoint from the DeepSeek cluster lane (`:52415` API / `:52414` / `:52413`).

### Switching to exo (prepared, not applied by default)

1. Preflight on each Studio (the role checks these before templating):
   `~/repos/exo-qwen4-mtp` checkout with `src/exo`, `mlx-lm/mlx_lm` and the Qwen4 card; `~/.repos` weights at
   `~/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp.REAL` (the original directory kept next to the fork's
   ple-view symlink); `~/repos/exo/.venv/bin/python`; `~/repos/exo/dashboard/build/index.html`.
2. Converge: `ansible-playbook ansible/deploy_studio_llm.yml -e studio_llm_backend=exo` (never restarts by itself).
3. Restart in a quiet window: add `-e studio_llm_do_restart=true` (per host with `--limit studio-1` first).
   The restart stops the fork lane (`pkill mlx_vlm.server.*52600`), starts `~/bin/studio-llm.sh` (exo),
   creates the instance via `GET /instance/placement` -> `POST /instance` (retrying "Waiting for the nodes to
   report their memory"), waits for the runner Ready, warms up, verifies, and rolls back to `.prev` on failure.
4. Wire Hermes: `/usr/bin/python3 ~/.hermes/scripts/dsv41/ops/wire_exo_home.py` (backup + parse check; switches
   studio-mlx/studio-mlx-2 model ids to the exo id; both providers already declare `request_class_header: X-MLX-Class`).

Fork-only settings (`studio_llm_ple_offload`, `studio_llm_env` / `MLX_VLM_*`, `studio_llm_admission_max_inflight`,
`studio_llm_max_seqs`, drafter, fork release) are ignored when `studio_llm_backend=exo`; exo uses
`studio_llm_exo_env_base` + `studio_llm_exo_max_concurrent` (default 6; measured 101 tok/s at 3 streams, 143 at 6).

### Operating the exo launcher

    ~/bin/studio-exo-llm.sh            # start if not serving (lock/hold/rig/other-lane guarded)
    ~/bin/studio-exo-llm.sh --health   # 0 iff model listed AND a resident instance's runners are Ready/Running
    ~/bin/studio-exo-llm.sh --status
    ~/bin/studio-exo-llm.sh --stop     # API DELETE /instance, then SIGTERM/Wait/SIGKILL on --api-port 52600 only
    DRY_RUN=1 ~/bin/studio-exo-llm.sh  # preflight + plan, no network, no files touched

`~/bin/studio-llm.sh` is a shim to `studio-exo-llm.sh`, so the cron watchdog, `dsv-mode`/`dsv41` quiesce-restore
and the broker keep working unchanged.

### Known gaps when on exo

* Monitoring collectors (`ansible/files/workstation/studio-llm-probe.py`, `local_lane_report.py`) and the alert rules
  are dual-backend: fork `/health` + log lines; exo `/state` + `/v1/models` + `/metrics` + `warming up`/`deferring task`
  log lines. Exo has no HTTP-404 counter, per-request queue wait / interactive-background split, TTFT histogram or
  admission-refusal middleware, so `http_404*`, `interactive_*`, `background_requests_6h`, `prefill_big_seconds` are
  omitted on exo and `admission_refused*` is 0; see `docs/studio-llm-lanes.md` for the full field mapping and the
  snapshot-based 6 h windows. A live verification pass against a running exo home lane is still required after the flip.
* `studio_llm_admission_max_inflight` (503 at_capacity admission cap) is fork-only; exo enforces
  `EXO_MAX_CONCURRENT_REQUESTS` with the priority queue instead of refusing labelled work at the cap.
* exo's wire vocabulary for `reasoning_effort` is none/minimal/low/medium/high/xhigh; "off" is not valid.
  Hermes aux/role configs use none/low/high/xhigh (and max is clamped to xhigh by exo), so no change is needed, but
  hand-written probes must use `none` (the exo canary and verify do).
