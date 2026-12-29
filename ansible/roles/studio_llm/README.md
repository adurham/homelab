# studio_llm role

Installs and converges the Studio local-inference lane: Qwen4-35B-A3B on the Mac Studios, OpenAI-compatible on `:52600`,
plus the watchdog canary, the rig-first guard (Studio 2), the LAN route guard and the start wrapper. Deploy with
`ansible-playbook ansible/deploy_studio_llm.yml`; read the operating/measurement notes in `docs/studio-llm-lanes.md`.

## Backends (`studio_llm_backend`)

| value | server | model id | notes |
|---|---|---|---|
| `fork` (default) | `mlx_vlm.server` from the pinned `adurham/mlx-vlm` release (`v0.8.3+adurham.9`) + MTP drafter | `/Users/adam.durham/.exo/models/mlx-community--Qwen4-35B-A3B-oQ8e-mtp` | existing path; all fork templates render byte-for-byte as before |
| `exo` | ONE 2-node exo **cluster** that loads Qwen4 and DeepSeek V4.1 on request: sources in `~/repos/exo-qwen4-long` (`PYTHONPATH=<checkout>/src:<checkout>/mlx-lm`), venv and dashboard of `~/repos/exo-next`, the build before it (it differs in Python files only) | `mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL`, `LibertAIDAI/DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw`; `qwen4-if-loaded` for helpers | installs `~/bin/studio-exo-llm.sh` (role-aware); `~/bin/studio-llm.sh` becomes a shim to it |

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
* **What is loaded is exo's own business** (its residency controller, `src/exo/api/residency`): one Qwen4 split by layers
  over both Studios when nothing else is asked for, and DeepSeek on both for as long as it is used. The launcher only starts
  and stops exo; exo itself goes on through every swap. See "Models on request" below. (`studio_llm_exo_home_split: false`:
  Qwen4 whole on Studio 1, and a second one on Studio 2 when two requests overlap for 20 s.)
* `--health` is 0 when the controller works and a model serves, is being loaded, or loading is paused by hand; on the
  worker, when its exo runs and is in the cluster. Studio 2 needs no model of its own.
* Cold start works in EITHER order: the master waits 45 s for the worker, 15 s if somebody waits for an answer, and serves
  Qwen4 whole without it (and splits it later); the worker's beacon retries forever.
* Prefix cache: a whole Qwen4 is bounded by a byte budget, `maxPrefixBytes` = `studio_llm_exo_max_prefix_bytes` (76 GiB),
  with a loose count cap `studio_llm_exo_max_prefix_sessions` (64) beside it; a split one still uses a count cap,
  `studio_llm_exo_max_prefix_sessions_split` (4). The residency file carries them and exo replaces an instance with other
  settings. The fork does not evict on memory pressure at all; under the budget the lowest-worth prompt goes (unique tokens
  + clock), the watchdog's health check (`service_tier: flex`) first. Evicted prompts >= 4096 tokens are parked to
  ~/.exo/kv_park (kv_park.py) and come back when a prompt with the same token prefix arrives.
* GPU memory: `iogpu.disable_wired_collector` is 1 while exo runs and 0 without it (the launcher and the game's stop
  script set it). With 0 a DeepSeek load crawls or never ends; the loader refuses to start one then.
* Stamp `~/llm/run/stamp.json` records `role`, `cluster`, `namespace`, `peers` (verify-exo checks them plus the env
  and command-line flags per role).

### Models on request

`~/llm/residency.json` (`templates/residency.json.j2`, the same on both Studios) says which two models, where each goes, its
settings, and how much memory must be free. exo reads it as it starts and stops at a mistake in it; the role has exo check it
before it is put in place. The timers are exo's defaults (`src/exo/shared/residency_config.py`); one can be changed with a
`"timers"` entry. Qwen4 is in it once (`home`, whole) and, with `studio_llm_exo_home_split: true`, also as `home_split`.

| | |
|---|---|
| a DeepSeek call while Qwen4 is idle (30 s without a request) | held about 2 min while both Studios load it, with keep-alives for a streaming client |
| ... while Qwen4 is in use | held; after 3 min Qwen4 takes no new requests, and goes when its last one has ended |
| a Qwen4 call while DeepSeek is in use (or was within 5 min) | 503 at once: the caller goes to the cloud |
| ... later than that | held about 40 s while Qwen4 is loaded again |
| nobody uses DeepSeek for 30 min | Qwen4 comes back by itself |
| more than 6 swaps within an hour | DeepSeek calls get a 503 for 15 min, and an alert; Qwen4 stays |
| a call for `qwen4-if-loaded`, or with `service_tier: flex` | served if Qwen4 is loaded, 503 at once if not; loads, unloads and keeps nothing |
| a game on Studio 2 | what is loaded ends, and Qwen4 is loaded whole on Studio 1 within a minute. DeepSeek calls are 503 until the Studio is back |
| Studio 2 can't be reached | the same, but only after 15 s for DeepSeek; a shorter cut ends the answers that need Studio 2, and what is loaded stays loaded |

Qwen4 is on both Studios when nothing else is asked for. A game, or a cable that is out, makes it whole on Studio 1 within a minute (a request whose
prompt was still being read starts again by itself, an answer being written ends with an error). It is split again once nobody has used it for 10 min, or
for 5 if that has taken four hours: its cached prompts are lost with that. By hand: `POST .../residency/form/whole`, `/form/split`, `/form/auto`.

