#!/bin/bash
# drafter_to_vault.sh -- put the locally built Qwen3.8 MTP drafter (Studio 1, 1.4 GB, not on Hugging Face and not in the vault archive) next to the archived Qwen3.8 model, hash-verified,
# BEFORE it is deleted from Studio 1. Aborts without touching anything on Studio 1.
set -u -o pipefail
SRC='.exo/models/qwen38-mtp-drafter-v2'
DEST=/mnt/vault/studio-model-archive-20261217
S1SSH="-o BatchMode=yes -o ConnectTimeout=10 -o HostKeyAlias=macstudio-m4-1 -o IdentitiesOnly=yes -i $HOME/.ssh/id_mac_fleet"
S1=adam.durham@192.168.86.77
fail() { echo "DRAFTER_TO_VAULT ABORTED: $*  (nothing was deleted)"; exit 1; }
[ -d "$DEST" ] || fail "no $DEST"
[ ! -e "$DEST/qwen38-mtp-drafter-v2" ] || fail "$DEST/qwen38-mtp-drafter-v2 already exists"
ssh $S1SSH $S1 "cd $SRC && find . -type f | sort | xargs shasum -a 256" > /tmp/drafter_s1.sha || fail "hashing on Studio 1"
N=$(wc -l < /tmp/drafter_s1.sha)
[ "$N" -ge 3 ] || fail "only $N files hashed"
scp -q -r $S1SSH "$S1:$SRC" "$DEST/" || fail "scp"
( cd "$DEST/qwen38-mtp-drafter-v2" && find . -type f | sort | xargs sha256sum ) > /tmp/drafter_vault.sha || fail "hashing the copy"
diff /tmp/drafter_s1.sha /tmp/drafter_vault.sha > /dev/null || fail "hashes differ"
cp /tmp/drafter_s1.sha "$DEST/sha.qwen38-mtp-drafter-v2.txt"
printf 'qwen38-mtp-drafter-v2: the MTP drafter split out of mlx-community/Qwen3.8-Flash-Next-oQ4-mtp on Studio 1 (2026-11-30; recipe: skill mac-studio-llm-serving, references/mlx-vlm-mtp-drafter.md). Not on Hugging Face.\nCopied here 2026-12-20 before it was deleted from Studio 1; sha256 of every file in sha.qwen38-mtp-drafter-v2.txt. It belongs to the Qwen3.8 lane archived beside it.\n' > "$DEST/qwen38-mtp-drafter-v2.README.txt"
echo "OK: $N files, $(du -sk "$DEST/qwen38-mtp-drafter-v2" | awk '{printf "%.2f GB", $1/1048576}') in the vault, every sha256 matches Studio 1"
