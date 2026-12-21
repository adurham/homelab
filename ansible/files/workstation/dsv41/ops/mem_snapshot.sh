#!/bin/bash
# mem_snapshot.sh -- one Studio's memory picture in GB (read-only; run as: ssh HOST 'bash -s' < mem_snapshot.sh)
PS=$(vm_stat | awk '/page size of/{print $8}')
vm_stat | awk -v ps="$PS" '
/^Pages free/{f=$3} /^Pages active/{a=$3} /^Pages inactive/{i=$3} /^Pages speculative/{s=$3} /^Pages wired down/{w=$4} /^Pages purgeable/{p=$3}
/^Pages occupied by compressor/{c=$5} /^File-backed pages/{fb=$3} /^Anonymous pages/{an=$3}
END{g=1073741824; printf "wired %.1f | active %.1f | inactive %.1f | speculative %.1f | free %.1f | compressor %.1f | (file-backed %.1f, anonymous %.1f, purgeable %.1f) GB\n", w*ps/g, a*ps/g, i*ps/g, s*ps/g, f*ps/g, c*ps/g, fb*ps/g, an*ps/g, p*ps/g}'
echo "total $(sysctl -n hw.memsize | awk '{printf "%.0f GB", $1/1073741824}') | GPU wired limit $(sysctl -n iogpu.wired_limit_mb 2>/dev/null) MB | swap: $(sysctl -n vm.swapusage | sed -E 's/ +/ /g')"
memory_pressure 2>/dev/null | grep -a "free percentage"
echo "largest processes by resident size:"
ps -axo rss=,pid=,command= | sort -rn | head -n 4 | awk '{printf "  %.1f GB  pid %s  %s %s %s\n", $1/1048576, $2, $3, $4, $5}' | cut -c1-150
echo "the lane's own accounting (last lines of ~/exo.log):"
sed -e 's/\x1b\[[0-9;]*m//g' ~/exo.log | grep -a -E "PREFILLMEM|ROUNDMEM" | tail -n 2 | cut -c1-300
