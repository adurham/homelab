#!/bin/bash
# qwen_inventory.sh -- every Qwen-named model, drafter or cache on this Studio: size, age, hard links, open files, what it is (read-only; run as: ssh HOST 'bash -s' < qwen_inventory.sh)
gb() { awk '{printf "%6.1f GB", $1/1048576}'; }
cfree() { diskutil info / | grep -a 'Container Free Space' | sed -E 's/.*: +([0-9.]+ GB).*/\1/'; }
M=$HOME/.exo/models
echo "== $(hostname -s): container free $(cfree)"
echo "-- $M (every entry):"
for e in "$M"/*; do
  n=$(basename "$e")
  if [ -L "$e" ]; then echo "  link  $n -> $(readlink "$e")"; continue; fi
  [ -d "$e" ] || { echo "  file  $n"; continue; }
  kb=$(du -sk "$e" 2>/dev/null | awk '{print $1}')
  multi=$(find "$e" -type f -links +1 2>/dev/null | wc -l | tr -d ' ')
  case "$n" in *[Qq]wen*) op=$(lsof +D "$e" 2>/dev/null | wc -l | tr -d ' ');; *) op=-;; esac
  mt=$(grep -a -m1 '"model_type"' "$e/config.json" 2>/dev/null | tr -d ' ,' | cut -c1-40)
  printf '  dir   %-60s %s  %s  hardlinked-files %-3s open %-2s %s\n' "$n" "$(echo "${kb:-0}" | gb)" "$(stat -f '%Sm' -t '%Y-%m-%d' "$e")" "$multi" "$op" "$mt"
done
echo "-- the live Qwen4 lane's files (must stay):"
V="$M/mlx-community--Qwen4-35B-A3B-oQ8e-mtp-ple-view"
# shellcheck disable=SC2010  # shard names carry no spaces; the suffix count is what is wanted
echo "   view shards: $(ls "$V" 2>/dev/null | grep -c safetensors)   .view-ok: $(test -e "$V/.view-ok" && echo yes || echo NO)   lane path resolves: $(test -e "$M/mlx-community--Qwen4-35B-A3B-oQ8e-mtp/model.safetensors.index.json" && echo yes || echo NO)   drafter: $(test -d "$M/qwen4-35b-a3b-oQ8e-mtp-drafter" && echo present || echo MISSING)"
echo "-- other Qwen-named directories >= 100 MB (outside the models dir and repos):"
{ find "$HOME/.exo" "$HOME/llm" "$HOME/.local" "$HOME/bin" "$HOME/Library/Caches" -maxdepth 6 -type d -iname '*qwen*' -not -path "$M/*" 2>/dev/null
  find "$HOME/.cache" -maxdepth 6 -path "$HOME/.cache/uv" -prune -o -type d -iname '*qwen*' -print 2>/dev/null; } | while read -r d; do
  kb=$(du -sk "$d" 2>/dev/null | awk '{print $1}')
  [ "${kb:-0}" -ge 102400 ] && printf '  %s  %s\n' "$(echo "$kb" | gb)" "$d"
done
echo "-- mlx-vlm prompt caches (one folder per model):"
du -sk "$HOME"/.cache/mlx-vlm/* "$HOME"/.cache/mlx-vlm/apc/* 2>/dev/null | sort -n | tail -n 8 | awk '{printf "  %6.1f GB  %s\n", $1/1048576, $2}'
echo "-- scripts and cron lines on this Studio that name an old Qwen:"
grep -a -n -i -E 'qwen3\.|qwen38|qwen3-|qwen3_' "$HOME"/bin/* "$HOME"/llm/run/* 2>/dev/null | cut -c1-190 | head -n 8
crontab -l 2>/dev/null | grep -a -i qwen | cut -c1-170 | head -n 3
echo "-- end"
