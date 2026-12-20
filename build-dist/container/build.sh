#!/bin/bash
# Build the hm3-buildenv image (rootless podman, storage on /srv, no config change, no download).
#   container/build.sh [BUILD_DIR]      BUILD_DIR default ../../build (rootfs.tar from mkrootfs.py)
# Prints the image id; HM3_IMAGE_DIGEST inside the image = rootfs-sha256:<sha256 of rootfs.tar>.
# Same rootfs.tar -> same image id (one ADD layer, --source-date-epoch 0, no history, no identity label).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
BD=$(realpath "${1:-$HERE/../../build}")
. "$HERE/podman.sh"
SHA=$(sha256sum "$BD/rootfs.tar" | cut -d' ' -f1)
cp "$HERE/Containerfile" "$BD/Containerfile"
pm build --network=none --pull=never --layers=false --omit-history --identity-label=false --source-date-epoch 0 \
   --build-arg ROOTFS_SHA256="$SHA" -t "localhost/hm3-buildenv:${SHA:0:12}" -f "$BD/Containerfile" "$BD" >&2
ID=$(pm image inspect --format '{{.Id}}' "localhost/hm3-buildenv:${SHA:0:12}")
pm tag "localhost/hm3-buildenv:${SHA:0:12}" localhost/hm3-buildenv:latest
echo "$ID rootfs-sha256:$SHA" | tee "$BD/IMAGE"
