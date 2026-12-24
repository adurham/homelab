# Studio local-LLM lanes: what runs, how it is monitored, what to do when it pages

Two Mac Studios (M4 Max, 128 GB) serve Qwen4-35B-A3B (oQ8e). The `fork` backend runs one `mlx_vlm.server` per Studio on `:52600`
(OpenAI-compatible). Since 2026-12-21 the role also carries an `exo` backend (`studio_llm_backend: exo`, default `fork`):
ONE 2-node exo **cluster** — Studio 1 master/API on `:52600`, Studio 2 worker `--no-api` — serving two Qwen4 instances (one per
Studio, placed on distinct nodes) behind the single Studio 1 API; namespace `QWEN4_HOME`, model id
`mlx-community/Qwen4-35B-A3B-oQ8e-mtp.REAL`, discovery over the Tailscale peers (LAN discovery split-brains). Built and
deployed by `ansible/roles/studio_llm` (`ansible/deploy_studio_llm.yml`); see `ansible/roles/studio_llm/README.md` and the
cluster `exo` section below.

| node | host | tailnet | role | rig guard | admission cap |
|---|---|---|---|---|---|
| `studio-1` | `macstudio-m4-1` | `100.91.246.26` | production lane (Hermes aux tasks, `jr-coder`) | off | **3** |
| `studio-2` | `macstudio-m4-2` | `100.66.38.13` | fan-out node (`local-tester`, `local-code-analyzer`); shares the Mac with the OOT / Bloodborne game rigs | **on** | **2** |

**Capacity rule (measured on Studio 2):** more than ~3 concurrent conversations per node collapses the prefix cache. 4 children gave a 23% cache
hit, 280 s queue wait and 46 s prefill per request; 2 children gave 95%, 10 s and 1.7 s. A node is not a bigger lane, it is 3 more slots.

## The LAN route guard (both Studios)

macOS now and then loses en0's connected `192.168.86` route (found 2026-12-16; both Studios had lost it). Symptom: `route -n get <any LAN host>`
prints `gateway: 192.168.86.1`, so every Studio->LAN packet hairpins through the Nest router. What that cost: RTT to LAN peers 20-60 ms (0.3 ms
healthy), Studio->workstation rsync 3-5 MB/s (37+ healthy), ssh/jaccl connections stalling 30-54 s, and the workstation's own internet downloads
crawling at ~8 MB/s instead of ~117 MB/s. `studio_llm_route_guard: true` (default) installs `~/bin/studio-route-guard.sh` plus a 5-minute cron on
each Studio. It bounces the Ethernet service with `networksetup` (no root), at most once per 30 minutes, and does nothing while
`~/.exo/hold-local-llm` exists (a cluster window). Log: `~/Library/Logs/studio-route-guard.log`. A bounce takes the link down for ~8 s; the Qwen4
server keeps running. To test it, delete the route (`sudo -n /sbin/route delete -net 192.168.86.0/24`, allowed without a password) and run the
script detached (`screen -dmS t /bin/bash ~/bin/studio-route-guard.sh`): it must report `repaired after ~8s`. `networksetup -setdhcp` alone does not
restore the route, and `launchctl submit` over ssh silently does nothing.

## The rig-first guard (Studio 2)

Game rigs always win. `studio_llm_rig_guard: true` installs, under `~/bin` on the Mac:

| piece | cadence | does |
|---|---|---|
| `studio-llm-rig-guard.sh` (cron) | every minute, polls every 5 s for ~55 s | on any rig signal (rig ports 707x/708x/7090, `Starlight`/`bb-probe`/`bbgpu-host`, a console login, or the check itself failing) writes `~/.exo/rig-hold` and stops the server; removes the hold after 600 s of quiet. Touches `~/.exo/rig-guard-tick` at the end of every completed poll. |
| launcher `studio-llm.sh` | boot + watchdog (5 min) | refuses to start while `rig-hold` exists, while any rig signal is present, or while the heartbeat is older than `studio_llm_rig_guard_max_tick_age` (420 s) or missing |
| `studio-llm-guard-deadman.sh` (cron) | every minute | heartbeat older than 420 s or missing and a server running: stop the server. Only ever stops the LLM server; never touches a rig process; never writes `rig-hold` |

