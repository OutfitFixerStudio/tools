"""Lazy fetch of placeholder files on first open (worker side; design section 2, "lazy fetch for what the plan missed").

The worker materializes the whole snapshot as a skeleton: every indexed file exists with its real size and mtime
(sparse, zeros) until fetched. This module, imported into the look-build forkserver BEFORE lookpool (lookbuild.py
patches multiprocessing's forkserver preload), adds an audit hook: an "open" of a placeholder fetches the object from
the seeds (one range GET), writes it (tmp + rename, mtime kept) and lets the open proceed. Every content read in
Python goes through the "open" audit event (open, io.open, os.open, numpy / PIL file loads, lookdeps' own sha1 reads),
so a look never reads placeholder zeros; the coordinator's look_check of the returned manifest proves it anyway.

State dir (HM3_LAZY_STATE): lazy.json {seeds, token, snap}, missing.json {resolved path: sha1}, fetched/<marker(path)>
markers (per PATH: identical files share an object but each placeholder must be written),
misses.log (one line per lazily fetched file: the planner's miss report).
"""
import hashlib
import json
import os
import sys
import threading
import time

_ST = {}
_TL = threading.local()


def marker(rp):
    """fetched-marker name of resolved path rp"""
    return hashlib.sha1(rp.encode("utf-8", "surrogateescape")).hexdigest()


def _fetch(p, sha1):
    cas = _ST["cas"]
    seeds = cas.Seeds(_ST["seeds"], token=_ST.get("token"))
    pid, off, ln, raw = _ST["objects"][sha1]
    snap = cas.Snapshot({"files": {}, "objects": {sha1: [pid, off, ln, raw]}})
    out = {}
    cas.fetch_objects(seeds, snap, [sha1], lambda s, b: out.__setitem__(s, b), parallel=1)
    st = os.stat(p)
    tmp = f"{p}.lazy{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(out[sha1])
    os.chmod(tmp, st.st_mode & 0o7777)
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, p)
    open(f"{_ST['dir']}/fetched/{marker(p)}", "w").close()
    with open(f"{_ST['dir']}/misses.log", "a") as f:
        f.write(f"{time.time():.3f} {os.getpid()} {p} {raw}\n")


def _hook(event, args):
    if event != "open" or getattr(_TL, "busy", False):
        return
    p = args[0]
    if isinstance(p, int) or p is None:
        return
    if isinstance(p, bytes):
        p = os.fsdecode(p)
    p = str(p)
    _TL.busy = True
    try:
        rp = os.path.realpath(p)
        s = _ST["missing"].get(rp)
        if s is None:
            return
        mk = f"{_ST['dir']}/fetched/{marker(rp)}"
        if os.path.exists(mk):
            return
        with _ST["lock"]:
            if not os.path.exists(mk):
                _fetch(rp, s)
    finally:
        _TL.busy = False


def install(state_dir=None):
    d = state_dir or os.environ.get("HM3_LAZY_STATE")
    if not d or _ST:
        return False
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import cas
    _ST["cas"] = cas
    cfg = json.load(open(f"{d}/lazy.json"))
    _ST.update(dir=d, seeds=cfg["seeds"], token=cfg.get("token"), missing=json.load(open(f"{d}/missing.json")),
               objects=json.load(open(f"{d}/objects.json")), lock=threading.Lock())
    os.makedirs(f"{d}/fetched", exist_ok=True)
    sys.addaudithook(_hook)
    return True


install()
