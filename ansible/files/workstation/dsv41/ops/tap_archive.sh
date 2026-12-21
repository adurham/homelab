#!/bin/bash
# tap_archive.sh -- move the 47.7 GB hidden-state tap dump of 2026-12-16 off Studio 2 (its disk is 99 % full) onto the vault, and delete it from Studio 2 ONLY after a byte-exact check.
# The study that used it is finished and its results are on the vault (window/tap_study_warm, tap_report.json, tap_study_full.cache.npz); this keeps the raw file as well.
# Impact on the live lane (idle): the read bypasses the page cache (F_NOCACHE) and is capped at 80 MB/s over the LAN (the Thunderbolt link that carries the lane's tensors is not touched).
# Checks before the delete: source size + mtime unchanged, sha256 of the bytes sent == sha256 of the bytes received, vault copy has the right size and READS BACK with the same hash.
set -u -o pipefail
S=$HOME/.hermes/cache/scratch
SRC='/Users/adam.durham/exo-r1-traces/tap_rank0.bin.prev-124139'
EXPECT=51257183360
DIR=/mnt/vault/dsv41-1214-m0/window/tap_raw_studio2
DEST=$DIR/tap_rank0.bin.prev-124139
PYS2=/Users/adam.durham/repos/exo/.venv/bin/python
RATE=80
exec > "$S/tap_archive.out" 2>&1
log() { echo "$(date +%T) $*"; }
fail() { log "TAP_ARCHIVE ABORTED: $*  (nothing was deleted)"; exit 1; }
S2() { ssh -o BatchMode=yes macstudio-m4-2 "$@"; }

log "start; Studio 2 disk before: $(S2 'df -h ~ | tail -n 1' | awk '{print $4 " free, " $5 " used"}')"
ST0=$(S2 "stat -f '%m %z' '$SRC'") || fail "cannot stat the source"
[ "${ST0#* }" = "$EXPECT" ] || fail "source size ${ST0#* } != expected $EXPECT"
[ -z "$(S2 "lsof '$SRC' 2>/dev/null | head -n 1")" ] || fail "the source file is open by a process"
FREE=$(df -B1 --output=avail /mnt/vault | tail -n 1 | tr -d ' ')
[ "$FREE" -gt $((EXPECT * 2)) ] || fail "the vault has only $FREE bytes free"
[ ! -e "$DEST" ] && [ ! -e "$DEST.part" ] || fail "$DEST (or its .part) already exists"
mkdir -p "$DIR" || fail "mkdir $DIR"
scp -q -o BatchMode=yes "$S/nocache_cat.py" macstudio-m4-2:/tmp/nocache_cat.py || fail "scp of the helper"

log "streaming $EXPECT bytes at <= ${RATE} MB/s (about 11 min)"
S2 "$PYS2 /tmp/nocache_cat.py '$SRC' $RATE 2>/tmp/nocache_cat.sha" | tee "$DEST.part" | sha256sum | awk '{print $1}' > "$S/tap_archive.recv_sha" || fail "the stream failed"
SRC_SHA=$(S2 "awk '/^sha256/{print \$2}' /tmp/nocache_cat.sha")
SRC_BYTES=$(S2 "awk '/^sha256/{print \$3}' /tmp/nocache_cat.sha")
RECV_SHA=$(cat "$S/tap_archive.recv_sha")
log "sent     sha256 ${SRC_SHA:-?} (${SRC_BYTES:-?} bytes)"
log "received sha256 ${RECV_SHA:-?}"
[ -n "$SRC_SHA" ] && [ "$SRC_SHA" = "$RECV_SHA" ] || fail "the sent and the received stream differ"
[ "$SRC_BYTES" = "$EXPECT" ] || fail "the helper sent $SRC_BYTES bytes, expected $EXPECT"
[ "$(stat -c %s "$DEST.part")" = "$EXPECT" ] || fail "the vault copy has the wrong size"

log "read-back of the vault copy (about 5 min)"
DISK_SHA=$(sha256sum "$DEST.part" | awk '{print $1}')
log "vault copy reads back as $DISK_SHA"
[ "$DISK_SHA" = "$SRC_SHA" ] || fail "the vault copy reads back with another hash"
mv "$DEST.part" "$DEST" || fail "rename of the vault copy"
printf '%s  tap_rank0.bin.prev-124139\n' "$SRC_SHA" > "$DIR/SHA256SUMS"
printf 'Raw hidden-state tap dump (EXO_TAP) of Studio 2, rank 0, written 2026-12-16 22:22 for the prefetch-predictor study (results: ../tap_study_warm, ../tap_report.json). Moved here 2026-12-20 from Studio 2 ~/exo-r1-traces/ to free its disk (99 %% full); sha256 in SHA256SUMS.\n' > "$DIR/README.txt"

ST1=$(S2 "stat -f '%m %z' '$SRC'") || fail "the source vanished before the delete"
[ "$ST1" = "$ST0" ] || fail "the source changed while it was copied ($ST0 -> $ST1)"
log "all checks passed; deleting the one file from Studio 2"
S2 "rm -f '$SRC' /tmp/nocache_cat.py /tmp/nocache_cat.sha" || fail "rm on Studio 2"
log "Studio 2 disk after: $(S2 'df -h ~ | tail -n 1' | awk '{print $4 " free, " $5 " used"}')"
log "vault: $(ls -la "$DEST" | awk '{print $5 " bytes"}'), $(df -h /mnt/vault | tail -n 1 | awk '{print $4 " free"}')"
log "TAP_ARCHIVE DONE"
