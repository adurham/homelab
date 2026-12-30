# amd-workstation storage: root LV vs the 8 TB vault spinner

Standing rule: bulk/cold data on the workstation lives on the 8 TB spinner (`/mnt/vault`), not the
455 GB NVMe root LV. Relocate rather than delete; the old path becomes a symlink so tools keep working.

## Layout

| What | Mount | Size | Notes |
|---|---|---|---|
| Root LV | `/` (LVM `ubuntu-vg/ubuntu-lv`) | 455 GB ext4 | OS, `~/.hermes` state, active repos/scratch |
| Vault | `/mnt/vault` (`/dev/sda1`) | 7.3 TB ext4 | 8 TB HDD, fstab `nofail`; ~3.1 TB free (58%) |
| Vault offload root | `/mnt/vault/nvme-offload/` | — | relocated trees keep their absolute path under here |
| Vault archives | `/mnt/vault/nvme-offload/archives/` | — | tar.zst bundles from `archive_dir_to_vault.sh` (+ `.sha256` sidecars) |

Already bind-mounted from the vault (fstab, `x-systemd.requires-mounts-for=/mnt/vault`):
`~/ps5-loader`, `~/ps5-mt`, `~/.hermes/kanban/boards/ps5/workspaces`,
`~/.hermes/kanban/boards/ps5-hv/workspaces`, `~/.hermes/profiles/ps5-pm/cache`.

## Moving a directory to the vault — `vault_move.sh`

```
bash ~/.hermes/scripts/vault-migrate/vault_move.sh ~/path/to/tree [more trees...]
```

Per tree: preflight (vault must be its own mount; tree under `~`; no process with cwd/open fd in it) →
`rsync -aHAXS` copy to `/mnt/vault/nvme-offload/<abs path>` → page-cache drop + full `rsync -n --checksum`
compare (must itemise nothing) → sha256 manifest in `~/.hermes/vault-migrate/manifests/` → `mv` the
original away, `ln -s` the vault path in its place, remove the original only if the symlink resolves →
`<name>.ARCHIVED.txt` note beside it / `~/.hermes/logs/vault-migrate.log` entries.
A tree in use is skipped, never half-moved. Expect the compare + manifest passes to read the whole tree
twice from the spinner: a 36 GB tree takes ~25–40 min end to end.

Archiving to a compressed `tar.zst` (no restore symlink) is `vault-migrate/archive_dir_to_vault.sh SRC NAME`
— used for cold one-off scratch; verified entries + sha256 before the original is removed.

## Disk guard and alerting

- `~/.hermes/scripts/disk_guard.py` (user timer `disk-guard.timer`, every 5 min, state in
  `~/.hermes/state/disk_guard.json`, log `~/.hermes/state/disk-guard.log`), tiers by free GiB on `/`:
  - **WARN < 60 GiB**: run `disk_reclaim.py --apply` (regenerable profile caches/checkpoints; gated at
    ≥85% usage), refresh the offload queue report, one Discord alert (12 h dedupe);
  - **CRIT < 40 GiB**: clean uv/npm/tmp caches, vacuum journal, gzip large logs; auto-archive
    allowlisted cold scratch (>72 h untouched, ≥200 MB) and `upstream_sync/regress` trees (>3 d) to the vault
    (max 3 dirs / 30 GiB per pass, one pass per 6 h);
  - **PANIC < 20 GiB**: release the 6 GiB pre-allocated ballast file (`~/.hermes/cache/disk-ballast.bin`).
  - Hourly growth alert at ≥10 GiB/h.
- Grafana rules (repo `ansible/roles/grafana/templates/alerting_rules.yml.j2`, deployed to graf-01/.41
  and graf-02/.45, checked by `~/.hermes/scripts/grafana_rules_drift.sh`):
  - `disk_full` — "Disk usage high", any monitored filesystem over 90% for 10 min (warning).
  - `root_fs_above_75` — "Root filesystem over 75%", node `node_exporter` root filesystem over 75% for
    15 min (warning, default route → Discord). Fires until the vault moves bring `/` below 75%.

## Finding candidates

```
du -sxm ~/* ~/.[a-zA-Z]* 2>/dev/null | sort -n | tail -20      # sizes in MB (use -x: skips vault binds)
findmnt -n -o SOURCE -T ~/somedir                               # confirm it is on the root LV, not /mnt/vault
```

Largest 2026-12-30 residents (pre-cleanup): `~/studio-stress` 49 GB, `~/qwen4-gguf` 36 GB, `~/repos`
69 GB, `~/vms` 26 GB, `~/tools` 14 GB, `~/jeep-uconnect-r1h` 10 GB, `~/Android` 6.8 GB, `~/.hermes/cache`
30 GB (scratch 12, upstream_sync 10, ballast 6).

## Intentional residents of the root LV

- `~/vms/win11/storage` — qemu Win11 printguard VM (`data.img` sparse, running).
- `~/.hermes/profiles/*/state.db`, `~/.hermes/state.db` — live SQLite (ps5-pm 8.9 GB, default 5.2 GB;
  almost no freelist, vacuum does not help).
- Active work trees: `~/repos/{hermes-agent,hermes-agent-upstream-sync,omarchy-mlx-vk-jaccl,mlx-linux,exo-linux-port}`,
  `~/.hermes/cache/scratch/{aurora-linux,aurora-linux-r24,s1stage}`, `~/.hermes/cache/upstream_sync/regress`
  (active run), `~/.hermes/cache/disk-ballast.bin` (6 GB by design).
- Already vault-bound: the bind mounts listed above.