It is split **by layers** (`studio_llm_exo_home_split_sharding: Pipeline`; exo's `src/exo/worker/engines/mlx/models/qwen4/pipeline.py`): Studio 1 has the
first 22 of 40 with the n-gram table (41.0 GiB), Studio 2 the other 18 and the draft head (17.0 GiB; whole: 57.0), and each what is cached of a prompt for its
layers (`studio_llm_exo_home_split_layers`). A token goes through Studio 1's layers, over the Thunderbolt cable, and through Studio 2's; that one chooses the
next token, and only it comes back. So that neither waits for the other all the time, the replies are in two groups that take turns (`studio_llm_exo_home_split_groups`), and of a long
prompt Studio 2 works on one part while Studio 1 is at the next. The answers are the whole one's, to the last bit. Both compare with every exchange that they
mean the same; if not, or if one of them says nothing for 15 s, the replies under way end with an error and Qwen4 is loaded again. `Tensor` is the other way, half of every layer on each: 39.5 GiB on both, an exchange for every layer, and other rounding: its log-probabilities
were up to 0.69 from the whole one's. A drop of the link between the Studios ends the replies under way; Qwen4 stays loaded.

    curl -s http://192.168.86.77:52600/residency | jq     # what is loaded, what is happening and why, the last transitions
    curl -X POST http://192.168.86.77:52600/residency/load/guest      # DeepSeek now (load/home: Qwen4). Waits for the requests in flight
    curl -X POST http://192.168.86.77:52600/residency/pause           # work on the cluster by hand; .../resume afterwards
    ssh macstudio-m4-1 tail -f .exo/exo_log/residency.jsonl           # every transition, with the memory before and after

`POST /instance` and `/place_instance` answer 409 unless it is paused. DeepSeek's runners have an environment of their own,
`~/llm/runner-env/<org>--<model>.env`, and so have a split Qwen4's, `<org>--<model>@2.env`: the settings of the RDMA links
between the halves. They are read at each load; no other model's runner sees them, and a whole Qwen4 has none. DeepSeek's
conversations are written to the SSD (`~/.exo/dsv41_park`) when it is unloaded and taken up again by the next load; Qwen4's
cached prompts are lost with each load: after DeepSeek, a long chat is read once again.

Its replies are written **with drafts** (`studio_llm_exo_home_drafts: 3`; exo's `generator/drafting.py`), split and whole: the small draft head that comes in the
model's own checkpoint (`mtp.*`) guesses up to three tokens, and the next step computes them beside the one that is certain. As far as they are what the model
would have written, they are written at once. Each token is computed as if it came alone, so a reply is the same to the last bit with drafts and without, beside
others and alone. On the real pair with a benchmark of 16 chats, code and prose, 2026-12-26, tok/s per reply at 1/2/4/8 at once: 114/124/81/49; without
drafts 81/81/62/43. Code gains most, and German prose, of which the head guesses little, nothing. How well it guesses is in the log at the end of every reply: `grep DRAFTS ~/Library/Logs/studio-llm.log`, and in the usage of
the reply itself (`completion_tokens_details`: `accepted_prediction_tokens` of its tokens were drafted, `rejected_prediction_tokens` more were checked). `0` turns
it off (one restart), and `studio_llm_exo_home_split_layers: "20,20"` goes with that.

`dsv-mode` and the broker (`ansible/files/workstation/dsv41`) are not needed with this build, and `dsv-mode` refuses to
open a window beside it.

### Changing the build

Both Studios have to run the same build (nodes of different builds don't form a cluster), so they are restarted together:

1. The sources on each Studio in `studio_llm_exo_checkout`; the role checks them, the weights, the venv and the dashboard
   before templating. A git worktree of `~/repos/exo-next`, with the mlx-lm that the commit names, in a directory of its own
   so that the way back has the one before: `git -C ~/repos/exo-next worktree add --detach ~/repos/exo-qwen4-long <commit>`,
   then `git -C ~/repos/exo-qwen4-long submodule update --init mlx-lm`. The role stops if exo-next, the build before, has a commit
   of exo or mlx-lm that this one lacks: it would be taken back without a word. Merge it first.
2. Converge (never restarts by itself): `ansible-playbook ansible/deploy_studio_llm.yml -e studio_llm_serial=2`. The read-only
   verify fails while the old build runs: that is the "restart needed" signal. (One host at a time, the first one's failure would
   end the run before the second.) The scripts put in place leave the old build alone until somebody restarts it.
3. Restart both: `ansible-playbook ansible/deploy_studio_llm.yml -e studio_llm_do_restart=true -e studio_llm_serial=2`. It
   waits for a moment without a request in flight, 15 min at the most, and stops nothing if there is none
   (`-e studio_llm_restart_busy=true` doesn't wait). It verifies, and on failure goes back to the launcher, canary and
   residency file that the exo before was started with (`.prev`: kept in every run, so step 2 doesn't replace them).

Fork-only settings (`studio_llm_ple_offload`, `studio_llm_env` / `MLX_VLM_*`, `studio_llm_admission_max_inflight`,
`studio_llm_max_seqs`, drafter, fork release) are ignored when `studio_llm_backend=exo`; exo uses
`studio_llm_exo_env_base` + `studio_llm_exo_max_concurrent` (default 6; measured 101 tok/s at 3 streams, 143 at 6), and
`studio_llm_exo_max_concurrent_split` (8) for a split Qwen4, one instance in place of two.
Legacy single-node mode is still available with `-e studio_llm_exo_role=single` (no peers, one instance).

### Operating the exo launcher

    ~/bin/studio-exo-llm.sh            # start this node's exo if it isn't running, and wait until the lane is well
    ~/bin/studio-exo-llm.sh --health   # see above
    ~/bin/studio-exo-llm.sh --status   # role, cluster, namespace, peers, processes, health
    ~/bin/studio-exo-llm.sh --wait-quiet 900   # until no request is in flight (exit code 3: there was always one)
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
