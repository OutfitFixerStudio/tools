#!/bin/sh
# Heroic "before launch" script for HITMAN 3. It points the game at a local Peacock server (peacock@user,
# port 8780).
# Heroic runs it inside its flatpak sandbox and waits for it to exit. So it only checks the server, starts a detached
# copy of itself (--helper) and returns at once.
# The helper waits until HITMAN3.exe runs (5 min at most). Then it runs PeacockPatcher.exe in headless mode in the
# game's prefix with the game's Proton wine, which means the same wineserver. It repeats that once a second until the
# patcher reports a result, as the GUI patcher's 1 s timer does. The patch lives in game memory only: nothing in the
# game install or prefix changes.
# Log: $PEACOCK_SRV/logs/prelaunch-patcher.log
# Turn Peacock off: clear the script in Heroic (or run apply.sh --undo --yes). The game then uses IOI's servers.
DOMAIN=${PEACOCK_DOMAIN:-127.0.0.1:8780}
PEACOCK_SRV=${PEACOCK_SRV:-"$HOME/peacock/srv-user"}
PATCHER=$PEACOCK_SRV/PeacockPatcher.exe
LOG=$PEACOCK_SRV/logs/prelaunch-patcher.log
PREFIX=${HEROIC_GAME_PREFIX:-"$HOME/Games/Heroic/Prefixes/HITMAN 3"}
PROTON_BIN=$(printf '%s' "$HEROIC_GAME_SETTINGS" | sed -n 's/.*"wineVersion":{[^}]*"bin":"\([^"]*\)".*/\1/p')
WINE="$(dirname "${PROTON_BIN:-/nonexistent/x}")/files/bin/wine"

if [ "$1" = "--helper" ]; then
    i=0
    # wait for the game process (in this sandbox): the patcher must never be the one that starts the prefix's wineserver
    until pgrep -x -i hitman3.exe >/dev/null 2>&1; do
        i=$((i + 1)); [ "$i" -gt 300 ] && { echo "$(date +%T) game did not start within 5 min"; exit 0; }
        sleep 1
    done
    echo "$(date +%T) game process up after ${i}s"
    n=0
    while [ "$n" -lt 120 ] && pgrep -x -i hitman3.exe >/dev/null 2>&1; do
        n=$((n + 1))
        out=$(WINEPREFIX="$PREFIX/pfx" WINEDEBUG=-all "$WINE" "$PATCHER" --headless --domain "$DOMAIN" --use-http \
              2>/dev/null | tr -d '\r')
        case "$out" in
        *"Successfully patched"*|*"Failed to patch"*|*"Access denied"*)
            echo "$(date +%T) try $n: $out" | grep -v '^$'; exit 0 ;;
        esac
        sleep 1
    done
    echo "$(date +%T) NOT patched after $n tries"
    exit 0
fi

mkdir -p "$(dirname "$LOG")"
echo "=== $(date '+%F %T') prelaunch: domain $DOMAIN, prefix $PREFIX, wine $WINE" >>"$LOG"
if ! curl -s -m 3 -o /dev/null "http://$DOMAIN/config/pc-prod/8_28_0"; then
    echo "Peacock not answering at $DOMAIN: this launch uses IOI's servers (host: systemctl --user start peacock@user)" >>"$LOG"
    exit 0
fi
if [ ! -x "$WINE" ] || [ ! -f "$PATCHER" ]; then
    echo "missing $WINE or $PATCHER: not patching" >>"$LOG"
    exit 0
fi
setsid "$0" --helper >>"$LOG" 2>&1 </dev/null &
exit 0
