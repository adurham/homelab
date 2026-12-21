#!/bin/bash
# disk_inspect.sh -- where one Studio's disk goes (read-only; run as: ssh HOST 'bash -s' < disk_inspect.sh)
gb() { awk '{printf "%7.1f GB  %s\n", $1/1048576, $2}'; }
echo "df: $(df -h / | tail -n 1 | awk '{print $4 " free of " $2 " (" $5 " used)"}')   purgeable per diskutil: $(diskutil info / 2>/dev/null | grep -a -i -E 'Purgeable|Container Free Space' | sed -E 's/ +/ /g' | tr '\n' ';' | cut -c1-200)"
echo "-- local APFS snapshots:"; tmutil listlocalsnapshots / 2>&1 | head -n 8
echo "-- hidden dirs in ~:"; du -sk ~/.[A-Za-z]* 2>/dev/null | sort -n | tail -n 8 | gb
echo "-- ~/Library:"; du -sk ~/Library/* 2>/dev/null | sort -n | tail -n 5 | gb
echo "-- ~/llm:"; du -sk ~/llm/* 2>/dev/null | sort -n | tail -n 8 | gb; echo "   current -> $(readlink ~/llm/current 2>/dev/null)"
echo "-- ~/.exo/models (over 1 GB):"; du -sk ~/.exo/models/* 2>/dev/null | sort -n | awk '$1>1048576' | gb
echo "-- ~/Downloads:"; du -sk ~/Downloads/* 2>/dev/null | sort -n | tail -n 5 | gb
echo "-- ~/repos:"; du -sk ~/repos/* 2>/dev/null | sort -n | tail -n 4 | gb
echo "-- Trash: $(du -sk ~/.Trash 2>/dev/null | awk '{printf "%.1f GB", $1/1048576}')"
echo "-- is ~/dsv41-repack in use?"
echo "   open files: $(lsof +D ~/dsv41-repack 2>/dev/null | wc -l | tr -d ' ')"
RP=$(ps -axo pid,command | grep -a -E 'multiprocessing.spawn|runner' | grep -a -v -E 'grep|resource_tracker' | head -n 1 | awk '{print $1}')
echo "   runner env mentions repack: $(ps eww -p "$RP" -o command= 2>/dev/null | tr ' ' '\n' | grep -a -i -c repack)"
echo "   files: $(ls ~/dsv41-repack | wc -l | tr -d ' ') entries, $(du -sk ~/dsv41-repack | awk '{printf "%.1f GB", $1/1048576}'); newest $(ls -t ~/dsv41-repack | head -n 1)"
echo "   source checkpoint present: $(ls ~/.exo/models/LibertAIDAI--DeepSeek-V4.1-Flash-1214-EXL3-2.9bpw/model.safetensors.index.json 2>&1 | tail -n 1)"
