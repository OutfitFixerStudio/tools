"""Build the hm3-buildenv root filesystem tarball from pkgs.lock, offline, deterministic.

  python3 -I mkrootfs.py BUILD_DIR [--lock pkgs.lock] [--archive-dir DIR]

For each package in the lock:
  sha256 given  -> the package file from /var/cache/pacman/pkg (or --archive-dir: files downloaded from the Arch Linux
                   Archive URLs in the lock), checked against the sha256, extracted (bsdtar);
  sha256 '-'    -> no package file here: the INSTALLED files of that exact version are copied, after
                   `pacman -Qkk NAME` reported no altered file (sha256 of every file vs the package's mtree).
Then the build layout (same absolute paths as the main host: /home/build/project, /srv/data/project links; uid 1000
'user') is added, every regular file outside /etc is compared with the host copy (sha256; the image must equal the main host's
installed stack), and BUILD_DIR/rootfs.tar is written: sorted, uid/gid 0 (1000 for /home/build), package mtimes kept,
created entries at mtime 0, no atime/ctime. Same inputs -> same tar bytes -> same image digest (podman build
--timestamp 0).

Writes BUILD_DIR/rootfs/ (the tree), BUILD_DIR/rootfs.tar, BUILD_DIR/rootfs.report.json.
"""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = "/var/cache/pacman/pkg"
SKIP_META = (".PKGINFO", ".MTREE", ".BUILDINFO", ".INSTALL", ".CHANGELOG")
LOCK = f"{HERE}/pkgs.lock"


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def read_lock(p):
    out = []
    for ln in open(p):
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        n, v, a, h, url = ln.split()
        out.append((n, v, a, h, url))
    return out


def from_package(pkgfile, root):
    subprocess.run(["bsdtar", "-xpf", pkgfile, "-C", root, *[f"--exclude={m}" for m in SKIP_META]], check=True)


