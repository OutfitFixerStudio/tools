"""Distributed look stage: plan -> publish -> queue -> merge + validate -> {lid: (err, body)} (design section 7).

  run(items, cfg, local_build=None, log=print) -> (res {lid: (err, body)}, local [(lid, lk, out, key)], report)

items: lookpool's dirty list [(lid, ClassLook, out, key, why)]. Runs in the build's process on the main host, inside the
build's input snapshot (canonical paths are real paths there). Every infrastructure problem degrades to local:
looks without a manifest, rejected results, quarantined node classes, a coordinator that sees no progress, all come
back in `local` for lookpool to build as today. A build never depends on remote nodes.

cfg (dict; from env via config_from_env()):
  store        pack store root (served by seed.py)         HM3_DIST_STORE   /srv/work/dist/store
  state        coordinator db + results                     HM3_DIST_STATE   /srv/work/dist/coord
  seeds        seed URLs given to workers (best first)       HM3_DIST_SEEDS   http://10.46.0.1:8480,http://10.46.0.2:8480
  binds        coordinator listen addresses                  HM3_DIST_BIND    10.46.0.1:8481,127.0.0.1:8481
  token_file   bearer token for coordinator + seeds          HM3_DIST_TOKEN_FILE
  nodes        expected remote nodes (planning)              HM3_DIST_NODES   20
  mirror       rsync target of the immutable packs           HM3_DIST_MIRROR  (e.g. root@10.46.0.2:/srv/hm3dist/store)
  dispatch     shell command that starts the remote workers  HM3_DIST_DISPATCH (e.g. gh workflow run ...)
  stall_s      no result for this long + nothing leased -> the rest goes local   HM3_DIST_STALL_S 900
  verify_pct   share of chunks re-run on another node class  HM3_DIST_VERIFY_PCT 3
  manifests    dir with <lid>.PRIM.deps.json to plan from (tests; default: next to each look's output)
"""
import hashlib
import io
import json
import os
import pickle
import shlex
import subprocess
import tarfile
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cas  # noqa: E402
import coord as C  # noqa: E402
import plan as P  # noqa: E402

ENV_RX = tuple(os.environ.get("DIST_ENV_PREFIXES", "BUILD_,HM3_,INCR,LOOKPOOL_,LOOKDEPS_,LOOK_INCR,PRIM_FAST").split(","))
# (the env switches of the build that travel with every chunk: names starting with one of these)
ENV_SKIP = ("HM3_IMAGE_DIGEST", "HM3_DIST_", "HM3_LAZY_STATE", "HM3_PIN_OVERRIDE", "LOOKPOOL_DIST", "LOOKPOOL_IMAGE")


def config_from_env():
    e = os.environ.get
    return {"store": e("HM3_DIST_STORE", "/srv/work/dist/store"),
            "state": e("HM3_DIST_STATE", "/srv/work/dist/coord"),
            "seeds": [s for s in e("HM3_DIST_SEEDS", "http://10.46.0.1:8480,http://10.46.0.2:8480").split(",") if s],
            "binds": [s for s in e("HM3_DIST_BIND", "10.46.0.1:8481,127.0.0.1:8481").split(",") if s],
            "token_file": e("HM3_DIST_TOKEN_FILE"), "nodes": int(e("HM3_DIST_NODES", "20")),
            "mirror": e("HM3_DIST_MIRROR"), "dispatch": e("HM3_DIST_DISPATCH"),
            "stall_s": float(e("HM3_DIST_STALL_S", "900")), "verify_pct": float(e("HM3_DIST_VERIFY_PCT", "3")),
            "manifests": e("HM3_DIST_MANIFESTS"), "local_class": e("HM3_DIST_LOCAL_CLASS", "local")}


def build_env():
    return {k: v for k, v in os.environ.items() if k.startswith(ENV_RX) and not k.startswith(ENV_SKIP)}


def sampled(build, chunk, pct):
    return int(hashlib.sha1(f"{build}/{chunk}".encode()).hexdigest()[:8], 16) % 10000 < pct * 100


# ------------------------------------------------------------------------------------------------ publish
def publish(cfg, idx, chunks, common, log):
    st = cas.Store(cfg["store"], state=os.path.join(cfg["state"], "store-state"))
    files = {}
    t = time.time()
    for p, (size, mode, mtime) in idx.files.items():
        files[p] = [st.hc.sha1(p), size, mode, mtime]
    st.hc.commit()
    log(f"dist: hashed {len(files)} files in {time.time() - t:.0f} s")
    groups = [sorted((p, files[p][0]) for p in common if p in files)]
    seen = set(common)
    for c in chunks:
        g = sorted((p, files[p][0]) for p in c.files if p in files and p not in seen)
        seen |= c.files
        groups.append(g)
    groups.append(sorted((p, files[p][0]) for p in files if p not in seen))
    new_packs, nb = st.add_groups(groups, cas.RootMap(), log)
    snap = time.strftime("%Y%m%d-%H%M%S") + "-" + hashlib.sha1(
        json.dumps(sorted((p, v[0]) for p, v in files.items())).encode()).hexdigest()[:8]
    st.write_snapshot(snap, files, links=idx.links, dirs=sorted(idx.dirs), absent=sorted(idx.absent - set(files)))
    pack_of = {}
    for p, v in files.items():
        w = st.where(v[0])
        pack_of[p] = w[0]
    return snap, files, pack_of, new_packs, nb


