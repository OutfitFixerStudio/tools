#!/bin/bash
# Job entry (travels ENCRYPTED inside job.tar; the public workflow only decrypts and calls it):
#   run.sh IN OUT SLOT SLOTS
# IN: decrypted release assets (env.tar.zst = hm3-buildenv rootfs, job.tar = this dir); OUT: what goes back (encrypted
# by the workflow). Imports the image from the rootfs (sha-checked: the same digest as the podman image), then runs
# seed + queue + worker in ONE container with no network (tests/xcpu_mini.py) on chunk SLOT of SLOTS.
# Everything it prints goes to OUT/run.log (public Actions logs show only the workflow's own lines).
set -uo pipefail
IN=$1; OUT=$2; SLOT=$3; SLOTS=$4
J=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$OUT"
exec > "$OUT/run.log" 2>&1
set -x
t0=$(date +%s)
SHA=$(cat "$J/ROOTFS_SHA256"); SNAP=$(cat "$J/SNAP")
W=/mnt/hm3w
sudo mkdir -p $W && sudo chown "$(id -u)" $W
zstd -q -d "$IN/env.tar.zst" -o $W/rootfs.tar && rm -f "$IN/env.tar.zst"
[ "$(sha256sum $W/rootfs.tar | cut -d' ' -f1)" = "$SHA" ] || { echo "rootfs sha mismatch"; exit 3; }
docker import \
  --change "ENV HM3_IMAGE_DIGEST=rootfs-sha256:$SHA" --change "ENV LANG=C.UTF-8" --change "ENV LC_ALL=C.UTF-8" \
  --change "ENV TZ=UTC" --change "ENV HOME=/home/build" --change "ENV PATH=/usr/local/bin:/usr/bin" \
  --change "ENV OMP_NUM_THREADS=1" --change "ENV OPENBLAS_NUM_THREADS=1" --change "ENV TMPDIR=/srv/work/tmp" \
  --change "WORKDIR /work" $W/rootfs.tar hm3-buildenv:job || exit 4
rm -f $W/rootfs.tar
t1=$(date +%s)
NPY=$(python3 -I "$J/code/dist/cpupin.py" --disable-list)
RAM_GB=$(awk '/MemTotal/{printf "%d", $2/1048576}' /proc/meminfo)
WORKERS=${HM3_WORKERS:-$(( RAM_GB >= 15 ? 3 : 2 ))}
mkdir -p $W/tree $W/incr $W/srv/archive $W/out
sudo chown -R 1000:1000 $W/tree $W/incr $W/srv/archive $W/out
lscpu | grep -E 'Model name|^CPU\(s\)|Flags' | cut -c1-400
docker run --rm --network none --user 1000:1000 \
  -e NPY_DISABLE_CPU_FEATURES="$NPY" -e HM3_MIN_AVAIL_GB=2.5 \
  -v "$J/code:/opt/hm3dist:ro" -v "$J:/job:ro" \
  -v $W/tree:/srv/work -v $W/incr:/srv/incremental -v $W/srv/archive:/srv/archive/project -v $W/out:/out \
  hm3-buildenv:job python3 -I /opt/hm3dist/tests/xcpu_mini.py /job/store "$SNAP" /job/specs /out \
  --workers "$WORKERS" --slot "$SLOT/$SLOTS"
rc=$?
t2=$(date +%s)
sudo cp -r $W/out/results "$OUT/" 2>/dev/null; sudo cp $W/out/*.log "$OUT/" 2>/dev/null
sudo chown -R "$(id -u)" "$OUT"
printf '{"rc": %d, "import_s": %d, "build_s": %d, "workers": %d, "npy_disable": "%s", "slot": "%s/%s"}\n' \
  $rc $((t1 - t0)) $((t2 - t1)) "$WORKERS" "$NPY" "$SLOT" "$SLOTS" > "$OUT/job.json"
exit $rc
