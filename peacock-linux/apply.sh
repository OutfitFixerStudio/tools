#!/usr/bin/env bash
# Point a Heroic-installed HITMAN 3 at a local Peacock server (peacock@user, 127.0.0.1:8780).
# HEROIC_APP = the game's app name in Heroic (the file name in GamesConfig/, without .json).
# DRY RUN unless --yes.
#
#   apply.sh               dry run: checks + what would happen, changes nothing
#   apply.sh --yes         backups, then set Heroic's per-game "before launch" script to peacock-prelaunch.sh
#   apply.sh --undo        dry run of the undo
#   apply.sh --undo --yes  put game-config.json back from the backup -> the game uses IOI's servers again
#   apply.sh --backup-userdata   only snapshot srv-user/userdata + contractSessions (before/after a progress transfer)
#
# What --yes changes: ONE key in Heroic's GamesConfig/$HEROIC_APP.json (beforeLaunchScriptPath). Nothing in the game
# install, the prefix, the saves or system config. The patch itself lives in game memory, per launch.
# Backups (in $PEACOCK_ROOT/backups/<ts>/): the Heroic game config, the prefix's save folder (tar), srv-user/userdata.
# Refuses while the user's HITMAN 3 runs and while Heroic runs (Heroic keeps its config in memory and could write the
# old one back).
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
HEROIC_APP=${HEROIC_APP:?set HEROIC_APP (see Heroic's GamesConfig/ folder)}
HEROIC_CFG=${HEROIC_CFG:-$HOME/.var/app/com.heroicgameslauncher.hgl/config/heroic}
HC=$HEROIC_CFG/GamesConfig/$HEROIC_APP.json
SCRIPT=$HERE/peacock-prelaunch.sh
PREFIX=${HEROIC_GAME_PREFIX:-"$HOME/Games/Heroic/Prefixes/HITMAN 3"}
SAVES="$PREFIX/drive_c/users/steamuser/AppData/Roaming/IO Interactive"
PEACOCK_ROOT=${PEACOCK_ROOT:-$HOME/peacock}
SRV=$PEACOCK_ROOT/srv-user
BK=$PEACOCK_ROOT/backups
TS=$(date +%Y%m%d-%H%M%S)

APPLY=0 UNDO=0 UDONLY=0
for a in "$@"; do
    case "$a" in
    --yes) APPLY=1 ;;
    --undo) UNDO=1 ;;
    --backup-userdata) UDONLY=1 ;;
    *) echo "unknown option $a" >&2; exit 2 ;;
    esac
done

snap_userdata() {   # btrfs reflink copy of the user's Peacock profile data (cheap, instant)
    local d="$BK/$TS-$1"
    mkdir -p "$d"
    for x in userdata contractSessions options.ini; do
        [ -e "$SRV/$x" ] && cp -a --reflink=auto "$SRV/$x" "$d/"
    done
    echo "Peacock user data snapshot: $d"
}
if [ "$UDONLY" = 1 ]; then snap_userdata userdata; exit 0; fi

if pgrep -x -i hitman3.exe >/dev/null 2>&1; then
    echo "HITMAN 3 is running: close it first." >&2; exit 1
fi
if pgrep -x heroic >/dev/null 2>&1; then
    echo "Heroic is running: close it first (it may write its in-memory config back over the change)." >&2
    [ "$APPLY" = 1 ] && exit 1
fi
cur=$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]].get("beforeLaunchScriptPath") or "")' "$HC" "$HEROIC_APP")

if [ "$UNDO" = 0 ]; then
    [ "$cur" = "$SCRIPT" ] && { echo "already applied (beforeLaunchScriptPath = $SCRIPT)"; exit 0; }
    [ -z "$cur" ] || { echo "game-config.json already has another before-launch script ($cur): not touching it." >&2; exit 1; }
    systemctl --user is-active --quiet peacock@user.service || echo "NOTE: peacock@user is not running (systemctl --user enable --now peacock@user)"
    echo "will: back up game-config.json + the save folder + srv-user data to $BK/$TS-*, then set beforeLaunchScriptPath of beforeLaunchScriptPath = $SCRIPT"
    [ "$APPLY" = 1 ] || { echo "dry run only; add --yes"; exit 0; }
    mkdir -p "$BK/$TS-apply"
    cp -p "$HC" "$BK/$TS-apply/game-config.json"
    sha256sum "$HC" | cut -d' ' -f1 >"$BK/$TS-apply/game-config.json.sha256"
    tar -C "$(dirname "$SAVES")" -cf "$BK/$TS-apply/saves-IO-Interactive.tar" "$(basename "$SAVES")"
    snap_userdata before-apply
    python3 -I - "$HC" "$SCRIPT" "$HEROIC_APP" <<'EOF'
import json, os, sys
p, s = sys.argv[1], sys.argv[2]
d = json.load(open(p))
d[sys.argv[3]]["beforeLaunchScriptPath"] = s
tmp = p + ".peacock-tmp"
json.dump(d, open(tmp, "w"), indent=2)
os.replace(tmp, p)
EOF
    echo "applied. Backups: $BK/$TS-apply. Undo: $0 --undo --yes"
else
    [ "$cur" = "$SCRIPT" ] || { echo "not applied (beforeLaunchScriptPath = '${cur}')"; exit 0; }
    echo "will: clear beforeLaunchScriptPath (IOI servers again; other Heroic settings and the Peacock data in $SRV are kept)"
    [ "$APPLY" = 1 ] || { echo "dry run only; add --yes"; exit 0; }
    cp -p "$HC" "$BK/$TS-undo-game-config.json.before-undo"
    python3 -I - "$HC" "" "$HEROIC_APP" <<'EOF'
import json, os, sys
p = sys.argv[1]
d = json.load(open(p))
d[sys.argv[3]]["beforeLaunchScriptPath"] = ""
tmp = p + ".peacock-tmp"
json.dump(d, open(tmp, "w"), indent=2)
os.replace(tmp, p)
EOF
    echo "undone (copy before the undo: $BK/$TS-undo-game-config.json.before-undo; full pre-apply copy in $BK/*-apply/)"
fi
