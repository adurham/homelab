#!/bin/bash
# Runs on Studio 1. Does killing a held ssh client stop the remote process? (stand-in: `sleep 297` on Studio 2, started the way the
# launcher's EXO_LAUNCH_HOLD_SESSION mode starts exo: ssh -T, zsh -l -c '<cmd> & P=$!; wait $P', stdin from /dev/null)
ssh -T -o BatchMode=yes -o ServerAliveInterval=15 macstudio-m4-2 "zsh -l -c 'sleep 297 & P=\$!; wait \$P'" </dev/null >/dev/null 2>&1 &
HP=$!
sleep 4
count() { ssh -o BatchMode=yes macstudio-m4-2 'ps -axo command | grep -c "[s]leep 297"'; }
echo "held ssh client pid on S1: $HP; remote sleep processes on S2 while held: $(count)"
kill "$HP"
sleep 4
left=$(count)
echo "after killing the ssh client: remote sleep processes still on S2: $left"
if [ "$left" != 0 ]; then
  ssh -o BatchMode=yes macstudio-m4-2 'for p in $(ps -axo pid,command | grep "[s]leep 297" | awk "{print \$1}"); do kill $p; done'
  sleep 1; echo "cleanup done; left: $(count)"
fi
