#!/bin/bash
# rm_old_qwen.sh -- delete the older-generation Qwen files on THIS Studio (run as: ssh HOST 'bash -s' < rm_old_qwen.sh). The live Qwen4 lane's files are never touched, and the script
# aborts before deleting anything unless they are intact, then checks them again afterwards.
# Each target is skipped unless: it is a plain directory under ~/.exo/models or the mlx-vlm prompt cache, its name has no Qwen4 in it, nothing holds a file in it open, and none of its files is hard-linked
# elsewhere (so the space really comes back).
set -u
M=$HOME/.exo/models
TARGETS="$M/mlx-community--Qwen3.6-35B-A3B-8bit $M/qwen38-mtp-drafter-v2 $HOME/.cache/mlx-vlm/apc/Users_adam.durham_.exo_models_mlx-community--Qwen3.8-Flash-Next-oQ4-mtp_s4-a5cbf91b"
cfree() { diskutil info / | grep -a 'Container Free Space' | sed -E 's/.*: +([0-9.]+ GB).*/\1/'; }
kept_ok() {
  V="$M/mlx-community--Qwen4-35B-A3B-oQ8e-mtp-ple-view"
  # shellcheck disable=SC2010  # shard names carry no spaces; the suffix count is what is wanted
  [ -e "$V/.view-ok" ] && [ "$(ls "$V" | grep -c safetensors)" -ge 13 ] && [ -e "$M/mlx-community--Qwen4-35B-A3B-oQ8e-mtp/model.safetensors.index.json" ] && [ -d "$M/qwen4-35b-a3b-oQ8e-mtp-drafter" ]
}
kept_ok || { echo "ABORT: the Qwen4 lane's files are not intact BEFORE the delete; nothing touched"; exit 2; }
echo "$(hostname -s): container free before: $(cfree)"
for D in $TARGETS; do
  case "$D" in "$M"/*|"$HOME"/.cache/mlx-vlm/apc/*) ;; *) echo "SKIP (outside the allowed roots): $D"; continue;; esac
  case "$D" in *[Qq]wen4-*|*[Qq]wen4_*) echo "SKIP (Qwen4 is the live lane): $D"; continue;; esac
  if [ ! -d "$D" ] || [ -L "$D" ]; then echo "SKIP (not a plain directory, or already gone): $D"; continue; fi
  op=$(lsof +D "$D" 2>/dev/null | wc -l | tr -d ' ')
  [ "$op" = 0 ] || { echo "SKIP ($op open files): $D"; continue; }
  hl=$(find "$D" -type f -links +1 | wc -l | tr -d ' ')
  [ "$hl" = 0 ] || { echo "SKIP ($hl hard-linked files, the space would not come back): $D"; continue; }
  echo "deleting $(du -sk "$D" | awk '{printf "%.1f GB", $1/1048576}')  $D"
  rm -rf -- "$D" || echo "rm failed: $D"
done
sync
sleep 5
echo "$(hostname -s): container free after: $(cfree)"
if kept_ok; then echo "Qwen4 lane files intact after the delete"; else echo "WARNING: the Qwen4 lane's files are NOT intact"; exit 3; fi