def mirror(cfg, snap, log):
    """push new immutable packs, then the snapshot index, then READY (a mirror never serves an incomplete snapshot)"""
    tgt = cfg.get("mirror")
    if not tgt:
        return True
    s = cfg["store"]
    ssh = ["-e", "ssh -o BatchMode=yes -o ConnectTimeout=10"]
    steps = [["rsync", "-a", "--ignore-existing", *ssh, f"{s}/packs/", f"{tgt}/packs/"],
             ["rsync", "-a", *ssh, f"{s}/snap/{snap}.json.zst", f"{tgt}/snap/"],
             ["rsync", "-a", *ssh, f"{s}/snap/{snap}.READY", f"{tgt}/snap/"]]
    t = time.time()
    for cmd in steps:
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode:
            log(f"dist: mirror push failed ({r.returncode}): {r.stderr.strip()[-300:]}")
            return False
    log(f"dist: mirror {tgt} up to date in {time.time() - t:.0f} s")
    return True


# ------------------------------------------------------------------------------------------------ merge + validate
def read_result(path):
    with tarfile.open(path, "r:zst") as tf:
        idx = json.loads(tf.extractfile("_index.json").read())
        data = {}
        for m in tf.getmembers():
            if m.name != "_index.json" and m.isfile():
                data["/" + m.name] = tf.extractfile(m).read()
    return idx, data


def merge(idx, data, own_outputs, log, snap_files=None, merged=None, since=None):
    """write the result's files at their canonical paths. An existing file with other bytes is replaced when it is an
    output of the chunk's own looks, or when it is still the version the node started from (snap_files: the published
    snapshot; the node re-made it as a build here would, e.g. a stale variant cache), or - not in the snapshot - when
    it is older than the publish (since: a side file the plan did not ship, re-made). It is a conflict when it changed
    here since publishing, or when another chunk of this build already merged other bytes there (merged {path: sha1},
    updated: two nodes disagreeing on a shared file). -> (written, same, conflicts [path])"""
    written = same = 0
    conflicts = []
    snap_files = snap_files or {}
    merged = {} if merged is None else merged
    for p, (s, size, mtime, mode) in idx["files"].items():
        b = data.get(p)
        if b is None or len(b) != size or cas.sha1_bytes(b) != s:
            conflicts.append(p + " (corrupt in archive)")
            continue
        if merged.get(p, s) != s:
            conflicts.append(p + " (another chunk merged other bytes)")
            continue
        if os.path.exists(p):
            if os.path.getsize(p) == size and cas.sha1_file(p) == s:
                same += 1
                merged[p] = s
                continue
            if p not in own_outputs:
                sv = snap_files.get(p)
                if sv:
                    ok = cas.sha1_file(p) == sv[0]
                else:
                    ok = since is not None and os.stat(p).st_mtime < since
                if not ok:
                    conflicts.append(p)
                    continue
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = f"{p}.dist{os.getpid()}"
        with open(tmp, "wb") as f:
            f.write(b)
        os.chmod(tmp, mode)
        os.utime(tmp, ns=(mtime, mtime))
        os.replace(tmp, p)
        merged[p] = s
        written += 1
    for p, s in idx.get("same", {}).items():
        if not os.path.exists(p) or cas.sha1_file(p) != s:
            conflicts.append(p + " (same-ref but local differs)")
    return written, same, conflicts


def result_digest(idx):
    """what two runs of one chunk must agree on: every produced file's sha1 (bytes or same-ref), per look the error"""
    d = {p: v[0] for p, v in idx["files"].items()}
    d.update(idx.get("same", {}))
    errs = sorted((idx.get("result") or {}).get("errors", {}).items())
    return hashlib.sha1(json.dumps([sorted(d.items()), errs]).encode()).hexdigest(), d