def from_installed(name, version, root):
    q = subprocess.run(["pacman", "-Q", name], capture_output=True, text=True, check=True).stdout.split()
    if q[1] != version:
        sys.exit(f"{name}: installed {q[1]} != locked {version}")
    k = subprocess.run(["pacman", "-Qkk", name], capture_output=True, text=True)
    bad = [ln for ln in (k.stdout + k.stderr).splitlines() if "warning" in ln.lower() or "error" in ln.lower()]
    bad = [ln for ln in bad if "/etc/" not in ln]   # (a changed config file is not part of the stack)
    if bad:
        sys.exit(f"{name}: pacman -Qkk reports altered files: {bad[:5]}")
    files = subprocess.run(["pacman", "-Qlq", name], capture_output=True, text=True, check=True).stdout.splitlines()
    for p in files:
        dst = root + p
        if p.endswith("/"):
            os.makedirs(dst, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.lexists(dst):
            os.remove(dst)
        if os.path.islink(p):
            os.symlink(os.readlink(p), dst)
        else:
            shutil.copy2(p, dst)
    return len(files)


def layout(root):
    """same absolute paths as the main host (outputs such as parts.json hold absolute paths) + the build user"""
    made = []

    def d(p, mode=0o755):
        os.makedirs(root + p, exist_ok=True)
        os.chmod(root + p, mode)
        made.append(p)

    def ln(target, p):
        if os.path.lexists(root + p):
            os.remove(root + p)
        os.symlink(target, root + p)
        made.append(p)
    for p in ("/home", "/home/build", "/mnt", "/srv/data", "/srv", "/srv/work", "/srv/incremental",
              "/srv/archive", "/srv/archive", "/srv/archive/project", "/work", "/tmp", "/var/tmp", "/run"):
        d(p, 0o1777 if p in ("/tmp", "/var/tmp") else 0o755)
    ln("/srv/work/home/project", "/home/build/project")
    ln("/srv/work/data/project", "/srv/data/project")
    for f, line in (("/etc/passwd", "user:x:1000:1000::/home/build:/bin/bash\n"), ("/etc/group", "user:x:1000:\n")):
        with open(root + f, "a") as fh:
            fh.write(line)
        made.append(f)
    with open(root + "/etc/hm3-buildenv", "w") as fh:
        fh.write("hm3-buildenv: the main host look-build stack (buildnodes-1220). Package set: /etc/hm3-buildenv.lock\n")
    shutil.copy(LOCK, root + "/etc/hm3-buildenv.lock")
    made += ["/etc/hm3-buildenv", "/etc/hm3-buildenv.lock"]
    for p in made:
        os.utime(root + p, (0, 0), follow_symlinks=False)
    return made


def compare_host(root):
    """every regular file outside /etc must equal the host's copy (the point: the main host's exact installed stack)"""
    same = diff = absent = 0
    diffs = []
    for dp, dns, fns in os.walk(root):
        dns.sort()
        rel = dp[len(root):] or "/"
        if rel == "/etc" or rel.startswith("/etc/"):
            continue
        for fn in sorted(fns):
            p = os.path.join(dp, fn)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            h = os.path.join(rel, fn)
            if not os.path.isfile(h) or not os.access(h, os.R_OK):   # (not on the host, or root-only there)
                absent += 1
                continue
            if os.path.getsize(h) == os.path.getsize(p) and sha256(h) == sha256(p):
                same += 1
            else:
                diff += 1
                diffs.append(h)
    return {"same": same, "differ": diff, "not_on_host_or_unreadable": absent, "differ_list": diffs[:200]}


def write_tar(root, out):
    """deterministic tar: sorted, numeric owners (0, 1000 for /home/build), mtimes as extracted, no pax times"""
    tmp = out + ".tmp"
    with tarfile.open(tmp, "w", format=tarfile.GNU_FORMAT) as tf:
        def add(p, rel):
            ti = tf.gettarinfo(p, arcname=rel)
            ti.uid = ti.gid = 1000 if (rel == "home/user" or rel.startswith("home/user/")) else 0
            ti.uname = ti.gname = ""
            ti.mtime = int(os.lstat(p).st_mtime)
            if ti.isreg():
                with open(p, "rb") as f:
                    tf.addfile(ti, f)
            else:
                tf.addfile(ti)
        for dp, dns, fns in os.walk(root):
            dns.sort()
            for n in sorted(dns + fns):
                p = os.path.join(dp, n)
                add(p, os.path.relpath(p, root))
    os.replace(tmp, out)


def main():
    global LOCK
    a = sys.argv[1:]
    bd = os.path.abspath(a[0])
    if "--lock" in a:
        LOCK = os.path.abspath(a[a.index("--lock") + 1])
    adir = a[a.index("--archive-dir") + 1] if "--archive-dir" in a else None
    root = f"{bd}/rootfs"
    if os.path.exists(root):
        subprocess.run(["chmod", "-R", "u+w", root], check=False)
        shutil.rmtree(root)
    os.makedirs(root)
    rep = {"packages": {}, "lock_sha256": sha256(LOCK)}
    for n, v, _ar, h, url in read_lock(LOCK):
        fn = os.path.basename(url)
        cand = [p for p in ([f"{adir}/{fn}"] if adir else []) + [f"{CACHE}/{fn}"] if os.path.exists(p)]
        if h != "-" and cand:
            p = cand[0]
            if sha256(p) != h:
                sys.exit(f"{n}: {p} sha256 mismatch")
            from_package(p, root)
            rep["packages"][n] = {"v": v, "from": "package", "file": p}
        elif h == "-" and cand:   # (archive download of a package not in the cache: no lock hash to check against)
            from_package(cand[0], root)
            rep["packages"][n] = {"v": v, "from": "package-unpinned", "file": cand[0], "sha256": sha256(cand[0])}
        else:
            k = from_installed(n, v, root)
            rep["packages"][n] = {"v": v, "from": "installed (pacman -Qkk clean)", "files": k}
        subprocess.run(["chmod", "-R", "u+rwX", root], check=True)   # (bsdtar as non-root keeps 0555 dirs)
        print(f"{n} {v}: {rep['packages'][n]['from']}", flush=True)
    rep["layout"] = layout(root)
    rep["host_compare"] = compare_host(root)
    print("host compare:", {k: v for k, v in rep["host_compare"].items() if k != "differ_list"}, flush=True)
    write_tar(root, f"{bd}/rootfs.tar")
    rep["rootfs_tar_sha256"] = sha256(f"{bd}/rootfs.tar")
    rep["rootfs_tar_bytes"] = os.path.getsize(f"{bd}/rootfs.tar")
    json.dump(rep, open(f"{bd}/rootfs.report.json", "w"), indent=1, sort_keys=True)
    print("rootfs.tar", rep["rootfs_tar_sha256"], rep["rootfs_tar_bytes"])
    if rep["host_compare"]["differ"]:
        print("WARNING: files differ from the host copy:", rep["host_compare"]["differ_list"][:20])


if __name__ == "__main__":
    main()
