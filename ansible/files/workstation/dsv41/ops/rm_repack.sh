#!/bin/bash
# rm_repack.sh -- delete ~/dsv41-repack on ONE Studio (run as: ssh HOST 'bash -s' < rm_repack.sh).
# It is the per-rank repack of the checkpoint that only the streamed-experts lane read (repack_build_studio.sh regenerates it in ~26 min); the resident lane and start_cluster.sh never open it.
# Aborts, deleting nothing, unless: the directory is exactly the expected path, no process holds a file in it, no file in it is hard-linked elsewhere (so the space really comes back), and the checkpoint it can be rebuilt from is present.
set -u
D=/Users/adam.durham/dsv41-repack
free() { diskutil info / | grep -a 'Container Free Space' | sed -E 's/.*: ([0-9.]+ GB).*/\1/'; }
[ "$HOME/dsv41-repack" = "$D" ] || { echo "ABORT: unexpected HOME $HOME"; exit 9; }
[ -d "$D" ] && [ ! -L "$D" ] || { echo "ABORT: $D is not a plain directory"; exit 2; }
OPEN=$(lsof +D "$D" 2>/dev/null | wc -l | tr -d ' ')
[ "$OPEN" = 0 ] || { echo "ABORT: $OPEN open files under $D"; exit 3; }
MULTI=$(find "$D" -type f -links +1 | wc -l | tr -d ' ')
[ "$MULTI" = 0 ] || { echo "ABORT: $MULTI files in $D have more than one hard link"; exit 4; }
[ -e /Users/adam.durham/.exo/models/LibertAIDAI--DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw/model.safetensors.index.json ] || { echo "ABORT: the checkpoint is missing"; exit 5; }
echo "$(hostname -s): $(ls "$D" | wc -l | tr -d ' ') entries, $(du -sk "$D" | awk '{printf "%.1f GB", $1/1048576}'); container free before: $(free)"
rm -rf "$D" || { echo "rm failed"; exit 6; }
sync
sleep 5
echo "$(hostname -s): deleted; container free after: $(free); df: $(df -h /System/Volumes/Data | tail -n 1 | awk '{print $4 " free, " $5 " used"}')"
