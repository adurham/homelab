#!/bin/bash
# Run on Studio 1, from an interactive ssh session (the Thunderbolt bridge is blocked for detached processes).
# Brings Studio 2's ~/repos/exo to exactly what start_cluster.sh would rsync there (same flags and excludes), over the
# Thunderbolt bridge (1.5 GB/s) instead of the Tailscale relay (3 MB/s), so the launcher's own rsync finds nothing to send.
#   presync_s2.sh [--dry-run]
set -u
KEY="$HOME/.ssh/id_ed25519_exo_automation"
SSH="ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR"
FLAGS="-a --delete"
[ "${1:-}" = "--dry-run" ] && FLAGS="-an --delete --stats"
rsync $FLAGS \
  --exclude '.venv/' --exclude '__pycache__/' --exclude '*.pyc' --exclude 'dashboard/node_modules/' \
  --exclude '.pytest_cache/' --exclude 'tmp/' \
  -e "$SSH" "$HOME/repos/exo/" "192.168.201.2:repos/exo/"
echo "presync rc=$?"
