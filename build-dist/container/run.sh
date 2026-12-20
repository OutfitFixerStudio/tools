#!/bin/bash
# Run a command in hm3-buildenv with a tree mounted at the main host's absolute paths (outputs hold absolute paths).
#   container/run.sh [--image IMG] --tree DIR [--incr DIR] [--storage DIR] [--code DIR] [--cpus N] [--engine podman|docker] -- CMD...
#     --tree     -> /srv/work      (a sandbox's hitman subvolume, or a worker's sparse tree)
#     --incr     -> /srv/incremental (the lookdeps / incr caches; default: --tree/../incremental if present)
#     --storage  -> /srv/archive/project, read-only (library parts living on the NFS archive); --storage-rw DIR: writable
#                   (a worker materializes its own copy there)
#     --code     -> /opt/hm3dist, read-only (this repo: the worker / look-build entrypoints)
# The process runs as uid 1000 ('user', HOME=/home/build) with the host uid kept (rootless podman keep-id), no network
# unless --net host, nice 19 inside. CPU pin for determinism: on hosts with AVX-512 the numpy dispatch is limited to
# X86_V2/X86_V3 (NPY_DISABLE_CPU_FEATURES), as on the main host (i9-10900K); dist/cpupin.py checks it before any build.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
STORE_RW=0; IMG=localhost/hm3-buildenv:latest; TREE=; R_INCR=; STORE=; CODE="$(dirname "$HERE")"; CPUS=4; ENGINE=podman; NET=none
while [ $# -gt 0 ]; do case $1 in
  --image) IMG=$2; shift 2;; --tree) TREE=$(realpath "$2"); shift 2;; --incr) R_INCR=$(realpath "$2"); shift 2;;
  --storage) STORE=$2; shift 2;; --storage-rw) STORE=$2; STORE_RW=1; shift 2;; --code) CODE=$(realpath "$2"); shift 2;; --cpus) CPUS=$2; shift 2;;
  --engine) ENGINE=$2; shift 2;; --net) NET=$2; shift 2;; --) shift; break;; *) echo "run.sh: unknown $1" >&2; exit 2;; esac; done
[ -n "$TREE" ] || { echo "run.sh: --tree required" >&2; exit 2; }
[ -z "$R_INCR" ] && [ -d "$TREE/../incremental" ] && R_INCR=$(realpath "$TREE/../incremental")
V=(-v "$TREE:/srv/work" -v "$CODE:/opt/hm3dist:ro")
[ -n "$R_INCR" ] && V+=(-v "$R_INCR:/srv/incremental")   # (R_: INCR itself is the forwarded build switch)
[ -n "$STORE" ] && V+=(-v "$STORE:/srv/archive/project$([ "$STORE_RW" = 1 ] || echo :ro)")
ENVS=()
for e in $(env | grep -oE "^(HM3_DIST_TOKEN|NPY_DISABLE_CPU_FEATURES|${FORWARD_ENV_RX:-(BUILD|HM3|INCR|LOOKPOOL|LOOKDEPS|LOOK_INCR|PRIM)_?[A-Z_]*})=" | tr -d =); do
  [ "$e" = HM3_IMAGE_DIGEST ] && continue   # (the image's own value wins)
  ENVS+=(-e "$e")
done
NPY=$(python3 -I "$HERE/../dist/cpupin.py" --disable-list 2>/dev/null || true)
[ -n "$NPY" ] && ENVS+=(-e "NPY_DISABLE_CPU_FEATURES=$NPY")
if [ "$ENGINE" = podman ]; then
  . "$HERE/podman.sh"
  exec nice -n 19 podman --root "$HM3_PODMAN_ROOT" --runroot "$HM3_PODMAN_RUNROOT" run --rm --network="$NET" --userns=keep-id \
    --user 1000:1000 --cpus "$CPUS" --pids-limit -1 "${V[@]}" "${ENVS[@]}" "$IMG" nice -n 19 "$@"
else
  exec nice -n 19 docker run --rm --network="$NET" --user 1000:1000 --cpus "$CPUS" "${V[@]}" "${ENVS[@]}" "$IMG" nice -n 19 "$@"
fi
