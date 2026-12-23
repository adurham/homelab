# studio_llm role

Installs and converges the Studio local-inference lane: Qwen4-35B-A3B on the Mac Studios, OpenAI-compatible on `:52600`,
plus the watchdog canary, the rig-first guard (Studio 2), the LAN route guard and the start wrapper. Deploy with
`ansible-playbook ansible/deploy_studio_llm.yml`; read the operating/measurement notes in `docs/studio-llm-lanes.md`.

## Backends (`studio_llm_backend`)

| value | server | model id | notes |
|---|---|---|---|
| `fork` (default) | `mlx_vlm.server` from the pinned `adurham/mlx-vlm` release (`v0.8.3+adurham.9`) + MTP drafter | `/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp` | existing path; all fork templates render byte-for-byte as before |
| `exo` | ONE 2-node exo **cluster** from `~/repos/exo-next` (no MTP), with that directory's own venv + `PYTHONPATH=<checkout>/src:<checkout>/mlx-lm` | `mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL` (weights dir `~/.exo/models/mlx-community--Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL`) | installs `~/bin/studio-exo-llm.sh` (role-aware); `~/bin/studio-llm.sh` becomes a shim to it |

Common to both: `~/bin/studio-llm-start.sh` (cron self-ssh start), lock `~/.exo/studio-llm.lock`, hold
`~/.exo/hold-local-llm`, log `~/Library/Logs/studio-llm.log`, other-lane guard on ports 52415/52416, wired limit,
route guard.

## Exo cluster (`studio_llm_backend: exo`)

The home lane is ONE cluster spanning both Studios, with ONE namespace and ONE API/provider:

| host | `studio_llm_exo_role` | `studio_llm_exo_tailscale_ip` | peer (`EXO_DISCOVERY_UNICAST_PEERS`) | exo command |
|---|---|---|---|---|
| `studio-1` | `master` | `100.91.246.26` | `100.66.38.13:52613` | `-m exo -v --force-master --offline --api-port 52600 --zenoh-port 52614 --discovery-port 52613 --namespace QWEN4_HOME` |
| `studio-2` | `worker` | `100.66.38.13` | `100.91.246.26:52613` | `-m exo -v --no-api --offline --api-port 52600 --zenoh-port 52614 --discovery-port 52613 --namespace QWEN4_HOME` |

* Namespace is cluster-wide `QWEN4_HOME` (was `QWEN4_HOME_S1`/`QWEN4_HOME_S2` per Studio), disjoint from the DeepSeek
  cluster lane (`:52415` API / `:52414` zenoh / `:52413` discovery).
* The worker keeps `--api-port 52600` in argv. With `--no-api` it has no public API there, only the cluster's own routes: the
  master's API sends it the requests for its model on that port, over Tailscale. `--stop`, the rig guard and the dsv41
  quiesce find both nodes by the same `pgrep` pattern (`[-]m exo .*--api-port 52600`).
* **Discovery MUST use the Tailscale IPs, not the LAN IPs.** macOS 26/27 TCC blocks local-subnet traffic from
  nohup/detached processes; LAN discovery produced split-brain (both nodes elected themselves master,
  `nodeIdentities=1`). With Tailscale IPs `/state` shows `nodeIdentities=2` within ~15 s.
* The master launcher waits for 2 nodes, then places **2 instances of the pinned model on DISTINCT nodes** (`GET
  /instance/placement` min_nodes=1 -> `POST /instance`, retrying "Waiting for the nodes to report their memory"; a
  placement that lands on an already-used node is refused and retried; failed/duplicate/extra instances are deleted
  and re-placed), waits until both instances' runners are `RunnerReady`/`RunnerRunning`, verifies `/v1/models`, and only
  then exits 0. `--health` prints `ready: model=<id> instances=2 runners=2 cluster_nodes=2` only when the master API
  has the model listed and 2 ready instances on 2 distinct nodes; on the worker `--health` also requires the local
  exo process to be alive and queries the master API (`studio_llm_exo_master_api`, default
  `http://192.168.86.77:52600`).
* Cold start works in EITHER order (worker first then master, or both concurrently): the worker beacon retries forever;
  the worker launcher waits (bounded by `studio_llm_exo_ready_timeout`) for the master API to show the ready cluster,
  and if that wait times out its exo process stays up so the watchdog re-attaches once the master is ready.
* Prefix cache: the master places every instance with `maxPrefixSessions` = `studio_llm_exo_max_prefix_sessions`
  (default 8 finished prompts per Studio, 0 = no limit). The least recently used goes first, and before all others the
  watchdog's health check, which asks for `service_tier: flex`. An instance keeps the limit it was placed with until it
  is placed again. Read it with
  `curl -s http://192.168.86.77:52600/state | jq '.instances[][].maxPrefixSessions'`; the master's launcher logs it too
  (`instances READY: ... max_prefix_sessions=8,8`).
