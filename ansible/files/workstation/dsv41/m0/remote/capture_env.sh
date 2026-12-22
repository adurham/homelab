#!/bin/bash
# Print the state a restore must return to (runs on a Studio, read-only).
sw_vers | tr '\n' ' '; echo
uname -a | cut -c1-140
echo "iogpu: wired_limit_mb=$(sysctl -n iogpu.wired_limit_mb) disable_wired_collector=$(sysctl -n iogpu.disable_wired_collector)"
uptime
echo "thermal: $(pmset -g therm 2>/dev/null | tr '\n' ' ')"
echo "swap: $(sysctl -n vm.swapusage)"
echo "-- qwen4 argv"; pgrep -fl "[m]lx_vlm.server" | cut -c1-300; pgrep -fl "[-]m exo .*--api-port 52600" | cut -c1-300
echo "-- crontab"; crontab -l 2>/dev/null
echo "-- hold/rig files"
# shellcheck disable=SC2010  # display only
ls -la ~/.exo 2>/dev/null | grep -E "hold|rig" || echo "(none)"
echo "-- exo checkout"; cd ~/repos/exo 2>/dev/null && echo "$(git rev-parse --short HEAD) $(git branch --show-current)"
echo "-- exo venv pins"; ~/repos/exo/.venv/bin/python -c "import importlib.metadata as m; print({p: m.version(p) for p in ('mlx','mlx-lm','mlx-vlm','exo')})" 2>&1 | tail -1
echo "-- qwen4 release"; readlink ~/llm/current 2>/dev/null
echo "-- disk"; df -g / | tail -1