Everything fails closed: an unreadable check counts as a rig, a dead guard cuts the lane. A hold older than 600 s of quiet means the guard is not
clearing it.

## Admission cap: a full node says "full" instead of queueing (Studio 1: 3, Studio 2: 2)

`studio_llm_admission_max_inflight` (per host, 0 = off) sets the fork's `MLX_VLM_ADMISSION_MAX_INFLIGHT`. At N generation requests in the server
(running + queued) a NEW request that Hermes labelled `normal` or `background` is refused at once: HTTP 503, `Retry-After: 3`, body
`code: at_capacity`. Interactive and unlabelled requests (a person, the canary) are never refused. Studio 2 runs 2: `MLX_VLM_INTERACTIVE_RESERVE=1`
leaves two slots open to background work anyway, and four children behind three slots gave a 280 s queue, 46 s prefills and a 23% cache hit
where two gave 10 s, 1.7 s and 95%. Studio 1 runs 3 (`v0.8.3+adurham.8`, deployed 2026-12-13), capping at its 3-slot boundary so a 4th request overflows cleanly to `ollama-cloud-team` instead of queueing.

Hermes retries a 503 three times (3 s apart, honouring `Retry-After`), then walks the role's `fallback_providers` chain (or `main-agent` for auxiliary tasks). That chain only
exists if each entry is a `{provider, model}` mapping: **a bare string (`- ollama-cloud`) is silently dropped**, and a child with no chain
dies with "add a backup provider". Every delegation option across `default` and all six lane profiles (`comma-pm`, `hub-pm`, `nest-pm`, `ps5-pm`, `shark-pm`, `switch-pm`) now uses `{provider, model}` mappings (`ollama-cloud-team` -> `nous`). `hermes fallback check --live` shows whether the primary chain entries work.

Measured 2026-12-11, the same 7 children twice (4 on Studio 2, 3 on Studio 1): with the cap on but no working fallback, 2 of the 4 Studio 2
children died (70 refusals from retry loops); with fallbacks repaired, **7 of 7 completed, 2 overflowed to cloud (nous), 5 stayed local, 7
refusals**, prefix-cache hit 94.5% (Studio 1) and 95.2% (Studio 2), mean prefill 1.2 s and 1.0 s, every test file valid against the reference module.

## Monitoring (collectors write metrics, Grafana alerts; nothing alerts from a script)

Everything runs on `amd-workstation` (the only box that reaches the tailnet) and lands in node_exporter's textfile directory.

| collector | cadence | file | metrics |
|---|---|---|---|
| `ansible/files/workstation/studio-llm-probe.py` (user timer `studio-llm-probe.timer`) | 1 min | `hermes_lane_probe.prom` | `hermes_lane_probe_*{node}`: `up`, `http_ok`, `ssh_ok`, `backend` (0 unknown, 1 fork, 2 exo), `rig_hold`, `hold_local`, `lane_held`, `rig_signal_age_seconds`, `guard_tick_age_seconds`, `server_procs`, `lock_present`, `admission_cap`, `admission_refused_total`, `in_flight`, `last_completed_age_seconds`, `timestamp_seconds`; exo-only `model_listed`, `exo_instances`, `exo_runners_ready`, `exo_runners_total`, `exo_runners_failed`, `exo_requests_total`, `exo_error_chunks_total`, `exo_tool_call_parse_failures_total`; Hermes-side `broken_fallback_warnings_15m`, `at_capacity_failures_15m` |
| `ansible/files/workstation/local_lane_report.py` (Hermes cron `local-lane-report`) | 6 h | `hermes_local_lane.prom` | `hermes_local_lane_*{node}`: latency, cache, 4xx/5xx, `admission_refused*`, reloads, disk, swap, report timestamp, `backend`; exo-only `tool_parse_failures[_6h]`, `queue_deferrals[_6h]`; `task_calls` is Hermes-side and has no node |

