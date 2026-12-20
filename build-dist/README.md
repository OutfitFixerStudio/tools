# build-dist: incremental + distributed builds of a Python asset pipeline

This is the build system behind our outfit builds. It's written for one pipeline, but the parts are generic. The
paths below (`/srv/work`, `/home/build/project`, ...) are placeholders for the pipeline's canonical paths: every node
sees the same absolute paths.

## lookdeps: incremental builds by recording what a build really reads

`lookdeps/lookdeps.py` (the generic part):

- **Recorder:** a `sys.addaudithook` on open / listdir / scandir / glob plus a recording `os.stat` captures every
  file a build step touches, as content signatures. `f:<sha1>`, `-` (missing), `l:` (listing), `g:` (glob); the sha1s
  are cached by (path, size, mtime, inode) in sqlite.
- **Content-keyed caches for derived files:** `fresh()` / `computing()` / `written()` write `.dep.json` sidecars. A
  rebuilt input with identical bytes, a copy or a touch does not cascade.
- **`memo()` with code dependencies:** `sys.monitoring` records which functions ran, and they are signed per function
  (AST body + the module-level names they read). Editing one function dirties only the builds that ran it.
- **`envfp()`:** fingerprint of the Python / numpy / scipy / BLAS stack, so a different numeric stack re-keys.

## dist: run build chunks on other machines, accept only verified results

| file | what |
|---|---|
| `dist/plan.py` | affinity chunking from the per-build manifests (builds sharing inputs go together; LPT by measured cost) |
| `dist/cas.py` | content-addressed pack store (zstd packs, snapshot index), range-GET fetch with per-seed health |
| `dist/seed.py` | tiny HTTP seed for the packs (token, Range, sendfile, rate limit) |
| `dist/coord.py` | queue / lease coordinator (SQLite + HTTP): claims, heartbeats, expiry, verify runs on another node class, end-game duplicates |
| `dist/worker.py` | node: sparse skeleton tree (real sizes + mtimes), prefetch of the chunk's files, lazy fetch of anything else on first open (`lazyfetch.py`, an audit hook in the forkserver), build in the pinned image, upload of the changed files |
| `dist/dist.py` | main-host side: plan, publish, serve, merge results, then re-validate every build with its manifest before accepting it; quarantine a node class on a determinism mismatch |
| `dist/lookbuild.py` | entrypoint that runs one chunk |
| `dist/cpupin.py` | CPU admission + numpy dispatch pin (AVX-512 hosts are limited to x86-64-v3 kernels, so floats match bit for bit) |

## container: a pinned, byte-reproducible build image

`container/` builds the build stack from an exact package lock into a deterministic rootfs tar. The same tar gives the
same image digest. `mkrootfs.py` checks every file against the host copy. `hostcheck.py` proves a host is identical to
the image. `hm3py` runs the image's python in place with bwrap, for hosts where a container runtime can't start.

## tests

- `tests/test_core.py`: pack store, seed, coordinator.
- `tests/xcpu_mini.py`: seed + queue + worker in one container with no network, for testing a node on new hardware.
- `tests/ghtest.py` + `ghjob/run.sh`: the offline variant used with the encrypted runner (see `../runner`).

Research quality, MIT.
