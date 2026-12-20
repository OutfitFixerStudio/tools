"""Does this host's native Python stack equal the hm3-buildenv image? (then native look builds may carry the image's
identity, HM3_IMAGE_DIGEST, and share cache keys with container builds on other nodes)

  hostcheck.py gen ROOTFS_DIR IMAGE_DIGEST > container/critical.json    (at image build time)
  hostcheck.py check [container/critical.json]                           exit 0 + prints HM3_IMAGE_DIGEST value if equal

Equal = every package of pkgs.lock installed at exactly the locked version, and every critical file (the interpreter,
libpython, every extension module / shared library under the python, numpy, scipy and PIL trees, BLAS / LAPACK /
libgfortran / libm / libc / libstdc++) byte-identical (sha256) to the image's, and the numpy dispatch pin holds.
A `pacman -Syu` that touches any of them makes the check fail: the native build then keys as its own environment
(no HM3_IMAGE_DIGEST), so nothing built natively is mistaken for a canonical image build.
"""
import hashlib
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PREFIXES = ("/usr/bin/python3", "/usr/lib/libpython3", "/usr/lib/python3.14/lib-dynload/",
            "/usr/lib/python3.14/site-packages/numpy/", "/usr/lib/python3.14/site-packages/scipy/",
            "/usr/lib/python3.14/site-packages/PIL/", "/usr/lib/libblas", "/usr/lib/libcblas", "/usr/lib/liblapack",
            "/usr/lib/libgfortran", "/usr/lib/libquadmath", "/usr/lib/libm.so", "/usr/lib/libc.so",
            "/usr/lib/ld-linux", "/usr/lib/libstdc++", "/usr/lib/libgcc_s", "/usr/lib/libgomp")


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def critical(path):
    return path.startswith(PREFIXES) and (".so" in os.path.basename(path) or path.startswith("/usr/bin/python3"))


def gen(root, digest):
    out = {}
    for dp, dns, fns in os.walk(root + "/usr"):
        dns.sort()
        for fn in sorted(fns):
            p = os.path.join(dp, fn)
            rel = p[len(root):]
            if critical(rel) and os.path.isfile(p) and not os.path.islink(p):
                out[rel] = sha256(p)
    lock = [ln.split()[:2] for ln in open(f"{HERE}/pkgs.lock") if ln.strip() and not ln.startswith("#")]
    json.dump({"image": digest, "packages": dict(lock), "files": out}, sys.stdout, indent=0, sort_keys=True)


def check(path):
    d = json.load(open(path))
    q = subprocess.run(["pacman", "-Q", *d["packages"]], capture_output=True, text=True)
    have = dict(ln.split()[:2] for ln in q.stdout.splitlines())
    bad = [f"{n} {have.get(n)} != {v}" for n, v in d["packages"].items() if have.get(n) != v]
    for p, h in d["files"].items():
        if not os.path.isfile(p) or sha256(p) != h:
            bad.append(p)
    pin = subprocess.run([sys.executable, "-I", f"{HERE}/../dist/cpupin.py", "--check"], capture_output=True, text=True)
    if pin.returncode:
        bad.append("cpu pin: " + pin.stdout.strip())
    if bad:
        print(json.dumps({"equal": False, "differences": bad[:20], "n": len(bad)}), file=sys.stderr)
        return 1
    print(d["image"])
    return 0


if __name__ == "__main__":
    if sys.argv[1] == "gen":
        gen(sys.argv[2], sys.argv[3])
    else:
        sys.exit(check(sys.argv[2] if len(sys.argv) > 2 else f"{HERE}/critical.json"))
