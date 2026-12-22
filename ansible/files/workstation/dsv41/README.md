# dsv41 — workstation ops layer for the DeepSeek-V4.1-Flash-1214 default lane (`dsv-mode`)

The scripts on `amd-workstation` that time-share the two Mac Studios between the Qwen4 lanes and the
resident DeepSeek-V4.1-Flash-1214 cluster lane (TP=2 over RDMA, uncensor hook ON), and keep it up as
the default lane (`keep`). Live copies live under `~/.hermes/scripts/dsv41/` and `~/.hermes/bin/`;
this directory is canonical — edit here, commit, deploy with `install.sh`.

## Layout (mirrors the live paths)

| path | what |
|---|---|
| `dsv_mode.sh` | `dsv-mode on\|off\|status\|keep [off]\|rearm\|renew` (symlink `~/.hermes/bin/dsv-mode`) |
| `dsv_mode_idle.sh` | idle/lane-died watcher (transient unit `dsv-mode-idle`) |
| `extend_deadman.sh` | lengthen the cap in all three places (mode.json, workstation timer, both Studio cron guards) |
| `aux_pin.py` | pin `background_review` / `memory_extraction` to hosted DeepSeek while Qwen4 is paused (`--revert` restores byte for byte) |
| `m0/` | what `dsv_mode.sh` sources and pushes: `r1_env.sh`, `r1_quiesce.sh`, `r1_launch.sh`, `r1_restore.sh`, `r1_rigwatch.sh`, `r1_ping.py`, `r1_replay.py`, `stream_probe.py`, `stream_compare.py`, `piecrust_edit.npz` (uncensor hook), `remote/` (helpers scp'd to both Studios) |
| `depth/dsv_deadline.py` | seconds left on the cap (`extend_deadman.sh` prints it) |
| `ops/` | guarded per-task helpers: `mem_snapshot.sh`, `disk_inspect.sh`, `qwen_inventory.sh`, `rm_old_qwen.sh`, `rm_repack.sh`, `tap_archive.sh`, `drafter_to_vault.sh`, `nocache_cat.py`, `wire_exo_cluster.py` (cluster cutover, supersedes `wire_exo_home.py`), `wire_exo_home.py` |
| `bin/s1` | ssh wrapper for Studio 1 (`~/.hermes/bin/s1`; `extend_deadman.sh` runs it) |
| `systemd/dsv-mode-keep.{service,timer}` | persistent user timer: daily 04:30 + 3 min after boot → `dsv_mode.sh renew` (re-arms missing watchers, keeps the hand-back date 96 h ahead while keep is on) |

## Deploy

    ./install.sh --check    # diffs the live copies against this dir, touches nothing (exit 1 on drift)
    ./install.sh            # copies to the live paths, daemon-reload, enable --now the keep timer, runs renew

`m0/`, `depth/` and `ops/` are rsynced with `--delete`: the live dirs hold exactly what ships here.
After deploying a change to a watcher script (`dsv_mode_idle.sh`, `m0/r1_rigwatch.sh`) re-arm the
watchers — they are long-running bash processes that read their script incrementally:

    systemctl --user stop dsv-mode-idle.service dsv-mode-rig.service && systemctl --user start dsv-mode-keep.service

## Session persistence across unload/reload (park/restore)

`r1_launch.sh` starts every lane with `EXO_DSV41_CKPT=1 EXO_DSV41_CKPT_IDLE_S=20 EXO_DSV41_SHUTDOWN_PARK=1`:
the engine writes the full conversation state (window ring, compressed KV, index keys, compressor carry,
engram-id history, DSpark draft windows, rewind checkpoints, anchor logits + token ids) to
`~/.exo/dsv41_park/` on each Studio 20 s after a turn (min delta 2048 rows) and on the graceful SIGTERM of
`dsv-mode off`. A relaunched lane whose request extends a parked token history restores that generation from
SSD (cluster-coordinated, build-fingerprint gated) and prefills only the new rows — no cold re-prefill.
`dsv-mode off` must therefore keep using the graceful helper (escalation to SIGKILL skips the shutdown park;
the last idle checkpoint is the fallback). The store is on by default (`EXO_DSV41_PARK=0` disables); defaults
12 GB / 4096 min tokens / 64 entries; newest two generations per conversation.

## Residency broker (home = Qwen4; DeepSeek on demand)

`broker/dsv_broker.py` (user service `dsv-broker.service`, `0.0.0.0:52420`) is the M0 residency broker:
Qwen4 stays resident on both Studios; a DeepSeek window is leased and closed again, and the broker keeps
the Hermes aux pin in step (`aux_pin.py` hosted while a window is open/swapping, `--revert` when Qwen4 is
home). The Qwen4 health probe accepts both backend servers on :52600: the fork has no `/state` endpoint, so
`/v1/models` 200 is its signal; the exo home lane is ONE 2-node cluster behind the Studio 1 master API
(`http://192.168.86.77:52600`, worker Studio 2 runs `--no-api`), so its `/state` must show >=2 ready instances
on >=2 distinct nodes (`exo_home_ready`, `qwen_lane_up`). `q4_state.py`/`q4_up` do the same for the dsv41
helpers; both node numbers report the same logical cluster lane. `aux_pin.py --revert` points all 7 aux tasks
at the ONE `studio-mlx` provider and the master API `http://192.168.86.77:52600/v1`.

    GET  http://192.168.86.19:52420/status          # state, deepseek up?, qwen up?, window
    curl -s -X POST http://192.168.86.19:52420/window/open -d '{"idle_min":60,"max_hours":8}'   # lease a window (blocks 4-15 min)
    curl -s -X POST http://192.168.86.19:52420/window/release                                    # close now -> Qwen4 home
    # chat client: POST http://192.168.86.19:52420/v1/chat/completions while a window is open;
    # 503 {"error":"deepseek_window_closed"} when Qwen4 is home (DSV_BROKER_AUTO_OPEN=1 would open on request)

The window closes by itself through the idle watcher (`idle_min` without a request) or the cap
(`max_hours`); the broker's reconciler notices and reverts the aux pin. Swap cost is the dsv-mode
stop/start (5-15 min each way until exo's in-process unload/reload M1-M2 lands).

**Warm path (2026-12-21, M2):** the exo cluster process now stays alive (idle, zero instances) while
Qwen4 is home. `dsv-mode status` shows `now: exo-idle`; `dsv-mode on` then places DeepSeek on the running
cluster with `POST /instance/swap` (no cluster launch), and `dsv-mode off` unloads via `DELETE /instance`
(park-on-delete), waits for instances=0 and min `nodeMemory.ramAvailable` >= 60 GiB, then runs
`r1_restore.sh --keep-exo` (Qwen4 back, exo untouched). `r1_restore --keep-exo` leaves `start_cluster.sh`
alive on purpose: with `EXO_LAUNCH_HOLD_SESSION=1` it holds the ssh sessions the jaccl Thunderbolt channel
needs (killing it left exo alive but unable to connect). `studio-llm.sh` refuses to start Qwen4 only when
an instance is resident (or the API state is unreadable), not merely because the idle API listens on 52415.
Measured: warm close 17 s; warm open = drain wait (Qwen4 idle 90 s) + swap place 124-334 s (weight page
cache warm vs cold) + hook check.

## Exo home cluster (qwen4-full, no MTP)

The home lane on both Studios can be served by ONE 2-node exo cluster instead of the mlx-vlm fork (or two
single-node exo lanes); the ansible role `studio_llm` selects it with `studio_llm_backend: exo` (default stays
`fork`). Studio 1 is the master/API (`--force-master`), Studio 2 is the worker (`--no-api`, `--api-port 52600`
kept in argv so pgrep/stop patterns match); namespace `QWEN4_HOME`; discovery peers are the Tailscale IPs. The
wire protocol is unchanged for dsv41: same `~/bin/studio-llm.sh` entry point (a shim to
`~/bin/studio-exo-llm.sh`), same `~/.exo/hold-local-llm` hold file and `studio-llm.lock`, same port `:52600`
on the master only. Only the model id changes: `mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL` (the fork path
`/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp` is retired).
`q4_state.py verdict` requires 2 ready instances on 2 distinct nodes; `q4_state`/`q4_up`/`q4_model_id` in
`m0/r1_env.sh` read only the master API (`http://192.168.86.77:52600`, fork fallback to `/v1/models`).
`stop_qwen4.sh`, `idle_age.sh` and the Studio-side shutdown/guard helpers accept both `mlx_vlm.server` and
`python -m exo ... --api-port 52600` and never touch the DeepSeek cluster lane on :52415. `r1_quiesce` stops
both nodes; `r1_restore` starts worker then master via the shim (order-independent) and waits master health
(2 ready instances) + generation. The DeepSeek window flow is unchanged.

Before aux calls ride the exo cluster, run `/usr/bin/python3 ~/.hermes/scripts/dsv41/ops/wire_exo_cluster.py`
(see `--check` first): it collapses `studio-mlx` + `studio-mlx-2` to ONE `studio-mlx` provider at
`http://192.168.86.77:52600/v1` with `request_class_header: X-MLX-Class`, rewrites every `studio-mlx-2`
reference (aux tasks, session_search, model_map options), rewrites Studio `:52600` base URLs and the model id
to `mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL`, dedupes identical model_map options, and backs up +
parse-checks `~/.hermes/config.yaml`. `ops/wire_exo_home.py` is kept for the intermediate single-node exo step;
`wire_exo_cluster.py` supersedes it. Do not apply before the Studios serve the exo cluster.

## What the lane is

One request at a time, ~491K tokens of context, ~35 tok/s decode at 491K, ~324 tok/s prefill of a new
turn; the endpoint is `http://192.168.86.77:52415/v1/chat/completions`, model
`LibertAIDAI/DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw`. `keep` ends on `dsv-mode off`, `dsv-mode keep off`,
a game rig or console/Screen Sharing on Studio 2, a dead lane (3 failed checks → idle watcher hands back
to Qwen4), or ~4 days without a renewal (the Studio-local cron guards). Operating notes and the full
setup record: `/mnt/vault/dsv41-1214-4bit/evidence/dsv-mode-default-20261220/` and the
`mac-studio-llm-serving` skill.

The experiment/probe scripts that lived beside these on the workstation (depth probes, r1 window
tooling, m0 studies, lab, ple) were snapshotted to `adurham/exo` `bench/dsv41_scripts_20261221/`
(branch `stream/engine-20261217`) on 2026-12-21.
