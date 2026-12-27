# Mac Studio exo cluster: what was running on 2026-12-22

Recorded before the upstream sync, so the live cluster can be rebuilt. Both Studios were identical.

## Code (tag `running/2026-12-22/<tag>` on each GitHub fork)

| piece | checkout on each Studio | commit | tag |
|---|---|---|---|
| exo (home Qwen4 lane) | `~/repos/exo-qwen4-mtp`, branch `qwen4-full` | `201a1822` | `qwen4-home` |
| mlx-lm (home Qwen4 lane) | `~/repos/exo-qwen4-mtp/mlx-lm` | `9a8f2863` | `qwen4-home` |
| mlx (both lanes, compiled into the venv) | `~/repos/exo/mlx` | `4b4479d3` | `all` |
| exo (on-demand DeepSeek lane) | `~/repos/exo`, `stream/engine-20261217` | `df15f446` | `deepseek` |
| mlx-lm (on-demand DeepSeek lane) | `~/repos/exo/mlx-lm` | `0390c9fa` | `deepseek` |
| `uv.lock` as synced into the live venv | uncommitted in `~/repos/exo` | `022b9146` | exo `venv-lock` |

The home lane runs `~/repos/exo/.venv/bin/python` with `PYTHONPATH` pointing at `~/repos/exo-qwen4-mtp/{src,mlx-lm}`
(set by `~/bin/studio-exo-llm.sh`). Installed packages: `studio-cluster-venv-freeze.txt`.

## Deploy and model
- Launchers, watchdog and cron: `ansible/deploy_studio_llm.yml` (`studio_llm_backend: exo` in the inventory).
- Model: `mlx-community/Qwen4-35B-A3B-oQ8e-mtp` (side files identical to Hugging Face on 2026-12-22).

## Not in git
Local-only stashes, uncommitted work-in-progress, untracked benchmark data, the built dashboard and backup launchers
from both Studios are archived on the workstation at `/mnt/vault/studio-cluster-snapshot-20261222/`.

## Later on 2026-12-22: abliterated model
The home lane now serves `mlx-community/Huihui-Qwen4-35B-A3B-abliterated-oQ8e-mtp.REAL`: weights of the Hugging Face
repo at `9a20bd4c` plus the stock repo's tokenizer and config files (same vocabulary). exo `qwen4-full` `8fbe466c`
adds its model card (tag `running/2026-12-22/abliterated`). The stock folder stays on both Studios; to go back,
revert the two `studio_llm_exo_model_*` lines in `ansible/roles/studio_llm/defaults/main.yml` and redeploy with a restart.
Measured after the switch: 0 refusals on the 72 probe prompts (stock: 26); tool calls and thinking on/off work.

## 2026-12-22 23:23: home lane moved to the upstream-merged build

| | Running (home lane, both Studios) | Before (still installed) |
|---|---|---|
| checkout | `~/repos/exo-next` | `~/repos/exo-qwen4-mtp` + venv of `~/repos/exo` |
| exo | `25e5c200c` (`integrate/upstream-20261222`) | `8fed8e831` (`qwen4-full`) |
| mlx | `a4d84b7fb` (0.34.0.dev, built from source, `jaccl_v2opt`) | `4b4479d3b` |
| mlx-lm | `65d307210` | `9a8f28632` |

Tags `running/2026-12-22/next-home` mark all three. Role commits: `fbf83c5`, `689665b`.
Roll back: `~/repos/sync-20261222/scripts-deploy/rollback.sh now`, then revert `689665b`, or the next
deploy points the lane at `exo-next` again.

- The DeepSeek lane still runs the old build. A DeepSeek window has not been tried on the real
  Studios since the switch.
- Studio 1 now passes requests to Studio 2 over Tailscale; the Studios' node keys have an expiry date.
- Fixed 2026-12-23: `m0/remote/idle_age.sh` never matched exo's coloured log lines, so opening a DeepSeek
  window stopped the home lane without waiting for running chats. It now waits for 90 s of quiet, 8 minutes
  at most. The serve canary has the same pattern and is left as it is: it only costs a 2-token probe.

## 2026-12-26: Qwen4 split by layers over both Studios

| | Running (both Studios) |
|---|---|
| exo | `30af5bb31` in `~/repos/exo-qwen4-pipeline/src` (tag `running/2026-12-26/qwen4-pipeline`) |
| mlx-lm | `176aad74b` in `~/repos/exo-qwen4-pipeline/mlx-lm` |
| python and mlx | `~/repos/exo-next/.venv`, mlx `a4d84b7fb` |

Layers 0-19 run on Studio 1 and 20-39 on Studio 2, over RDMA, with the replies in two groups that take turns.
A DeepSeek call was tried on the real Studios: the split Qwen4 leaves, DeepSeek answers, and Qwen4 comes back split.

To go back, on the workstation: `bash ~/repos/ppsplit-20261225/window2/go.sh rollback`, then revert the
`studio_llm` commits `926ca7f`, `a6c5668` and `42d60fe` in `main`, or the next deploy splits it again.

## 2026-12-26 16:35: Qwen4 writes with drafted tokens

| | Running (both Studios) |
|---|---|
| exo | `2ad56bc32` in `~/repos/exo-qwen4-drafts/src` (tag `running/2026-12-26/qwen4-drafts`) |
| mlx-lm | `176aad74b` in `~/repos/exo-qwen4-drafts/mlx-lm` |
| python and mlx | `~/repos/exo-next/.venv`, mlx `a4d84b7fb` |

Up to 3 drafted tokens a step (`EXO_QWEN4_DRAFTS`); the split is now 22 layers on Studio 1 and 18 on Studio 2.
Through the API, tokens per second for each reply at 1/2/4/8: code 133/115/77/44 (without drafts 82/78/58/39), English
prose 83/85/59/38 (82/78/58/37). In the window a reply after a 200,000-token prompt was written at 17. That was not the
length: another request's 23,000 tokens were read meanwhile, and a background reply then got next to nothing, with drafts or
without. By itself it is written at 82 (prose) to 100 (code) there, and at 72 without drafts.

To switch the drafts off, on the workstation: `bash ~/repos/ppsplit-20261225/window3/go.sh rollback`, then revert the
`studio_llm` commits `aaf741c`, `6bd7b21`, `496aa7b` and `b17a784` in `main`.

## 2026-12-26 20:32: replies keep their speed beside another request's prompt

| | Running (both Studios) |
|---|---|
| exo | `a355ce343` in `~/repos/exo-qwen4-long/src` (tag `running/2026-12-26/qwen4-long-context`) |
| mlx-lm | `176aad74b` in `~/repos/exo-qwen4-long/mlx-lm` |
| python and mlx | `~/repos/exo-next/.venv`, mlx `a4d84b7fb` |

`EXO_EQUALS_SHARE=1`: a background reply goes on at 44 tok/s while a background prompt is read (4.5 before), and that
prompt's first token comes after 17 s instead of 10. The draft head no longer copies its cache for every guess, and the
API reports accepted and rejected draft tokens. In the window a reply after a 200,166-token prompt was written at 94.

To go back, on the workstation: `bash ~/repos/ppsplit-20261225/window4/go.sh rollback`, then revert the commits
`978884a`, `65b7299` and `b6d8373` in `main`.