* Stamp `~/llm/run/stamp.json` records `role`, `cluster`, `namespace`, `peers` (verify-exo checks them plus the env
  and command-line flags per role).

### Switching to exo cluster (prepared, not applied by default)

1. Preflight on each Studio (the role checks these before templating): `~/repos/exo-next` checkout with `src/exo`,
   `mlx-lm/mlx_lm` and the Qwen4 card; weights at
   `~/.exo/models/mlx-community--Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL`; `~/repos/exo-next/.venv/bin/python`;
   `~/repos/exo-next/dashboard/build/index.html`.
2. Converge (never restarts by itself): `ansible-playbook ansible/deploy_studio_llm.yml -e studio_llm_backend=exo`
   (the read-only verify fails on drift while the old lane is live: that is the "restart needed" signal).
3. Restart in a quiet window: `ansible-playbook ansible/deploy_studio_llm.yml -e studio_llm_backend=exo
   -e studio_llm_do_restart=true -e studio_llm_serial=2`. **`serial=2` matters on the first cluster cutover** (from two
   separate single-node lanes): master and worker stop and start in the same batch so the master launcher finds its
   worker instead of waiting on the old namespace. The restart stops both nodes, starts `~/bin/studio-llm.sh` on each
   (order-independent), waits for the master health, warms up, verifies, and rolls back to `.prev` on failure.
4. Wire Hermes: `/usr/bin/python3 ~/.hermes/scripts/dsv41/ops/wire_exo_cluster.py` (backup + parse check; collapses
   `studio-mlx` + `studio-mlx-2` to ONE `studio-mlx` pointing at `http://192.168.86.77:52600/v1` with
   `request_class_header: X-MLX-Class` and the exo model id). Use `--check` first; reload Hermes afterwards.
   `wire_exo_home.py` is kept for the intermediate single-node exo step; `wire_exo_cluster.py` supersedes it.

Fork-only settings (`studio_llm_ple_offload`, `studio_llm_env` / `MLX_VLM_*`, `studio_llm_admission_max_inflight`,
`studio_llm_max_seqs`, drafter, fork release) are ignored when `studio_llm_backend=exo`; exo uses
`studio_llm_exo_env_base` + `studio_llm_exo_max_concurrent` (default 6; measured 101 tok/s at 3 streams, 143 at 6).
Legacy single-node mode is still available with `-e studio_llm_exo_role=single` (no peers, one instance).

### Operating the exo launcher

    ~/bin/studio-exo-llm.sh            # start/adopt this node (master waits for 2 nodes + places 2 instances; worker --no-api)
    ~/bin/studio-exo-llm.sh --health   # 0 iff master API has the pinned model + 2 ready instances on 2 distinct nodes (worker: local pid alive too)
    ~/bin/studio-exo-llm.sh --status   # role, cluster, namespace, peers, processes, health
    ~/bin/studio-exo-llm.sh --stop     # master API DELETE /instance, then SIGTERM/Wait/SIGKILL on --api-port 52600 only
    DRY_RUN=1 ~/bin/studio-exo-llm.sh  # preflight + plan (role-specific command), no network, no files touched

`~/bin/studio-llm.sh` is a shim to `studio-exo-llm.sh`, so the cron watchdog, `dsv-mode`/`dsv41` quiesce-restore
and the broker keep working unchanged. `--stop` stops only this node; quiesce/restore stops/starts both nodes.

### Known gaps when on exo

* Monitoring collectors (`ansible/files/workstation/studio-llm-probe.py`, `local_lane_report.py`) and the alert rules
  are dual-backend: fork `/health` + log lines; exo cluster single master API `/state` + `/v1/models` + `/metrics`
  + `warming up`/`deferring task` log lines. Per-node `up` = cluster ready (2 ready instances on 2 distinct nodes from
  the master `/state`) AND the node's ssh probe shows its exo process; worker `studio-2` has no local API but stays
  `up=1` in a healthy cluster. Exo has no HTTP-404 counter, per-request queue wait / interactive-background split,
  TTFT histogram or admission-refusal middleware, so `http_404*`, `interactive_*`, `background_requests_6h`,
  `prefill_big_seconds` are omitted on exo and `admission_refused*` is 0; see `docs/studio-llm-lanes.md` for the full
  field mapping and the snapshot-based 6 h windows. A live verification pass against the running cluster is still
  required after the flip.
* `studio_llm_admission_max_inflight` (503 at_capacity admission cap) is fork-only; exo enforces
  `EXO_MAX_CONCURRENT_REQUESTS` with the priority queue instead of refusing labelled work at the cap.
* exo's wire vocabulary for `reasoning_effort` is none/minimal/low/medium/high/xhigh; "off" is not valid.
  Hermes aux/role configs use none/low/high/xhigh (and max is clamped to xhigh by exo), so no change is needed, but
  hand-written probes must use `none` (the exo canary and verify do).
