#!/bin/bash
# Bring up the slot's WireGuard interface from the conf in $WG_CONF (a secret; never printed) and wait for a handshake
# with every peer.   wg-up.sh up | down
# Prints only counts. The peers' tunnel addresses go to $RUNNER_TEMP/wgb-peers (not to the log).
set -euo pipefail
IF=wgb
case "${1:-}" in
up)
  [ -n "${WG_CONF:-}" ] || { echo "no WireGuard conf for this slot"; exit 1; }
  command -v wg-quick > /dev/null || sudo apt-get install -y -qq wireguard-tools > /dev/null 2>&1
  sudo install -d -m 700 /etc/wireguard
  printf '%s\n' "$WG_CONF" | sudo tee /etc/wireguard/$IF.conf > /dev/null
  sudo chmod 600 /etc/wireguard/$IF.conf
  sudo wg-quick up $IF > /dev/null 2>&1
  sudo wg show $IF allowed-ips | awk '{print $2}' | sed 's#/32##' > "$RUNNER_TEMP/wgb-peers"
  n=$(wc -l < "$RUNNER_TEMP/wgb-peers"); ok=0
  for ip in $(cat "$RUNNER_TEMP/wgb-peers"); do ping -c 1 -W 2 "$ip" > /dev/null 2>&1 || true; done
  for _ in $(seq 1 30); do   # (bounded: at most 30 x 1 s for the handshakes)
    ok=$(sudo wg show $IF latest-handshakes | awk '$2 > 0' | wc -l)
    [ "$ok" -ge "$n" ] && break
    sleep 1
  done
  echo "wireguard up: $ok/$n peers handshaken" ;;
down)
  sudo wg-quick down $IF > /dev/null 2>&1 || true
  sudo rm -f /etc/wireguard/$IF.conf ;;
*) echo "usage: $0 up|down"; exit 2 ;;
esac