Both collectors detect the backend over HTTP on every poll: **fork** uses `GET /health` and the fork's structured log lines
(`Request completed`, `Prefill started`, `Decode completed`, `Loading model`); **exo** is ONE 2-node cluster behind the Studio 1
master API (the worker Studio 2 runs `--no-api`): the collectors read `GET /state`, `GET /v1/models` and `GET /metrics` **once
from the master** (`NODES[0]`; `LANE_PROBE_MASTER_URL` / `LOCAL_LANE_MASTER_IP` override). Cluster ready = the pinned model is
listed and master `/state` holds >=2 ready instances (every runner `RunnerReady`/`RunnerRunning`) on >=2 distinct nodes. Per
node, `up` = cluster ready AND that node's ssh state shows its exo process running (`server_procs > 0`): worker `studio-2` has
no local listener, so its `up` must not go 0 in a healthy cluster (it goes 0 when its worker process or the cluster is gone).
`backend`/`http_ok`/`exo_*` are cluster-wide values from the master repeated on each node label; every existing metric name and
label contract is unchanged. Exo counters come from the master's own Prometheus `GET /metrics` (`exo_generation_requests_total`,
`exo_chunk_events_total{kind=ErrorChunk}`, `exo_tool_call_parse_failures_total`, `exo_prefix_cache_hits_total{hit_kind}`,
`exo_generation_tps`/`exo_prompt_tps` histograms). Exo metrics that the fork derived from its log are mapped to the closest real exo counter and documented in
each metric's HELP: `http_500` = ErrorChunk events (exo writes no HTTP access log), `cache_hit_ratio` =
(partial+exact)/completed requests, decode/prefill = histogram quantiles (all completions/prompts), reloads = `warming up
inference for instance:` log lines. Exo has no HTTP-404 counter, no per-request queue wait / interactive vs background
split, no TTFT histogram and no admission-refusal middleware: `http_404*`, `interactive_wait_seconds_6h`,
`interactive_requests_6h`, `background_requests_6h`, `prefill_big_seconds` are omitted on exo (bars NO-DATA; those alerts
are fork-only) and `admission_refused*` is 0. Exo's `/metrics` counters are cumulative since the exo process started; the
report stores one snapshot per run (`~/.hermes/cache/local_lane_report_exo.json`) and computes the 24 h / 6 h windows as
real deltas, falling back to cumulative only when the exo process started inside the window and otherwise omitting the
windowed value. `last_completed_age_seconds` on exo is the age of the last `exo_generation_requests_total` advance
observed by the probe (seeded at first sight of a process). The probe's exo path reads `EXO_MAX_CONCURRENT_REQUESTS`
from the launcher env for `admission_cap` and counts Pending/Running generation tasks in `/state` for `in_flight`.

Install (both are repo copies; the live copies must match):

    install -m 0755 ansible/files/workstation/studio-llm-probe.py ~/bin/
    install -m 0644 ansible/files/workstation/studio-llm-probe.{service,timer} ~/.config/systemd/user/
    systemctl --user daemon-reload && systemctl --user enable --now studio-llm-probe.timer
    install -m 0755 ansible/files/workstation/local_lane_report.py ~/.hermes/scripts/     # the cron job runs it by name

Each metric name lives in exactly one file: two textfiles emitting the same name make node_exporter's textfile collector error out.

### Alerts (`scripts/gen_studio_llm_alert_rules.py` generates `roles/grafana/files/alerting_rules_studio_llm.yml`; deploy with `ansible/deploy_studio_llm_rules.yml`)

Group `studio-llm-lane` (every minute, from the probe):

| alert | fires when | notes |
|---|---|---|
| `studio_lane_blind_<node>` | no successful state read for 5 min | probe stopped, metrics not arriving, or the Mac unreachable. No data = alerting. |
| `studio_lane_down_<node>` | no ready model for 5 straight minutes **and** no rig hold / manual hold | a rig taking Studio 2 down on purpose is not an outage. An absent hold series fails safe (the alert still fires). Studio 1 critical, Studio 2 warning. |
| `studio_lane_guard_stale_studio_2` | guard heartbeat older than 5 min (critical) | the dead-man cuts the lane at 7 min |
| `studio_lane_hold_stuck_studio_2` | a hold 15 min past its last rig signal | the guard is not clearing it |
| `studio_lane_up_during_hold_studio_2` | server ready for 4 straight minutes while a hold is set (critical) | a rig is sharing the GPU with the server |
| `studio_lane_cap_refusal_storm_<node>` | >= 5 cap refusals/min in >= 3 of last 5 min | healthy burst overflow clears in 10-15 s; sustained refusals indicate broken fallbacks or heavy over-capacity fanout |
| `studio_lane_at_cap_wedged_<node>` | `in_flight >= admission_cap` and `last_completed_age >= 600 s` while `up == 1` (`for: 2m`) | node wedged at cap with zero completions |
| `studio_lane_broken_fallback` | `fallback_providers has no usable routes` in `agent.log` (last 15 min) | a role has malformed/bare-string `fallback_providers` |
| `studio_lane_at_capacity_terminal_failure` | delegated child ended with `at_capacity` error (last 15 min) | a child died on 503 instead of overflowing to cloud |

