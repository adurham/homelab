# Studio local-LLM lanes: what runs, how it is monitored, what to do when it pages

Two Mac Studios (M4 Max, 128 GB) each serve Qwen4-35B-A3B (oQ8e + MTP) from the `adurham/mlx-vlm` fork on `:52600`
(OpenAI-compatible). Built and deployed by `ansible/roles/studio_llm` (`ansible/deploy_studio_llm.yml`).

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
| `ansible/files/workstation/studio-llm-probe.py` (user timer `studio-llm-probe.timer`) | 1 min | `hermes_lane_probe.prom` | `hermes_lane_probe_*{node}`: `up`, `http_ok`, `ssh_ok`, `rig_hold`, `hold_local`, `lane_held`, `rig_signal_age_seconds`, `guard_tick_age_seconds`, `server_procs`, `lock_present`, `admission_cap`, `admission_refused_total`, `in_flight`, `last_completed_age_seconds`, `timestamp_seconds`, plus Hermes-side `broken_fallback_warnings_15m`, `at_capacity_failures_15m` |
| `ansible/files/workstation/local_lane_report.py` (Hermes cron `local-lane-report`) | 6 h | `hermes_local_lane.prom` | `hermes_local_lane_*{node}`: latency, cache, 4xx/5xx, `admission_refused*`, reloads, disk, swap, report timestamp; `task_calls` is Hermes-side and has no node |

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
* **`up_during_hold`** stop the server now (`pkill -f 'mlx_vlm.server.*52600'`, never a rig process), then find out why the guard did not.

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
