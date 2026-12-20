# OutfitFixerStudio tools

Tools we built while modding HITMAN 3 (Glacier 2) on Linux. They are generic tools: no game data, no mod content.
Research quality. Use them, fork them, send fixes.

| folder | what |
|---|---|
| [`ai-tree/`](ai-tree) | read / edit / test HITMAN 3's compiled NPC behaviour trees (AIBZ): exact decoder + encoder, structural patcher, offline evaluator, reflected-type recovery from the exe |
| [`formats/`](formats) | Glacier resource readers / writers: fast numpy PRIM (mesh) vertex I/O, TEMP / TBLU (entity template) readers |
| [`build-dist/`](build-dist) | incremental + distributed builds for a Python asset pipeline: a read-recording dependency tracker (`lookdeps`), content-addressed pack store, seeds, queue, planner, workers, a byte-reproducible build image |
| [`peacock-linux/`](peacock-linux) | run [Peacock](https://github.com/thepeacockproject/Peacock) natively on Linux as a systemd user service and point a Heroic / Proton game at it, no Windows tools needed |
| [`wgbuild/`](wgbuild) | GitHub-hosted runners as build workers on a private WireGuard network: per-slot keys, pull everything from home seeds, results back over the tunnel (`.github/workflows/wgbuild.yml`, `wgtest.yml`) |
| [`runner/`](runner) | run private, age-encrypted batch jobs on GitHub-hosted runners (`.github/workflows/run.yml`) |

Each folder has its own README. MIT licensed (see `LICENSE`). Third-party projects referenced here (ZHMTools,
io_scene_glacier, Peacock, age) keep their own licenses and are not included.
