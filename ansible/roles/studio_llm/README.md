# studio_llm role

Installs and converges the Studio local-inference lane: Qwen4-35B-A3B on the Mac Studios, OpenAI-compatible on `:52600`,
plus the watchdog canary, the rig-first guard (Studio 2), the LAN route guard and the start wrapper. Deploy with
`ansible-playbook ansible/deploy_studio_llm.yml`; read the operating/measurement notes in `docs/studio-llm-lanes.md`.

## Backends (`studio_llm_backend`)

| value | server | model id | notes |
|---|---|---|---|
| `fork` (default) | `mlx_vlm.server` from the pinned `adurham/mlx-vlm` release (`v0.8.3+adurham.9`) + MTP drafter | `/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp` | existing path; all fork templates render byte-for-byte as before |
| `exo` | ONE 2-node exo **cluster** that loads Qwen4 and DeepSeek V4.1 on request: sources in `~/repos/exo-residency` (`PYTHONPATH=<checkout>/src:<checkout>/mlx-lm:<checkout>/target/site`, the last one its own `exo_rs`), venv and dashboard of `~/repos/exo-next`, the build before it (it differs in Python files and `exo_rs` only) | `mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL`, `LibertAIDAI/DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw`; `qwen4-if-loaded` for helpers | installs `~/bin/studio-exo-llm.sh` (role-aware); `~/bin/studio-llm.sh` becomes a shim to it |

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
* **The link between the two** (`studio_llm_exo_link_paths`; exo's `docs/control-link.md`) runs over the Thunderbolt cable, then
  the LAN, then Tailscale; never over another adapter. Discovery only finds the other Studio. Both exos keep connections over
  all three and go over to the next when one fails, without the models noticing. Without any for less than 20 s, what is on its
  way between the Studios waits; after that Studio 2 is lost. An exo that a game stops is known to be gone within 1 to 5 s. Which
  one is used, and why not the first: `curl -s http://192.168.86.77:52600/residency | jq .links`. The addresses are in the
  inventory (`studio_llm_exo_link_addresses`).
* **What is loaded is exo's own business** (its residency controller, `src/exo/api/residency`): Qwen4, split over both
  Studios, when nothing else is asked for; whole on Studio 1 while Studio 2 has a game or the cable is out; and DeepSeek on
  both Studios for as long as it is used. The launcher only starts and stops exo. See "Models on request" below.
* `--health` is 0 when the controller works and a model serves, is being loaded, or loading is paused by hand; on the
  worker, when its exo runs and is in the cluster. Studio 2 needs no model of its own.
* Cold start works in EITHER order: the master waits 45 s for the worker (15 s if somebody waits for an answer), then
  serves Qwen4 alone, and splits it once the worker is there and nobody uses it; the worker's beacon retries forever.
* Prefix cache: every Qwen4 instance is launched with a limit on finished prompts (`maxPrefixSessions`), from the residency
  file: `studio_llm_exo_max_prefix_sessions_split` (16) when it is split, `studio_llm_exo_max_prefix_sessions` (8) when it is
  whole. exo refuses a file without one and replaces an instance that has another value. The least recently used prompt goes
  first, and before all others the watchdog's health check, which asks for `service_tier: flex`.
* GPU memory: `iogpu.disable_wired_collector` is 1 while exo runs and 0 without it (the launcher and the game's stop
  script set it). With 0 a DeepSeek load crawls or never ends; the loader refuses to start one then.
* Stamp `~/llm/run/stamp.json` records `role`, `cluster`, `namespace`, `peers` (verify-exo checks them plus the env
  and command-line flags per role).

### Models on request

`~/llm/residency.json` (`templates/residency.json.j2`, the same on both Studios) says which two models, where each goes
(Qwen4 in two forms: `home_split` over both Studios, `home` whole on one), its settings, and how much memory must be free.
exo reads it as it starts and stops at a mistake in it; the role has exo check it before it is put in place. The timers are
exo's defaults (`src/exo/shared/residency_config.py`); one can be changed with a `"timers"` entry. Without `home_split`
Qwen4 always runs whole, and gets a second copy on Studio 2 while four or more requests at once are too much for the first.

| | |
|---|---|
| a DeepSeek call while Qwen4 is idle (30 s without a request) | held about 2 min while both Studios load it, with keep-alives for a streaming client |
| ... while Qwen4 is in use | held; after 3 min Qwen4 takes no new requests, and goes when its last one has ended |
| a Qwen4 call while DeepSeek is in use (or was within 5 min) | 503 at once: the caller goes to the cloud |
| ... later than that | held about 40 s while Qwen4 is loaded again |
| nobody uses DeepSeek for 30 min | Qwen4 comes back by itself |
| more than 6 swaps within an hour | DeepSeek calls get a 503 for 15 min, and an alert; Qwen4 stays |
| a call for `qwen4-if-loaded`, or with `service_tier: flex` | served if Qwen4 is loaded, 503 at once if not; loads, unloads and keeps nothing |
| a game on Studio 2 | whatever is loaded loses its half there; Qwen4 is loaded whole on Studio 1 within a minute, DeepSeek calls are 503 until the Studio is back. A request whose prompt was still being read starts again by itself, an answer being written ends with an error |
| Studio 2 is back | Qwen4 is split again once nobody has used it for 10 min, or for 5 if that has taken four hours. It loses its cached prompts, so it waits for a long pause. Requests that come meanwhile (about 30 s) are held |
| the cable is out | an answer being written ends with an error (503) some seconds later, and Qwen4 is loaded whole on Studio 1; split again as after a game. An alert after a minute |
| a network between the Studios fails, the cable is in | nothing: the link goes over to the next one. All of them for less than 20 s: a new request to a split model waits for so long |
| Studio 2 is gone without a word (its power, or every network, for 20 s) | answers being written end with an error (503), an alert, and Qwen4 is loaded whole on Studio 1 |

    curl -s http://192.168.86.77:52600/residency | jq     # what is loaded, in which form (homeForm), what is happening and why, the last transitions
    curl -X POST http://192.168.86.77:52600/residency/form/whole      # Qwen4 whole on Studio 1, until .../form/auto or a restart; .../form/split. Waits for the requests in flight
    curl -X POST http://192.168.86.77:52600/residency/load/guest      # DeepSeek now (load/home: Qwen4). Waits for the requests in flight
    curl -X POST http://192.168.86.77:52600/residency/pause           # work on the cluster by hand; .../resume afterwards
    ssh macstudio-m4-1 tail -f .exo/exo_log/residency.jsonl           # every transition, with the memory before and after

`POST /instance` and `/place_instance` answer 409 unless it is paused. DeepSeek's runners have an environment of their own,
`~/llm/runner-env/<org>--<model>.env`, and so have a split Qwen4's, `<org>--<model>@2.env`: the settings of the RDMA links
between the halves. They are read at each load; no other model's runner sees them, and a whole Qwen4 has none. DeepSeek's
conversations are written to the SSD (`~/.exo/dsv41_park`) when it is unloaded and taken up again by the next load; Qwen4's
cached prompts are lost with each load, which is why it changes its form only when nobody uses it.

`dsv-mode` and the broker (`ansible/files/workstation/dsv41`) are not needed with this build, and `dsv-mode` refuses to
open a window beside it.

### Changing the build

Both Studios have to run the same build (nodes of different builds don't form a cluster), so they are restarted together:

1. The sources on each Studio in `studio_llm_exo_checkout`; the role checks them, the weights, the venv and the dashboard
   before templating. A git worktree of `~/repos/exo-next`, with the mlx-lm that the commit names:
   `git -C ~/repos/exo-next worktree add --detach ~/repos/exo-residency <commit>`, then
   `git -C ~/repos/exo-residency submodule update --init mlx-lm`. The role stops if exo-next, the build before, has a commit
   of exo or mlx-lm that this one lacks: it would be taken back without a word. Merge it first. The role builds this build's
   `exo_rs` (Rust, two minutes) into `target/site` of the checkout, in step 2; the venv of the build before stays as it is.
2. Converge (never restarts by itself): `ansible-playbook ansible/deploy_studio_llm.yml -e studio_llm_serial=2`. The read-only
   verify fails while the old build runs: that is the "restart needed" signal. (One host at a time, the first one's failure would
   end the run before the second.) The scripts put in place leave the old build alone until somebody restarts it.
3. Restart both in a quiet moment: `ansible-playbook ansible/deploy_studio_llm.yml -e studio_llm_do_restart=true
   -e studio_llm_serial=2`. It verifies, and on failure goes back to the launcher and canary that the exo before was started with
   (`.prev`: kept in every run, so step 2 doesn't replace them).

Fork-only settings (`studio_llm_ple_offload`, `studio_llm_env` / `MLX_VLM_*`, `studio_llm_admission_max_inflight`,
`studio_llm_max_seqs`, drafter, fork release) are ignored when `studio_llm_backend=exo`; exo uses
`studio_llm_exo_env_base` + `studio_llm_exo_max_concurrent` (default 6; measured 101 tok/s at 3 streams, 143 at 6), and
`studio_llm_exo_max_concurrent_split` (8) for a split Qwen4, one instance in place of two.
Legacy single-node mode is still available with `-e studio_llm_exo_role=single` (no peers, one instance).

### Local network access (by hand, once per Studio; not done yet)

macOS lets no program use the local network that nobody has allowed to, except a daemon of `launchd`'s (an agent isn't one), what
root runs, and an ssh session (Apple's TN3179). About a minute after each start of exo it has cut the connections that Studio 1 made to Studio 2's local
addresses, and allowed no new ones; that fits the end of the ssh session that starts exo. The link lives with that: the
connections that Studio 2 made stay. An administrator can exempt networks (macOS 15.5 and later), for every program:

    sudo defaults write com.apple.network.local-network AllowedEthernetLocalNetworkAddresses -array 192.168.201.0/24 192.168.86.0/24 fe80::/10

It hasn't been tried on these Macs, and Apple's note speaks of wired Ethernet: whether the Thunderbolt interface counts has to be
seen. Whether it works: two minutes after a restart exo on Studio 1 still has a connection of its own to each of Studio 2's
addresses: `lsof -nP -iTCP:52614 -sTCP:ESTABLISHED | grep -- '->192.168.*:52614'` shows both.

### Operating the exo launcher

    ~/bin/studio-exo-llm.sh            # start this node's exo if it isn't running, and wait until the lane is well
    ~/bin/studio-exo-llm.sh --health   # see above
    ~/bin/studio-exo-llm.sh --status   # role, cluster, namespace, peers, processes, health
    ~/bin/studio-exo-llm.sh --stop     # no more loading, the models go (DeepSeek writes its conversations to the SSD), then exo; --api-port 52600 only
    DRY_RUN=1 ~/bin/studio-exo-llm.sh  # preflight + plan (role-specific command), no network, no files touched

`~/bin/studio-llm.sh` is a shim to `studio-exo-llm.sh`, for the cron watchdog. `--stop` stops only this node.

### Known gaps when on exo

* Monitoring collectors (`ansible/files/workstation/studio-llm-probe.py`, `local_lane_report.py`) and the alert rules
  are dual-backend: fork `/health` + log lines; exo cluster single master API `/state` + `/v1/models` + `/metrics`
  + `/residency` + `deferring task` log lines. Per-node `up` = the residency controller works and a model serves or is being
  loaded AND the node's exo runs, in the cluster. (An exo without `/residency`, the build before, is judged as before: 2 ready
  Qwen4 instances on 2 nodes.) Exo has no HTTP-404 counter, per-request queue wait / interactive-background split,
  TTFT histogram or admission-refusal middleware, so `http_404*`, `interactive_*`, `background_requests_6h`,
  `prefill_big_seconds` are omitted on exo and `admission_refused*` is 0; see `docs/studio-llm-lanes.md` for the full
  field mapping and the snapshot-based 6 h windows. A live verification pass against the running cluster is still
  required after the flip.
* `studio_llm_admission_max_inflight` (503 at_capacity admission cap) is fork-only; exo enforces
  `EXO_MAX_CONCURRENT_REQUESTS` with the priority queue instead of refusing labelled work at the cap.
* exo's wire vocabulary for `reasoning_effort` is none/minimal/low/medium/high/xhigh; "off" is not valid.
  Hermes aux/role configs use none/low/high/xhigh (and max is clamped to xhigh by exo), so no change is needed, but
  hand-written probes must use `none` (the exo canary and verify do).
