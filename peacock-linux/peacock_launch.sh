#!/bin/sh
# Launch wrapper for scripted / test runs of the game under Proton. It starts the game, then PeacockPatcher.exe in headless mode
# in the SAME prefix and Proton (inherited env), so the patcher can open the game process. The patcher rewrites the
# game's config domain to http://<domain> in memory.
# The headless patcher is one-shot: it patches the processes that exist at that moment and exits. It reports "not
# ready" until the game has set its Online_ConfigDomain variable. So it is re-run once per second, as the GUI patcher's
# timer does, until it logs a result or PEACOCK_PATCH_TRIES runs out.
# usage: peacock_launch.sh PROTON_DIR PATCHER_EXE DOMAIN PATCHER_LOG GAME_COMMAND... (the normal "python3 proton run HITMAN3.exe args")
# Kill the session (or wineserver -k) to end the game and the patcher together.
PROTON=$1 PATCHER=$2 DOMAIN=$3 PLOG=$4
shift 4
"$@" &
GAME=$!
echo "peacock_launch: game started; patcher --headless --domain $DOMAIN --use-http" >&2
: >"$PLOG"
# let proton set up the prefix and start the wineserver first; the game reads its config domain ~20-30 s in
sleep "${PEACOCK_PATCH_DELAY_S:-8}"
n=0
while [ "$n" -lt "${PEACOCK_PATCH_TRIES:-120}" ] && kill -0 "$GAME" 2>/dev/null; do
    n=$((n + 1))
    echo "--- try $n $(date +%T.%N | cut -c1-12)" >>"$PLOG"
    # plain wine of the same Proton on the game's prefix = the game's wineserver (proton run hides the patcher's stdout)
    WINEPREFIX="$STEAM_COMPAT_DATA_PATH/pfx" WINEDEBUG=-all "$PROTON/files/bin/wine" "$PATCHER" --headless \
        --domain "$DOMAIN" --use-http 2>/dev/null | tr -d '\r' >>"$PLOG"
    if grep -q -e 'Successfully patched' -e 'Failed to patch' -e 'Access denied' "$PLOG"; then
        break
    fi
    sleep 1
done
grep -q 'Successfully patched' "$PLOG" && echo "peacock_launch: patched after $n tries" >&2 \
    || echo "peacock_launch: NOT patched after $n tries (see $PLOG)" >&2
wait "$GAME"
