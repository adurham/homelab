#!/bin/bash
# Install the R1 Studio-local guard as ONE cron line (marker R1-LOCAL-GUARD), keeping every other cron line exactly as it was.
#   install_guard.sh <1|2> <max_hold_seconds>
# The previous crontab is kept in ~/exo-r1-traces/crontab.before. Prints a one-line summary.
D="$HOME/exo-r1-traces"
mkdir -p "$D/bin"
rm -f "$D/IS_STUDIO1" "$D/IS_STUDIO2" "$D/guard_fired" "$D/rigcount"
touch "$D/IS_STUDIO$1"
crontab -l 2>/dev/null > "$D/crontab.before"
grep -v R1-LOCAL-GUARD "$D/crontab.before" > /tmp/r1_cron_new
echo "* * * * * R1_MAX_AGE=$2 /bin/bash $D/bin/r1_local_guard.sh >/dev/null 2>&1 # R1-LOCAL-GUARD" >> /tmp/r1_cron_new
crontab /tmp/r1_cron_new && rm -f /tmp/r1_cron_new
echo "crontab lines: before=$(wc -l < "$D/crontab.before" | tr -d ' ') now=$(crontab -l | wc -l | tr -d ' ') guard_lines=$(crontab -l | grep -c R1-LOCAL-GUARD) max_hold=${2}s"
