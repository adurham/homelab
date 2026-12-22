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
