#!/bin/bash
# Sample memory every N seconds into a CSV (runs on a Studio). Usage: memwatch.sh <out.csv> [interval_s]
# Columns are GiB except swap (MiB). wired = what the model + GPU buffers pin; filebacked ~ page cache incl. mmapped Engram.
out=${1:-/tmp/r1_mem.csv}
iv=${2:-5}
echo "epoch,free_gb,active_gb,inactive_gb,speculative_gb,wired_gb,compressor_gb,filebacked_gb,swap_used_mb" > "$out"
while true; do
  sw=$(sysctl -n vm.swapusage | awk '{print $6}' | tr -d 'M')
  vm_stat | awk -v ts="$(date +%s)" -v sw="$sw" '
    /page size of/        {ps=$8}
    /^Pages free/         {f=$3}
    /^Pages active/       {a=$3}
    /^Pages inactive/     {i=$3}
    /^Pages speculative/  {s=$3}
    /^Pages wired down/   {w=$4}
    /occupied by compressor/ {c=$5}
    /^File-backed pages/  {fb=$3}
    END {g=ps/1073741824; printf "%d,%.1f,%.1f,%.1f,%.1f,%.1f,%.1f,%.1f,%s\n", ts, f*g, a*g, i*g, s*g, w*g, c*g, fb*g, sw}' >> "$out"
  sleep "$iv"
done
