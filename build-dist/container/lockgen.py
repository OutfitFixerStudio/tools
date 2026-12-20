"""Write container/pkgs.lock: the exact Arch package set of the build image, pinned to what this host has installed.

  python3 -I lockgen.py [ROOTS_FILE] > pkgs.lock

ROOTS_FILE (default container/roots.txt): one package per line, the packages that own the files the look path loads
(found by `looks.py mods` + `pacman -Qqo`), plus the image's own tools. The lock is their full `depends` closure
(pactree -u), each line:

    name version arch sha256-of-package-file|- archive-url

sha256 is of the cached package file (/var/cache/pacman/pkg) when present, '-' when only the installed files exist
(mkrootfs.sh then takes the installed files after `pacman -Qkk`). The URL is the Arch Linux Archive location of the
same file, for a rebuild on a machine without this cache.
"""
import hashlib
import os
import subprocess
import sys

CACHE = "/var/cache/pacman/pkg"
HERE = os.path.dirname(os.path.abspath(__file__))


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True, check=True).stdout


def info(name):
    """pacman -Qi of an installed package or a provided name -> {Name, Version, Architecture}"""
    out = sh("pacman", "-Qi", name)
    d = {}
    for ln in out.splitlines():
        if " : " in ln:
            k, v = ln.split(" : ", 1)
            d.setdefault(k.strip(), v.strip())
    return d


def main():
    roots = [ln.split("#")[0].strip() for ln in open(sys.argv[1] if len(sys.argv) > 1 else f"{HERE}/roots.txt")]
    roots = [r for r in roots if r]
    names = set()
    for r in roots:
        for ln in sh("pactree", "-u", "-l", r).split():
            names.add(ln.split(">")[0].split("<")[0].split("=")[0])
    pk = {}
    for n in sorted(names):
        d = info(n)
        pk[d["Name"]] = (d["Version"], d["Architecture"])
    print("# hm3-buildenv package lock (lockgen.py). name version arch sha256|- url")
    for n in sorted(pk):
        v, a = pk[n]
        fn = f"{n}-{v}-{a}.pkg.tar.zst"
        p = f"{CACHE}/{fn}"
        h = hashlib.sha256(open(p, "rb").read()).hexdigest() if os.path.exists(p) else "-"
        print(n, v, a, h, f"https://archive.archlinux.org/packages/{n[0]}/{n}/{fn}")


if __name__ == "__main__":
    main()
