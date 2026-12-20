"""Offline remote-node test (no network between the main host and the node): an encrypted bundle in, encrypted results out.
Run INSIDE a build sandbox with the build env sourced.

  python3 -I ghtest.py export LOOKS.pkl IDX_LIST OUTDIR MANIFEST_DIR BUNDLE [NODES]
      plan + publish the looks' inputs to BUNDLE/store (packs + snapshot), chunk specs to BUNDLE/specs, BUNDLE/meta.json
  python3 -I ghtest.py verify LOOKS.pkl BUNDLE RESULTS_DIR REPORT.json
      merge every RESULTS_DIR/*.tar.zst (the node's results, as xcpu_mini.py leaves them) at the canonical paths, then
      lookpool.check: a look counts as built remotely only if its manifest checks clean here (same key, same inputs)

The node side is tests/xcpu_mini.py (seed + queue + worker in one container, loopback only) on BUNDLE.
"""
import glob
import json
import os
import pickle
import sys
import time

H = os.path.expanduser("~/project")
D = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dist")
sys.path[:0] = [f"{H}/work/parts/tools", f"{H}/work/outfits/tools", f"{H}/work/layers/tools", D]


def log(s):
    print(s, flush=True)


def export(pkl, idxs, od, mdir, bundle, nodes="2"):
    looks = pickle.load(open(pkl, "rb"))
    sel = [looks[int(i)] for i in idxs.split(",")]
    import lookpool
    import dist
    import plan as P
    os.makedirs(od, exist_ok=True)
    items = [(lk.lid, lk, f"{od}/{lk.lid}.PRIM") for _nm, lk in sel]
    _clean, dirty = lookpool.check(items, log=log)
    looks_m = []
    for lid, lk, out, _key, _why in dirty:
        m = P.load_manifest(os.path.join(mdir, os.path.basename(out)))
        if not m:
            sys.exit(f"ghtest: no manifest for {lid} in {mdir}")
        looks_m.append((lid, lk, out, m))
    idx = P.Index()
    chunks, common, _files_of, _code = P.plan(looks_m, idx, int(nodes), log=log)
    cfg = {"store": f"{bundle}/store", "state": f"{bundle}.state"}
    t_pub = time.time()
    snap, files, _pack_of, _np, nb = dist.publish(cfg, idx, chunks, common, log)
    by_lid = {lid: (lk, out) for lid, lk, out, _m in looks_m}
    manifests = {lid: m for lid, _lk, _o, m in looks_m}
    env = dist.build_env()
    build = time.strftime("b%Y%m%d-%H%M%S")
    os.makedirs(f"{bundle}/specs", exist_ok=True)
    meta = {"build": build, "snap": snap, "outdir": od, "idx": [int(i) for i in idxs.split(",")], "chunks": {},
            "bytes_published": nb, "files": len(files), "published": t_pub}
    for c in chunks:
        its = [(lid, by_lid[lid][0], by_lid[lid][1]) for lid, _c in c.looks]
        known = {}
        for lid, _c in c.looks:
            for p, (_ss, sh) in (manifests[lid].get("outputs") or {}).items():
                if isinstance(sh, str) and sh.startswith("f:"):
                    known[p] = sh[2:]
        prefetch = sorted((c.files | common) & set(files))
        spec = pickle.dumps({"v": 1, "items": pickle.dumps(its, protocol=5), "env": env, "files": prefetch,
                             "known": known}, protocol=5)
        with open(f"{bundle}/specs/{build}.{c.cid}.pkl", "wb") as f:
            f.write(spec)
        meta["chunks"][c.cid] = [lid for lid, _x in c.looks]
    json.dump(meta, open(f"{bundle}/meta.json", "w"), indent=1)
    log(f"ghtest: {len(looks_m)} looks in {len(chunks)} chunks, {len(files)} files, {nb / 1e6:.0f} MB packed -> {bundle}")


def verify(pkl, bundle, rdir, outp):
    import lookpool
    import dist
    LD = lookpool.LD
    meta = json.load(open(f"{bundle}/meta.json"))
    looks = pickle.load(open(pkl, "rb"))
    od = meta["outdir"]
    items = [(lk.lid, lk, f"{od}/{lk.lid}.PRIM") for _nm, lk in (looks[i] for i in meta["idx"])]
    outs = {lid: out for lid, _lk, out in items}
    rep = {"results": {}, "conflicts": [], "errors": {}}
    from compression import zstd
    snap_files = json.loads(zstd.decompress(open(f"{bundle}/store/snap/{meta['snap']}.json.zst", "rb").read()))["files"]
    merged = {}
    for path in sorted(glob.glob(f"{rdir}/*.tar.zst")):
        chunk = os.path.basename(path).split(".")[1]
        ridx, data = dist.read_result(path)
        own = set()
        for lid in meta["chunks"].get(chunk, []):
            own |= set(LD.outputs_of(outs[lid])) | {LD.manifest_path(outs[lid])}
        w, s, conf = dist.merge(ridx, data, own, log, snap_files=snap_files, merged=merged, since=meta.get("published"))
        r = ridx.get("result") or {}
        rep["errors"].update(r.get("errors") or {})
        rep["results"][os.path.basename(path)] = {"written": w, "same": s, "conflicts": len(conf),
                                                  "misses": ridx.get("misses", 0), "times": ridx.get("times"),
                                                  "cpu": r.get("cpu"), "image": r.get("image"), "n": r.get("n"),
                                                  "seconds": r.get("seconds")}
        rep["conflicts"] += conf
    clean, dirty = lookpool.check(items, log=log)
    rep["accepted"] = sorted(clean)
    rep["rejected"] = {lid: why for lid, _ck, _o, _k, why in dirty}
    json.dump(rep, open(outp, "w"), indent=1, default=str)
    log(f"ghtest verify: {len(clean)}/{len(items)} looks accepted (look_check clean), {len(dirty)} rejected, "
        f"{len(rep['conflicts'])} conflicts, {len(rep['errors'])} build errors")


if __name__ == "__main__":
    a = sys.argv[1:]
    {"export": export, "verify": verify}[a[0]](*a[1:])
