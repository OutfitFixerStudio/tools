# peacock-linux: Peacock for HITMAN 3 on Linux (Heroic / Proton), no Windows tools

[Peacock](https://github.com/thepeacockproject/Peacock) (AGPL-3.0) is a local replacement for HITMAN 3's online
servers. These scripts run it natively on Linux and redirect a Proton game to it. Nothing in the game install or the
prefix is modified: the patch lives in game memory for one launch.

| file | what |
|---|---|
| `peacock@.service` | systemd **user** unit template, one instance per data dir (`peacock@user`, `peacock@test`, ...). Plain `node chunk0.js`. Uses ~100-150 MB RSS and almost no CPU, so it's fine to leave running |
| `peacock-prelaunch.sh` | Heroic "before launch" script. It checks the server, then waits in a detached helper until `HITMAN3.exe` runs. It then runs `PeacockPatcher.exe --headless --domain host:port --use-http` with the game's own Proton wine and prefix (same wineserver), once a second until the patcher reports a result |
| `apply.sh` | sets / undoes that script in Heroic's per-game config. Dry run by default. Backs up the config, the save folder and the Peacock userdata |
| `peacock_launch.sh` | the same patch loop for scripted runs: `peacock_launch.sh PROTON_DIR PATCHER_EXE host:port LOG game-command...` |

## Setup

1. Unpack a Peacock release into `~/peacock/srv-user/`. The Linux zip works; node 24 is needed.
2. Write `srv-user/peacock.env` with `PORT=8780` (and `HOST=127.0.0.1`).
3. Install and start the unit:

       cp peacock@.service ~/.config/systemd/user/
       systemctl --user enable --now peacock@user

4. Close Heroic, then point the game at the server:

       HEROIC_APP=<app name from Heroic's GamesConfig/> ./apply.sh          # dry run
       HEROIC_APP=<app name> ./apply.sh --yes

5. Optional: transfer your official progression with Peacock's progression-transfer feature, from its web UI.

## Notes

- Port 80 is not needed. The patcher's `--domain` takes `host:port`, and Peacock builds every URL from the request's
  Host header.
- The game still needs the internet at launch for the platform login.
- Several instances (e.g. one for test copies of the game) keep fully separate profiles: one data dir and one port
  each.
- Variables: `PEACOCK_ROOT` (default `~/peacock`), `PEACOCK_SRV`, `PEACOCK_DOMAIN`, `HEROIC_CFG`,
  `HEROIC_GAME_PREFIX`.
