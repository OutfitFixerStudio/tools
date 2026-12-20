# wgbuild: GitHub runners as build workers over WireGuard

`.github/workflows/wgbuild.yml` turns up to 20 GitHub-hosted runners into build workers for a home build queue. The
workflow gets only a build id and a slot count. Each runner slot

1. brings up a WireGuard tunnel with its own pre-loaded key (`WGB_00`..`WGB_19` secrets, one per slot; the workflow's
   `concurrency` group makes runs queue, so two runners never share a key),
2. asks the home coordinator for the job (`GET /job/<build>`: seeds, image, code),
3. pulls the worker code and the build image rootfs from the seeds (sha256-checked; the image is also kept in
   `actions/cache`, it holds only public distro packages),
4. runs the worker in that image: it claims chunks from the queue, fetches their inputs from the seeds (HTTP range
   reads from a content-addressed pack store, every object sha1-checked), builds, and PUTs the results back.

Nothing travels through GitHub but the build id: no release assets, no artifacts. Traffic is plaintext HTTP inside
the tunnel, with a bearer token on top. The seeds and the queue listen only on the tunnel address; the home side only
exposes the WireGuard UDP port, which does not answer unauthenticated packets.

A second seed can run as a pull-through mirror (`seed.py --upstream`): it serves what it has, proxies a miss from
the origin while it fetches the whole file in the background, verifies it, and keeps it (content-named, so it never
goes stale). The origin warms it with `POST /prefetch` when a build publishes.

`wgtest.yml` checks the path for 1-2 slots: handshake, route, hop count, ping, `/health`, a 1 MiB range read cold
and warm from every seed. The full report goes to the origin seed, the public log shows numbers only.

| file | what |
|---|---|
| `wg-up.sh` | bring the slot tunnel up / down from the `WGB_NN` secret, wait for the handshakes |
| `bootstrap.sh` | `job`, `code`, `env`, `run`: the steps of one runner slot |
| `fetch.sh` | resumable, sha256-checked download from the first seed that has the file |
| `wgtest.sh` | the path test |

Secrets: `WGB_00`..`WGB_19` (WireGuard client confs), `HM3_DIST_TOKEN`, `WGB_COORD` (coordinator URL in the tunnel).
The seed, queue and worker code is in `build-dist/`.
