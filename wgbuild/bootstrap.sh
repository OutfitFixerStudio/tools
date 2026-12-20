#!/bin/bash
# bootstrap.sh job | code | env | run       (one GitHub runner slot of a wgbuild build; see README.md)
#   job   GET $WGB_COORD/job/$BUILD -> $W/job.json; step output env_sha256 (the actions/cache key)
#   code  the worker code tarball from the seeds (sha256-checked)
#   env   the build image rootfs (from actions/cache if restored, else the seeds; sha256-checked) -> docker import
#   run   the worker in the image until the queue is empty; results go to the coordinator over WireGuard
# Env: BUILD, SLOT, WGB_COORD, HM3_DIST_TOKEN (secrets), W (work dir, default /mnt/hm3w). Prints counts and timings
# only: no paths, addresses or names (public logs).
set -euo pipefail
W=${W:-/mnt/hm3w}
J=$W/job.json
HERE="$(cd "$(dirname "$0")" && pwd)"
jq_() { python3 -I -c 'import json,sys; v=json.load(open(sys.argv[1])); [v:=v[k] for k in sys.argv[2:]]; print(",".join(v) if isinstance(v, list) else v)' "$J" "$@"; }
case "${1:-}" in
job)
  sudo mkdir -p "$W"; sudo chown "$(id -u)" "$W"
  [[ "$BUILD" =~ ^[A-Za-z0-9._-]{1,64}$ ]] || { echo "bad build id"; exit 1; }
  curl -sf -m 30 --retry 5 --retry-all-errors -H "Authorization: Bearer $HM3_DIST_TOKEN" -o "$J" "$WGB_COORD/job/$BUILD" \
    || { echo "coordinator has no such build (or is not reachable)"; exit 1; }
  echo "env_sha256=$(jq_ env_sha256)" >> "$GITHUB_OUTPUT"
  echo "job: $(jq_ seeds | tr ',' '\n' | wc -l) seeds" ;;
code)
  t=$(date +%s)
  "$HERE/fetch.sh" "$(jq_ seeds)" "$(jq_ code)" "$W/code.tar.zst" "$(jq_ code_sha256)"
  rm -rf "$W/code"; mkdir -p "$W/code"; tar --zstd -xf "$W/code.tar.zst" -C "$W/code"
  echo "code in $(( $(date +%s) - t )) s" ;;
env)
  t=$(date +%s); E=${ENV_CACHE:-$HOME/hm3env}/env.tar.zst; mkdir -p "$(dirname "$E")"
  if [ -f "$E" ] && [ "$(sha256sum < "$E" | cut -c1-64)" = "$(jq_ env_sha256)" ]; then src=cache
  else src=seeds; "$HERE/fetch.sh" "$(jq_ seeds)" "$(jq_ env)" "$E" "$(jq_ env_sha256)"; fi
  t2=$(date +%s)
  # the image's ENV comes from the job (it is part of the build keys)
  mapfile -t CH < <(python3 -I -c 'import json,sys; [print(f"--change\nENV {k}={v}") for k, v in json.load(open(sys.argv[1])).get("image_env", {}).items()]' "$J")
  R=$(zstd -dc "$E" | tee >(docker import "${CH[@]}" - hm3-buildenv:job > /dev/null) | sha256sum | cut -c1-64)
  [ "$R" = "$(jq_ rootfs_sha256)" ] || { echo "image rootfs sha256 mismatch"; exit 1; }
  echo "image from $src in $(( t2 - t )) s, import $(( $(date +%s) - t2 )) s" ;;
run)
  for d in tree incr storage; do sudo mkdir -p "$W/$d"; done
  sudo chown -R 1000:1000 "$W/tree" "$W/incr" "$W/storage"
  RAM=$(awk '/MemTotal/{printf "%.1f", $2/1048576}' /proc/meminfo)
  N=$(nproc); WORKERS=${HM3_WORKERS:-$(( N < 4 ? N : 4 ))}
  # the mount points come from the job (the image's canonical tree), not from this public file
  MOUNTS=(); i=1
  for m in $(jq_ mounts | tr ',' ' '); do MOUNTS+=(-v "$W/$(echo tree incr storage | cut -d' ' -f$i):$m"); i=$((i+1)); done
  NPY=$(docker run --rm -v "$W/code:/opt/hm3dist:ro" hm3-buildenv:job /usr/bin/python3 -I /opt/hm3dist/dist/cpupin.py --disable-list)
  set +e
  docker run --rm --network host --user 1000:1000 -e HM3_DIST_TOKEN -e NPY_DISABLE_CPU_FEATURES="$NPY" \
    -v "$W/code:/opt/hm3dist:ro" "${MOUNTS[@]}" hm3-buildenv:job \
    /usr/bin/python3 -I /opt/hm3dist/dist/worker.py --coord "$WGB_COORD" --node "wgb-$SLOT" --workers "$WORKERS" \
    --ram-gb "$RAM" --idle-exit "${HM3_IDLE_EXIT:-300}"
  rc=$?
  echo "worker rc=$rc"; exit $rc ;;
*) sed -n '2,10p' "$0"; exit 2 ;;
esac
