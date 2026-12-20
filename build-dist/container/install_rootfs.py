"""Install the image rootfs for in-place use (hm3py): extract rootfs.tar into BUILDENV/<sha12>/rootfs, verify it, make it
read-only, point BUILDENV/current at it.

  python3 -I install_rootfs.py ROOTFS_TAR [BUILDENV]      (BUILDENV default /srv/work/buildenv)

Verified = the tar's sha256 is the digest (rootfs-sha256:<sha>, the same value the container image carries as
HM3_IMAGE_DIGEST), every regular file of the tar is extracted with its size + mtime, and the critical files
(critical.json: interpreter, numpy / scipy / PIL / lib-dynload extensions, BLAS / LAPACK / libm / libc) hash as
recorded. ~700 MB on disk, ~5 s.
"""
import hashlib
import json
import os
import shutil
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def main():
    tar = sys.argv[1]
    be = sys.argv[2] if len(sys.argv) > 2 else "/srv/work/buildenv"
    dg = sha256(tar)
    crit = json.load(open(f"{HERE}/critical.json"))
    if crit["image"] != f"rootfs-sha256:{dg}":
        sys.exit(f"install_rootfs: {tar} is {dg[:12]}, critical.json is for {crit['image']}")
    d = f"{be}/{dg[:12]}"
    if os.path.exists(f"{d}/DIGEST"):
        print(f"already installed: {d}")
    else:
        if os.path.exists(d):
            os.system(f"chmod -R u+w '{d}'")
            shutil.rmtree(d)
        os.makedirs(f"{d}/rootfs")
        n = 0
        with tarfile.open(tar) as tf:
            for m in tf:
                if m.isdev():
                    continue
                tf.extract(m, f"{d}/rootfs", set_attrs=True, filter="fully_trusted")
                if m.isreg():
                    p = f"{d}/rootfs/{m.name}"
                    st = os.lstat(p)
                    if st.st_size != m.size or int(st.st_mtime) != m.mtime:
                        sys.exit(f"install_rootfs: {m.name} extracted wrong")
                    n += 1
        bad = [p for p, h in crit["files"].items() if sha256(f"{d}/rootfs{p}") != h]
        if bad:
            sys.exit(f"install_rootfs: critical files differ: {bad[:5]}")
        with open(f"{d}/DIGEST", "w") as f:
            f.write(f"rootfs-sha256:{dg}\n")
        os.system(f"chmod -R a-w '{d}/rootfs'")
        print(f"installed {n} files -> {d}")
    cur = f"{be}/current"
    if os.path.islink(cur):
        os.remove(cur)
    os.symlink(dg[:12], cur)
    print(f"{cur} -> {dg[:12]} (rootfs-sha256:{dg})")


if __name__ == "__main__":
    main()