Group `studio-llm` (every 5 min, from the 6-hourly report): `report_stale_<node>` (9 h), `server_errors`, `model_refused`, `disk_low` (< 25 GB), `swapping` (muted
during a hold), and Studio 1 only: `reload`, `cache_misses`, `interactive_wait`, `slow_decode`. Studio 2 is excluded from those four on purpose: every
rig cycle is a model reload, a cold cache and a quiet window there. `aux_not_local` reads Hermes' own counters and has no node.

Grafana does not delete a provisioned rule that merely left the file: removals go in `RETIRED` in the generator (`deleteRules`).

## When it pages

* **`blind`** `systemctl --user status studio-llm-probe.timer` on the workstation, then `ssh <host> uptime`. Until it clears, every other lane alert for that node is blind.
* **`down` (Studio 2)** first `ssh macstudio-m4-2 'ls ~/.exo/rig-hold'`. Never start the server by hand next to a running rig. Then
  `tail ~/Library/Logs/studio-llm.log`; the watchdog restarts within 5 min. Redeploy: `ansible-playbook ansible/deploy_studio_llm.yml --limit studio-2`.
* **`down` (Studio 1)** same log; `ansible-playbook ansible/deploy_studio_llm.yml --limit studio-1 -e studio_llm_do_restart=true`.
* **`guard_stale`** `ssh macstudio-m4-2 'crontab -l | grep guard; ls -l ~/.exo/rig-guard-tick ~/.exo/rig-guard.lock; tail -5 ~/Library/Logs/studio-llm.log'`.
  A `rig-guard.lock` directory older than 3 min is a dead run's; the next run takes it over. Converge restores the cron.
* **`up_during_hold`** stop the server now (`pkill -f 'mlx_vlm.server.*52600'; pkill -f '[-]m exo .*--api-port 52600'`, never a rig process), then find out why the guard did not.

## Verified live (2026-12-10, Studio 2, real guard, real server; stand-in "rigs", no real rig touched)

