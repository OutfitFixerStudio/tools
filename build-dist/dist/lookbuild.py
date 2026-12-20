"""Look-build entrypoint (runs inside hm3-buildenv, or natively for the reference): build a list of class looks with
the UNCHANGED lookpool path (forkserver preload, one process per look, lookdeps manifests).

  python3 -I lookbuild.py SPEC [--workers W] [--outdir DIR] [--only i,j,..] [--result FILE]

SPEC is a pickle written by the coordinator / looks.py deal:
  [(name, ClassLook), ...]                  outputs go to DIR/<lid>.PRIM (--outdir required)
  {"v": 1, "items": [(lid, ClassLook, out_path), ...], "env": {...}}   a dist chunk (absolute output paths)
The build env (INCR, the build's switches, ...) comes from the process env; a chunk's "env" is applied on top.
Writes FILE (default DIR/_result.json or SPEC.result.json): {seconds, n, errors {lid: msg}, bodies {lid: body},
outputs {lid: [paths]}, cpu (cpupin), image (HM3_IMAGE_DIGEST)}. Exit 1 if any look failed, 3 if the CPU pin fails.
Pickles are only read from our own coordinator (over the authenticated wgbuild tunnel or a local file).
"""
import json
import os
import pickle
import sys
import time

H = os.path.expanduser("~/project")
T = f"{H}/work/parts/tools"
HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    a = sys.argv[1:]
    sys.path.insert(0, T)   # (unpickling ClassLook imports class_looks)
    for d in (f"{H}/work/outfits/tools", f"{H}/work/layers/tools"):
        sys.path.append(d)
    spec = pickle.load(open(a[0], "rb"))
    w = int(a[a.index("--workers") + 1]) if "--workers" in a else int(os.environ.get("CLASS_BUILD_WORKERS", "4"))
    od = a[a.index("--outdir") + 1] if "--outdir" in a else None
    if isinstance(spec, dict):
        items = list(pickle.loads(spec["items"]) if isinstance(spec["items"], bytes) else spec["items"])
        for k, v in (spec.get("env") or {}).items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    else:
        if not od:
            sys.exit("lookbuild: --outdir required for a [(name, ClassLook)] spec")
        items = [(lk.lid, lk, f"{od}/{lk.lid}.PRIM") for _nm, lk in spec]
    for k in ("LOOKPOOL_DIST", "LOOKPOOL_IMAGE"):   # (a node builds here, itself: never re-distributes or re-wraps)
        os.environ.pop(k, None)
    if "--only" in a:
        items = [items[int(i)] for i in a[a.index("--only") + 1].split(",")]
    res_path = a[a.index("--result") + 1] if "--result" in a else (f"{od}/_result.json" if od else a[0] + ".result.json")
    sys.path.insert(0, HERE)
    import cpupin
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        pin_rc = cpupin.check()
    cpu = json.loads(buf.getvalue())
    if pin_rc and os.environ.get("HM3_PIN_OVERRIDE") != "1":
        print(f"lookbuild: CPU pin failed {cpu}", file=sys.stderr)
        sys.exit(3)
    if od:
        os.makedirs(od, exist_ok=True)
    if os.environ.get("HM3_LAZY_STATE"):   # worker: placeholders fetched on first open, in every look process
        import lazyfetch
        lazyfetch.install()
        import multiprocessing.forkserver as mfs
        _set = mfs.set_forkserver_preload
        mfs.set_forkserver_preload = lambda mods: _set(["lazyfetch"] + [m for m in mods if m != "lazyfetch"])
    extra = [m for m in os.environ.get("HM3_DEBUG_PRELOAD", "").split(",") if m]   # (diagnostics only: modules
    if extra:                                                                       #  from HM3_DEBUG_PRELOAD_DIR)
        sys.path.insert(0, os.environ["HM3_DEBUG_PRELOAD_DIR"])
        import multiprocessing.forkserver as mfs
        _set2 = mfs.set_forkserver_preload
        mfs.set_forkserver_preload = lambda mods: _set2([m for m in mods if m == "lazyfetch"] + extra
                                                        + [m for m in mods if m != "lazyfetch" and m not in extra])
    import lookpool
    t = time.time()
    res = lookpool.build_all(items, w, log=lambda s: print(s, file=sys.stderr, flush=True))
    LD = lookpool.LD
    out = {"seconds": round(time.time() - t, 1), "n": len(items), "cpu": cpu,
           "image": os.environ.get("HM3_IMAGE_DIGEST"),
           "errors": {lid: e for lid, (e, _b) in res.items() if e},
           "bodies": {lid: b for lid, (_e, b) in res.items()},
           "outputs": {lid: LD.outputs_of(o) + [LD.manifest_path(o)] for lid, _lk, o in items}}
    tmp = res_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f, indent=1, sort_keys=True)
    os.replace(tmp, res_path)
    print(f"lookbuild: {len(items)} looks in {out['seconds']} s, {len(out['errors'])} errors", file=sys.stderr)
    return 1 if out["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
