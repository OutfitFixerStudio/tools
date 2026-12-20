#!/bin/bash
# wgtest.sh: path + throughput test of every peer seed (run after wg-up.sh up; see wgtest.yml).
# Public output: per seed its role (origin / mirror), handshake age, route device, hop count, ping, /health latency,
# 1 MiB range read cold + warm, optional big-file throughput. The full report (incl. endpoints and tracepath) goes to
# the origin seed as PUT /report/wgb-$SLOT (not to this log).
set -uo pipefail
IF=wgb; P=8480; A="Authorization: Bearer $HM3_DIST_TOKEN"
R=$RUNNER_TEMP/wgtest.json
py() { python3 -I -c "$@"; }
echo '{}' > "$R"
add() { py 'import json,sys; d=json.load(open(sys.argv[1])); d.setdefault(sys.argv[2], {})[sys.argv[3]] = sys.argv[4]; json.dump(d, open(sys.argv[1], "w"))' "$R" "$@"; }
hs=$(sudo wg show $IF latest-handshakes); ep=$(sudo wg show $IF endpoints); ips=$(sudo wg show $IF allowed-ips)
origin=""
for ip in $(cat "$RUNNER_TEMP/wgb-peers"); do
  pk=$(echo "$ips" | awk -v ip="$ip/32" '$2 == ip {print $1}')
  age=$(( $(date +%s) - $(echo "$hs" | awk -v k="$pk" '$1 == k {print $2}') ))
  dev=$(ip route get "$ip" | grep -o 'dev [^ ]*' | cut -d' ' -f2)
  hops=$(tracepath -n -m 5 "$ip" 2>/dev/null | grep -cE '^ ?[0-9]+:' || true)
  rtt=$(ping -c 5 -q -W 2 "$ip" 2>/dev/null | awk -F/ '/^rtt/ {print $5}')
  h=$(curl -s -m 10 -H "$A" -w ' %{time_total}' "http://$ip:$P/health")
  role=$(echo "$h" | py 'import sys,json; s=sys.stdin.read().rsplit(" ",1)[0]; print("mirror" if json.loads(s).get("mirror") else "origin")' 2>/dev/null || echo "down")
  ht=$(echo "$h" | awk '{print $NF}')
  c1=$(curl -s -m 30 -H "$A" -r 0-1048575 -o /dev/null -w '%{time_total}' "http://$ip:$P/probe/16m.bin")
  c2=$(curl -s -m 30 -H "$A" -r 1048576-2097151 -o /dev/null -w '%{time_total}' "http://$ip:$P/probe/16m.bin")
  big=""
  if [ "$BIG" = true ]; then
    big=$(curl -s -m 600 -H "$A" -o /dev/null -w '%{size_download} %{speed_download}' "http://$ip:$P/probe/big.bin" | awk '{printf "%.0f MB at %.1f MB/s", $1/1e6, $2/1e6}')
  fi
  echo "seed $role: handshake ${age}s ago, route dev $dev, $hops hop(s), ping ${rtt:-?} ms, health ${ht}s, 1 MiB cold ${c1}s warm ${c2}s${big:+, big $big}"
  [ "$role" = origin ] && origin=$ip
  add "$ip" role "$role"; add "$ip" endpoint "$(echo "$ep" | awk -v k="$pk" '$1 == k {print $2}')"
  add "$ip" route "$(ip route get "$ip" | head -1)"; add "$ip" tracepath "$(tracepath -n -m 5 "$ip" 2>&1 | head -8)"
  add "$ip" numbers "hs=${age}s ping=${rtt} health=${ht} cold=${c1} warm=${c2} big=${big}"
done
if [ -n "$origin" ]; then
  curl -s -m 10 -H "$A" -X PUT --data-binary "@$R" "http://$origin:$P/report/wgb-$SLOT" -o /dev/null -w 'report sent (%{http_code})\n'
fi
[ -n "$origin" ] || { echo "no origin seed answered"; exit 1; }