| drill | result |
|---|---|
| a process listens on rig port 7090 for 151 s | guard saw it in 7 s, server stopped in 11 s; the `down` expression stayed 0 for the whole outage (muted by the hold); hold released after 600 s of quiet; watchdog relaunched and the model loaded in 12 s; **lane back 926 s after the first signal** |
| the guard cron removed (independent job restores it at 10 min) | `guard_stale` expression true at 319 s (Grafana's own state was not read); dead-man stopped the server at 428 s, no rig process touched, no hold written; launcher refused to start ("rig guard is not ticking (last tick 608s ago)"); lane back 5 min after the guard resumed |
| a hold set while the server keeps serving (simulated: no rig process exists) | `up_during_hold` expression true after 4 min; **Grafana state Pending at 6 min, Firing at 7 min**; the drill removes the hold |
| a crash the watchdog cannot repair (launcher moved aside, server killed, no hold) | the 16:05 watchdog tick logged "no answer on :52600" and could not restart; `down` expression true after 5 min; **Grafana Firing by 11 min** (5 min of zero samples + the 5 min `for`; the exact moment was not caught); launcher restored, lane back 4 min later (**1026 s total**) |
| the probe timer stopped for 10 min (independent job restores it) | `blind` expression true for both nodes after 5 min and back to 0 once the probe resumed (Grafana's own state was not read: the vault bridge timed out) |

## Measured facts worth knowing

* Studio 2's `/health` occasionally answers in 9 s while the server is busy (1 request in 30; median 0.18 s; Studio 1 never). A short timeout
  reports a healthy node as down, so the probe waits 10 s per try with one retry, and `down` needs five consecutive zero samples.
* Studio 2 has ~28 GB free disk: the `disk_low` alert (25 GB) is close. A model is 62 GB.
* Reading the Ansible vault password goes through the 1Password bridge, which rate-limits at 600 secret reads an hour. One Ansible command reads it
  many times; do not poll with Ansible. Query metrics directly: `curl --data-urlencode 'query=...' http://172.16.0.30:8481/select/0/prometheus/api/v1/query`
  works from the workstation.

## DeepSeek-V4.1-Flash-1214 default lane on the same Studios (`dsv-mode`)

Since 2026-12-20 the Studios run the resident DeepSeek-V4.1-Flash-1214 cluster lane (exo TP=2 over RDMA, ~35 tok/s
decode at 491K, uncensor hook on) as the default: the Qwen4 lanes are paused and the Qwen4 Hermes roles run on
their hosted fallbacks, while `dsv-mode keep` renews the hand-back date daily (persistent user timer
`dsv-mode-keep.timer`, 04:30 and 3 min after boot). The workstation-side ops layer is canonical in
`ansible/files/workstation/dsv41/` (README there); `~/.hermes/scripts/dsv41/` and `~/.hermes/bin/dsv-mode` are its
deploy target:

    ansible/files/workstation/dsv41/install.sh --check   # diffs against the live copies, touches nothing
    ansible/files/workstation/dsv41/install.sh           # deploys, daemon-reload, keep timer enable --now, renews

Runbook (`~/.hermes/bin/dsv-mode`): `status`; `on --idle 100000 --max-hours 168` then `keep` (bring it back after a
hand-back, 5-15 min); `keep off` (stop renewing; the current cap stands); `off` (hands both Studios back to Qwen4
and proves they generate) followed by `/usr/bin/python3 ~/.hermes/scripts/dsv41/aux_pin.py --revert` if the aux
tasks should return to Qwen4. Watchers (transient user units, re-armed by the keep timer after a workstation
reboot): `dsv-mode-idle` (idle or the lane died → Qwen4), `dsv-mode-rig` (game rig, console or Screen Sharing on
Studio 2 → Qwen4), `dsv-mode-deadman` (cap), plus the Studio-local cron guard. The full setup record, measured
numbers and operating notes: `/mnt/vault/dsv41-1214-4bit/evidence/dsv-mode-default-20261220/`.

## Exo home cluster (`studio_llm_backend: exo`)

> **Since the build with models on request (2026-12, not deployed at the time of writing)** exo decides itself what is loaded: one Qwen4 instance on
> Studio 1 at rest, a second on Studio 2 under load, DeepSeek V4.1 on both while it is used. What follows below about two fixed Qwen4 instances, the
> launcher placing them, readiness as "2 ready instances on 2 nodes", and DeepSeek windows (`dsv-mode`, the broker, `:52415`) describes the build
> before it, which is what a rollback goes back to. The new one: "Models on request" in `ansible/roles/studio_llm/README.md`.

The home Qwen4 lane is ONE 2-node exo **cluster** from `~/repos/exo-qwen4-mtp` (branch `qwen4-full`,
`EXO_SPECULATIVE=0` — MTP is a net loss here). The ansible role default stays `fork`; the exo templates render with
`-e studio_llm_backend=exo`. Same port `:52600` on the Studio 1 master only, same `~/bin/studio-llm.sh` name (shim to
`~/bin/studio-exo-llm.sh`), same lock/hold/log conventions so `dsv-mode` quiesce/restore, the broker and the watchdog work
unchanged.

* **Topology**: `studio-1` = `studio_llm_exo_role: master` (`--force-master --api-port 52600 ...`, the single API);
  `studio-2` = `worker` (`--no-api --api-port 52600 ...`, no API server, keeps `--api-port` in argv so pgrep patterns
  match). Single namespace `QWEN4_HOME` cluster-wide (was per-Studio `QWEN4_HOME_S1`/`S2`). Two Qwen4 instances (one per
  Studio, placed on DISTINCT nodes) are created by the master launcher (`GET /instance/placement` min_nodes=1 -> `POST
  /instance`, twice; a placement onto an already-used node is refused and retried; failed/duplicate extras are deleted
  and re-placed); master load-balances requests across instances sharing the model id (`_sort_by_load_then_node`).
* **Discovery (CRITICAL)**: `EXO_DISCOVERY_UNICAST_PEERS` = the PEER'S Tailscale IP + discovery port
  (`studio-1`: `100.66.38.13:52613`, `studio-2`: `100.91.246.26:52613`), from inventory
  `studio_llm_exo_tailscale_ip` / `studio_llm_exo_peer_tailscale_ip`. macOS 26/27 TCC blocks local-subnet traffic from
  nohup/detached processes: LAN IPs produced split-brain (both nodes elected themselves master, `nodeIdentities=1`);
  Tailscale IPs give `nodeIdentities=2` in ~15 s. Never put the LAN IPs in the peer var. Since the build with
  `EXO_LINK_PATHS` this only finds the other Studio; what they talk over is the cable, then the LAN, then Tailscale (the
  role's README, "The link between the two").
* **Readiness / health**: master launcher waits for 2 nodes (`/state` nodeIdentities/topology), places the two distinct
  instances, waits both runners Ready/Running, verifies `/v1/models`, and `--health` prints
  `ready: model=<id> instances=2 runners=2 cluster_nodes=2` only when the master API has the model listed and 2 ready
  instances on 2 distinct nodes. Worker launcher starts `--no-api`, waits for the master API (`studio_llm_exo_master_api`,
  default `http://192.168.86.77:52600`) to show the ready cluster, and worker `--health` additionally requires the local
  exo process alive. Cold start works in EITHER order (worker first, master first, or concurrent) because exo's discovery
  beacon retries forever; a worker launcher that times out leaves its exo process up for the watchdog to re-attach.
* **Stamp**: `~/llm/run/stamp.json` records `role`, `cluster`, `namespace`, `peers`; verify-exo checks the stamp plus the
  role-specific flags/env on both nodes (`--force-master` + no `--no-api` on master; `--no-api` + no `--force-master` on
  worker; `EXO_DISCOVERY_UNICAST_PEERS`, `EXO_ZENOH_NAMESPACE=QWEN4_HOME`, PYTHONPATH, ports, env_sha).
* Model: `mlx-community/Qwen4-35B-A3B-oQ8e-mtp.REAL`; weights directory `~/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp.REAL`
  (the original directory next to the fork's ple-view symlink), card committed in the qwen4-full checkout. The fork
  path `/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp` is not used by exo.
* Python: `~/repos/exo/.venv/bin/python` (compiled mlx/exo_rs), `PYTHONPATH` = checkout `src` + `mlx-lm`,
  `EXO_DASHBOARD_DIR=repos/exo/dashboard/build`.
* Ports/namespace: API `52600` (master only), zenoh `52614`, discovery `52613` on both nodes, namespace `QWEN4_HOME`
  (disjoint from the DeepSeek cluster lane: API 52415 / zenoh 52414 / discovery 52413).
* Serving env (all defaults in `roles/studio_llm/defaults`; launcher header documents each):
  `EXO_OFFLINE=true`, `EXO_SPECULATIVE=0`, `EXO_PRIORITY_QUEUE=1`, `EXO_INTERACTIVE_RESERVE=1`, `EXO_SHORT_RESERVE=1`,
  `EXO_SMALL_PROMPT_TOKENS=1500`, `EXO_BG_MAX_WAIT_S=25`, `EXO_DECODE_PER_PREFILL=16`, `EXO_PREFILL_CAP_ACTIVE=512`,
  `EXO_BG_DECODE_PER_PREFILL=4`, `EXO_UNLABELED_CLASS=stream`, `EXO_QWEN4_TOOL_PARSER=qwen3_coder`,
  `EXO_JIT_ENABLED=0` (pinned model only: unknown id → 404), `EXO_MAX_CONCURRENT_REQUESTS=6`,
  `EXO_DISCOVERY_UNICAST_PEERS=<peer-tailscale-ip>:52613`.
* Hermes single provider: the cluster is ONE OpenAI-compatible API on Studio 1 (`http://192.168.86.77:52600/v1`), so
  Hermes has ONE `studio-mlx` provider. `ops/wire_exo_cluster.py` reads `~/.hermes/config.yaml`, sets
  `providers.studio-mlx` base_url to the master API and `request_class_header: X-MLX-Class`, removes `studio-mlx-2`,
  rewrites every `studio-mlx-2` reference (aux tasks, session_search, model_map options, descriptions) to `studio-mlx`,
  rewrites Studio `:52600` base_urls and the retired fork model path, dedupes identical model_map options, backs up
  (`config.yaml.bak-*`) + parse-checks, and has `--check`. `wire_exo_home.py` is kept for the intermediate single-node
  exo step; `wire_exo_cluster.py` supersedes it in the cutover window. Hermes sends `interactive`/`normal`/`background`
  via `X-MLX-Class`; exo honours it in `src/exo/api/main.py`.
* Measured (2026-12-21 live window): 2-node cluster `nodeIdentities=2` in ~15 s over Tailscale; two sequential placements
  returned distinct nodes (first `3600a41f`, second `e4037c66`; one 62 GB instance fills a node's headroom), both runners
  Ready ~12 s after each POST; `/state` instances=2 runners=2; 4 concurrent 160-token requests finished ~5.1 s each
  (~125 tok/s aggregate); single-node exo no-MTP 3 streams 101 tok/s vs fork 82, 143 tok/s at 6 streams; idle prefill 8K
  7.3 s / 30K 25.5 s; background stream kept 18.8 tok/s during a 30K prefill (max gap 3.3 s vs 25.2 s).
* **dsv41 / broker / monitoring cluster semantics**: home-lane readiness = master API ready with 2 ready instances on 2
  distinct nodes. `q4_state.py verdict` default requires 2 ready instances on 2 distinct nodes; `q4_state`/`q4_up`/
  `q4_model_id` in `m0/r1_env.sh` query only the master API (`http://192.168.86.77:52600`; both node numbers report the
  same logical lane); broker `qwen_lane_up`/`exo_home_ready` require >=2 ready instances on distinct nodes from master
  `/state`; `r1_quiesce` stops both nodes (`stop_qwen4.sh` matches `python -m exo --api-port 52600`, worker included);
  `r1_restore` starts worker then master via the `~/bin/studio-llm.sh` shim (order-independent) and waits master health +
  generation. `aux_pin.py` reverts all 7 aux tasks to ONE `studio-mlx` at the master base_url. Both monitoring
  collectors read the master API once and derive worker `studio-2` `up` from master cluster readiness + per-node ssh
  procs (see Monitoring above).
* Swap flow: the DeepSeek window path is unchanged (`r1_quiesce` stops both Qwen4 nodes; `r1_launch` starts DeepSeek on
  `:52415`; `r1_restore` brings the Qwen4 cluster back). The DeepSeek cluster lane on `:52415` is a separate exo server
  with its own namespace/ports and never has `--api-port 52600`.
* Monitoring gaps remain deliberate and documented in the monitoring section above: no HTTP-404 counter, no per-request
  queue wait or interactive/background split, no TTFT histogram, no admission cap refusals (exo defers at
  `EXO_MAX_CONCURRENT_REQUESTS`). The fork's 503 admission cap (`studio_llm_admission_max_inflight`) is not present in
  exo; exo rejects `reasoning_effort: off` (use `none`; Hermes configs use none/low/high/xhigh and exo clamps `max` to
  `xhigh`). Live verification still needed after the cluster flip: run both collectors against the master API to confirm
  cluster `/state` + `/metrics` shapes, worker `up=1`, the snapshot-based `_6h` windows after two report runs, and that
  no `studio_llm_down`/report alert fires.

## Cutover field notes (2026-12-21, first live flip fork -> exo)

* The exo launcher's `--stop` and `restart-exo.yml` also stop a leftover fork `mlx_vlm.server` on `:52600` (the first
  cutover found the fork server still holding the port); `main.yml` refreshes `studio-llm.sh.prev` only when the current
  `studio-llm.sh` is not the exo shim, so repeated converges keep the fork launcher as the rollback target.
* `verify-exo.yml` compares the health text with the `in` operator; a `.startswith()` method call in an assert `that:`
  raises "Conditional expressions must be strings" on ansible-core 2.21.
* A fresh Studio clone of the exo checkout needs `mlx-lm/mlx_lm/_version.py` (generated, untracked):
  `__version__ = '20261017.dev115+g9a8f28632'`; without it the launcher preflight fails `ModuleNotFoundError`.
* Re-scp `dsv41/m0/remote/*` to each Studio `~/exo-r1-traces/bin` after updating dsv41 (`dsv_mode.sh` does this on a
  mode switch). Stale `stop_qwen4.sh` only matches `mlx_vlm.server`, so `r1_quiesce` aborts "Qwen4 server is still there".
* Live state after the flip (23:05-23:22): both Studios on `qwen4-full` 201a182 (mlx-lm 9a8f286), `~/bin/studio-exo-llm.sh`
  + `studio-llm.sh` shim, Hermes config wired to `mlx-community/Qwen4-35B-A3B-oQ8e-mtp.REAL`
  (`config.yaml.bak-20261221-231938`), probe/report dual-backend live (`backend=2`, `up=1`), quiesce stops both in 4 s,
  restore brings both back in 23 s (`generates=1`).

## Cluster cutover notes (exo 2-node home cluster, prepared offline)

* **Why Tailscale for discovery**: macOS 26/27 TCC blocks local-subnet traffic from `nohup`/detached processes. With LAN
  peers in `EXO_DISCOVERY_UNICAST_PEERS` both Studios elected themselves master (`nodeIdentities=1`); with the peer's
  Tailscale IP (`100.66.38.13:52613` on studio-1, `100.91.246.26:52613` on studio-2) `/state` reports `nodeIdentities=2`
  in ~15 s and the empirical window verified two distinct instances placed and serving concurrently.
* **One namespace, one API**: both nodes use `EXO_ZENOH_NAMESPACE=QWEN4_HOME`; only Studio 1 runs the API
  (`--force-master --api-port 52600`); Studio 2 runs `--no-api` with `--api-port 52600` still in argv so `stop_qwen4.sh`,
  rig guard and dsv41 pgrep patterns keep matching it.
* **Cutover order (first cluster window)**: stage with
  `ansible-playbook ansible/deploy_studio_llm.yml -e studio_llm_backend=exo` (verify fails on drift, expected), then
  restart BOTH nodes in one batch with `-e studio_llm_do_restart=true -e studio_llm_serial=2`. `serial=2` is required
  because the master launcher waits for the worker and the worker waits for the master; a serial=1 restart from two
  separate single-node lanes would time out waiting on the old namespace. After the cluster is live, host-by-host
  converges work. Then run `ops/wire_exo_cluster.py` (backup + parse check; `--check` first) on the workstation and
  reload Hermes.
* **Cold start order**: either node first works. Worker first: `--no-api` process retries discovery; launcher waits for
  master API; when master starts it waits for 2 nodes, sees the beacon, places two instances on distinct nodes. Master
  first: its launcher waits for 2 nodes; worker joins and it places. Both concurrently: same, whichever discovery order
  completes first.
* **Instance placement**: place one instance, wait its runner Ready (~12 s), then request the second placement so the
  memory-aware placement picks the other node (one 62 GB instance fills a node's headroom). The launcher refuses a
  placement whose `nodeToRunner` node is already used, deletes duplicate/failed/extra instances, and retries on
  `Waiting for the nodes to report their memory`.
* **Untested live items** (prepared offline only): both Studio templates rendered + DRY_RUN/fake-cluster tested, pytest
  suites green, ansible `--syntax-check` only. Not yet exercised against the live Studios: ansible converge/restart with
  `serial=2`, real master placement against the live 2-node cluster, worker-first cold start on the actual Macs, canary
  generation on the worker via master API, verify-exo on both roles, cluster monitoring collectors against real
  `/state` + `/metrics` + worker `up=1`, dsv41 quiesce/restore and broker against the live cluster, and the live
  `wire_exo_cluster.py` cutover (tested only on a copy of the live config).