# ------------------------------------------------------------------------------------------------ run
def run(items, cfg, local_build=None, log=print, LD=None):
    t0 = time.time()
    rep = {"nodes": {}, "chunks": 0, "remote_looks": 0, "local_looks": 0, "rejected": [], "quarantined": [],
           "verify": {"match": 0, "mismatch": 0}, "bytes_up": 0, "bytes_down": 0}
    looks, local = [], []
    for lid, lk, out, key, _why in items:
        mp = os.path.join(cfg["manifests"], os.path.basename(out) + ".deps.json") if cfg.get("manifests") else None
        m = P.load_manifest(mp[:-len(".deps.json")]) if mp else P.load_manifest(out)
        (looks if m else local).append((lid, lk, out, m) if m else (lid, lk, out, key))
    by_lid = {lid: (lk, out) for lid, lk, out, _k, _w in items}
    keys = {lid: k for lid, _lk, _o, k, _w in items}
    if not looks:
        return {}, local, rep
    idx = P.Index()
    chunks, common, files_of, _code = P.plan(looks, idx, cfg["nodes"], log=log)
    t_pub = time.time()
    snap, files, pack_of, _np, nb = publish(cfg, idx, chunks, common, log)
    rep["bytes_published"] = nb
    mt = threading.Thread(target=mirror, args=(cfg, snap, log), daemon=True)
    mt.start()
    token = open(cfg["token_file"]).read().strip() if cfg.get("token_file") else None
    os.makedirs(cfg["state"], exist_ok=True)
    co = C.Coord(os.path.join(cfg["state"], "coord.sqlite"), cfg["state"])
    build = time.strftime("b%Y%m%d-%H%M%S")
    env = build_env()
    manifests = {lid: m for lid, _lk, _o, m in looks}
    specs = []
    for c in chunks:
        its = [(lid, by_lid[lid][0], by_lid[lid][1]) for lid, _c in c.looks]
        known = {}
        for lid, _c in c.looks:
            for p, (_ss, sh) in (manifests[lid].get("outputs") or {}).items():
                if isinstance(sh, str) and sh.startswith("f:"):
                    known[p] = sh[2:]
        prefetch = sorted((c.files | common) & set(files))
        spec = pickle.dumps({"v": 1, "items": pickle.dumps(its, protocol=5), "env": env, "files": prefetch,
                             "known": known}, protocol=5)   # (items nested: the worker reads the rest without the code)
        specs.append({"chunk": c.cid, "eh": c.eh, "mem": c.mem, "spec": spec,
                      "packs": sorted({pack_of[p] for p in prefetch})})
    co.new_build(build, snap, cfg["seeds"], specs)
    servers = C.serve(co, cfg["binds"], token)
    log(f"dist: build {build}: {len(chunks)} chunks / {len(looks)} looks queued; coordinator on {cfg['binds']}")
    if cfg.get("dispatch"):
        r = subprocess.run(cfg["dispatch"], shell=True, capture_output=True, text=True,
                           env=dict(os.environ, HM3_DIST_BUILD=build))
        log(f"dist: dispatch rc {r.returncode} {r.stdout.strip()[-200:]} {r.stderr.strip()[-200:]}")
    chunk_looks = {c.cid: [lid for lid, _x in c.looks] for c in chunks}
    res = {}
    accepted = {}        # chunk -> (klass, digest, attempt)
    pending_verify = {}  # chunk -> klass that must differ
    verified = set()
    by_klass = {}
    local_done = set()
    merged = {}   # path -> sha1 merged by this build (two chunks must agree on a shared file)
    last_progress = time.time()

    def local_worker():
        """the main host as one more worker: claims through the same queue, builds with lookpool's own pool"""
        while True:
            code, task = co.claim("the main host-local", cfg["local_class"], "local", 64, 8, lease_s=6 * 3600)
            if code != 200:
                if code == 410 or stop.is_set():
                    return
                time.sleep(5)
                continue
            if task["kind"] != "main":
                co.cancel(build, task["chunk"])   # (verify / dup runs need another class: not local)
                continue
            lids = chunk_looks[task["chunk"]]
            r = local_build([(lid, by_lid[lid][0], by_lid[lid][1], keys[lid], "dist-local") for lid in lids])
            with lock:
                res.update(r)
                local_done.add(task["chunk"])
                rep["local_looks"] += len(lids)
            co.mark_taken(build, task["chunk"], task["attempt"])
    stop = threading.Event()
    lock = threading.Lock()
    lw = threading.Thread(target=local_worker, daemon=True) if local_build else None
    if lw:
        lw.start()
    try:
        while True:
            for chunk, attempt, kind, node, klass, path in co.take_results(build):
                last_progress = time.time()
                try:
                    ridx, data = read_result(path)
                except (OSError, ValueError, tarfile.TarError) as e:
                    log(f"dist: {chunk}.{attempt} unreadable result: {e!r}")
                    rep["rejected"].append(chunk)
                    continue
                rep["bytes_down"] += os.path.getsize(path)
                rep["nodes"].setdefault(node, {"klass": klass, "chunks": 0, "looks": 0, "build_s": 0})
                dg, _d = result_digest(ridx)
                if kind in ("verify", "dup"):
                    prim = accepted.get(chunk)
                    verified.add(chunk)
                    if prim:
                        ok = prim[1] == dg
                        rep["verify"]["match" if ok else "mismatch"] += 1
                        if not ok:
                            bad = prim[0] if kind == "verify" else klass
                            log(f"dist: DETERMINISM MISMATCH on {chunk}: {prim[0]} vs {klass}; quarantine {bad}")
                            rep["quarantined"].append(bad)
                            for ch in by_klass.get(bad, []):
                                for lid in chunk_looks[ch]:
                                    res.pop(lid, None)
                                    local.append((lid, by_lid[lid][0], by_lid[lid][1], keys[lid]))
                    continue
                if chunk in accepted or chunk in local_done:
                    continue
                if klass in rep["quarantined"]:
                    for lid in chunk_looks[chunk]:
                        local.append((lid, by_lid[lid][0], by_lid[lid][1], keys[lid]))
                    continue
                own = set()
                for lid in chunk_looks[chunk]:
                    o = by_lid[lid][1]
                    own |= set(LD.outputs_of(o)) | {LD.manifest_path(o)} if LD else {o}
                w, s, conf = merge(ridx, data, own, log, snap_files=files, merged=merged, since=t_pub)
                r = ridx.get("result") or {}
                errs, bodies = r.get("errors") or {}, r.get("bodies") or {}
                n_ok = 0
                for lid in chunk_looks[chunk]:
                    lk, out = by_lid[lid]
                    if lid in errs:
                        res[lid] = (errs[lid], None)
                        continue
                    ok, _m, why = LD.look_check(out, keys[lid]) if LD else (True, None, "clean")
                    if ok:
                        res[lid] = (None, bodies.get(lid))
                        n_ok += 1
                    else:
                        rep["rejected"].append(f"{lid}: {why[:120]}")
                        local.append((lid, lk, out, keys[lid]))
                accepted[chunk] = (klass, dg, attempt)
                by_klass.setdefault(klass, []).append(chunk)
                nd = rep["nodes"][node]
                nd["chunks"] += 1
                nd["looks"] += n_ok
                nd["build_s"] += (ridx.get("times") or {}).get("build_s", 0)
                rep["remote_looks"] += n_ok
                log(f"dist: {chunk} from {node}: {n_ok}/{len(chunk_looks[chunk])} looks accepted, {w} files written, "
                    f"{s} already equal, {len(conf)} conflicts, {ridx.get('misses', 0)} lazy misses")
                if conf:
                    log(f"dist: conflicts {conf[:5]}")
                if sampled(build, chunk, cfg["verify_pct"]):
                    co.add_verify(build, chunk, klass)
                    pending_verify[chunk] = klass
            cnt = co.counts(build)
            open_ = cnt.get("todo", 0) + cnt.get("leased", 0)
            main_left = [c.cid for c in chunks if c.cid not in accepted and c.cid not in local_done]
            if not main_left and not cnt.get("leased"):
                break
            if not main_left and cnt.get("todo") and time.time() - last_progress > 120:
                break   # (only verify runs left that no other class picked up: skip them)
            if time.time() - last_progress > cfg["stall_s"] and not cnt.get("done"):
                log(f"dist: no progress for {cfg['stall_s']:.0f} s ({cnt}); the rest goes local")
                for ch in main_left:
                    co.cancel(build, ch)
                    for lid in chunk_looks[ch]:
                        local.append((lid, by_lid[lid][0], by_lid[lid][1], keys[lid]))
                break
            if open_ == 0 and main_left:
                failed = [ch for ch in main_left]
                for ch in failed:
                    for lid in chunk_looks[ch]:
                        local.append((lid, by_lid[lid][0], by_lid[lid][1], keys[lid]))
                log(f"dist: {len(failed)} chunks failed remotely; local")
                break
            co.wait(5)
    finally:
        stop.set()
        co.close_build(build)
        for s in servers:
            s.shutdown()
    if lw:
        lw.join(timeout=5)
    rep["seconds"] = round(time.time() - t0)
    rep["chunks"] = len(chunks)
    rep["seeds"] = co.status()["seeds"]
    rep["verify"]["not_run"] = len(set(pending_verify) - verified)
    seen = set()
    local = [x for x in local if not (x[0] in seen or seen.add(x[0]))]
    log(f"dist: done in {rep['seconds']} s: {rep['remote_looks']} looks remote, {rep['local_looks']} local-worker, "
        f"{len(local)} back to local; verify {rep['verify']}; quarantined {rep['quarantined']}")
    return res, local, rep
