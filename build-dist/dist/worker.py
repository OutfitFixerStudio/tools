"""Build worker: claim -> fetch -> build in the pinned image -> upload, until the queue is empty (design sections 2/3b).

Runs INSIDE hm3-buildenv (container/run.sh --net host, or `docker run` on GitHub runners / the mirror host), with
/srv/work and /srv/incremental bind-mounted from an empty (or cached) work dir:

  python3 -I /opt/hm3dist/dist/worker.py --coord URL [--token-file F] [--node NAME] [--workers N] [--ram-gb G]
                                         [--state DIR] [--idle-exit SECONDS] [--max-chunks N]

Per claimed chunk:
  1. the spec (pickle, sha256 from the claim) and, once per snapshot, the snapshot index from the seeds;
  2. seed health: GET /health + a 1 MiB range read of a real pack before the bulk fetch (never trust a handshake);
     results go to the coordinator (/seedreport), which stops assigning slow / failing seeds;
  3. materialize: the whole snapshot as a skeleton (dirs, symlinks, placeholders with real size + mtime), the chunk's
     planned files fetched (range GETs, verified sha1), the rest fetched lazily on first open (lazyfetch.py);
  4. lookbuild.py on the chunk (the unchanged lookpool path), heartbeat every 60 s;
  5. result: every file the build created / changed under the tree (look outputs + manifests, store parts, variants,
     zones + .dep.json, memo records), as a tar.zst with an index {path: [sha1, size, mtime_ns, mode]}; outputs whose
     sha1 the spec already lists ("known") travel as "same <sha1>" without bytes. PUT to the coordinator.
Prints only counts and timings (public GitHub logs): no paths, no look names. The full log is inside the result.
"""
import hashlib
import io
import json
import os
import pickle
import platform
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cas  # noqa: E402

WRITE_ROOTS = ("/srv/work", "/srv/incremental")
SKIP_RX = ("/__pycache__/", "/sigs.sqlite", ".tmp", "/tmp/", "/.hm3dist/")


def log(msg):
    print(f"{time.strftime('%T')} worker: {msg}", flush=True)


class Coord:
    def __init__(self, url, token):
        self.url, self.token = url.rstrip("/"), token

    def call(self, method, path, obj=None, raw=None, headers=None, timeout=60):
        data = raw if raw is not None else (json.dumps(obj).encode() if obj is not None else None)
        r = urllib.request.Request(f"{self.url}/{path}", data=data, method=method)
        if self.token:
            r.add_header("Authorization", f"Bearer {self.token}")
        for k, v in (headers or {}).items():
            r.add_header(k, v)
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                b = resp.read()
                return resp.status, b
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except (urllib.error.URLError, OSError) as e:   # (coordinator not up yet / tunnel hiccup: caller retries)
            return 599, repr(e).encode()


def node_class():
    cpu = "?"
    try:
        for ln in open("/proc/cpuinfo"):
            if ln.startswith("model name"):
                cpu = ln.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    return f"{platform.machine()}|{cpu}|{os.environ.get('HM3_IMAGE_DIGEST', 'native')[:27]}"


def ram_gb():
    for ln in open("/proc/meminfo"):
        if ln.startswith("MemTotal"):
            return int(ln.split()[1]) / 2 ** 20
    return 16.0


# ----------------------------------------------------------------------------------------------- tree / snapshot
class Tree:
    """the worker's materialized snapshot: state.json {path: sha1 (fetched) | "" (placeholder)}"""

    def __init__(self, state):
        self.state = state
        os.makedirs(state, exist_ok=True)
        p = f"{state}/tree.json"
        self.have = json.load(open(p)) if os.path.exists(p) else {}
        self.snap = None

    def save(self):
        with open(f"{self.state}/tree.json.tmp", "w") as f:
            json.dump(self.have, f)
        os.replace(f"{self.state}/tree.json.tmp", f"{self.state}/tree.json")

    def materialize(self, snap):
        """skeleton of the snapshot: dirs, links, placeholders (sparse, real size + mtime); changed files reset"""
        d = snap.d
        for p in d["dirs"]:
            os.makedirs(p, exist_ok=True)
        for p, target in sorted(d["links"].items()):
            if os.path.islink(p) and os.readlink(p) == target:
                continue
            os.makedirs(os.path.dirname(p), exist_ok=True)
            if os.path.lexists(p):
                if os.path.isdir(p) and not os.path.islink(p):
                    continue   # (the image already has a real dir there)
                os.remove(p)
            os.symlink(target, p)
        n = 0
        for p, (s, size, mode, mtime) in d["files"].items():
            if self.have.get(p) == s and os.path.exists(p):
                continue
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.truncate(size)
            os.chmod(p, mode & 0o7777)
            os.utime(p, ns=(mtime, mtime))
            self.have[p] = ""
            n += 1
        for p in d.get("absent", []):
            if os.path.lexists(p) and not os.path.isdir(p):
                os.remove(p)
                self.have.pop(p, None)
        self.snap = snap
        return n

    def fetch(self, seeds, paths, parallel=6):
        files = self.snap.files
        want = {}
        for p in paths:
            e = files.get(p)
            if e and self.have.get(p) != e[0]:
                want.setdefault(e[0], []).append(p)
        if not want:
            return 0, 0

        def put(s, data):
            for p in want[s]:
                _size, mode, mtime = files[p][1:]
                tmp = f"{p}.fetch{os.getpid()}"
                with open(tmp, "wb") as f:
                    f.write(data)
                os.chmod(tmp, mode & 0o7777)
                os.utime(tmp, ns=(mtime, mtime))
                os.replace(tmp, p)
                self.have[p] = s
        t = cas.fetch_objects(seeds, self.snap, list(want), put, parallel=parallel)
        return len(want), t

    def lazy_state(self, seeds, token):
        """state for lazyfetch: the placeholders left (resolved path -> sha1) and where their objects are"""
        d = f"{self.state}/lazy"
        if os.path.isdir(f"{d}/fetched"):   # (markers of an earlier chunk: its files are in self.have by now)
            for f in os.listdir(f"{d}/fetched"):
                os.remove(f"{d}/fetched/{f}")
        os.makedirs(f"{d}/fetched", exist_ok=True)
        files = self.snap.files
        missing = {os.path.realpath(p): files[p][0] for p, s in self.have.items() if s == "" and p in files}
        objs = {s: self.snap.objects[s] for s in set(missing.values())}
        for name, obj in (("missing.json", missing), ("objects.json", objs),
                          ("lazy.json", {"seeds": seeds.urls, "token": token, "snap": self.snap.d["snap"]})):
            with open(f"{d}/{name}", "w") as f:
                json.dump(obj, f)
        if os.path.exists(f"{d}/misses.log"):
            os.remove(f"{d}/misses.log")
        return d

    def lazy_done(self, d):
        """fold the lazily fetched files back into the tree state; -> number of misses"""
        n = 0
        if os.path.exists(f"{d}/misses.log"):
            for ln in open(f"{d}/misses.log"):
                n += 1
        missing = json.load(open(f"{d}/missing.json"))
        fetched = set(os.listdir(f"{d}/fetched"))
        back = {}
        for p, s in self.have.items():
            if s == "":
                back.setdefault(os.path.realpath(p), []).append(p)
        for rp, s in missing.items():
            if hashlib.sha1(rp.encode("utf-8", "surrogateescape")).hexdigest() in fetched:   # (lazyfetch.marker)
                for p in back.get(rp, []):
                    self.have[p] = s
        return n


def stat_map(roots):
    m = {}
    for r in roots:
        for dp, dns, fns in os.walk(r):
            for fn in fns:
                p = os.path.join(dp, fn)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if not os.path.islink(p):
                    m[p] = (st.st_size, st.st_mtime_ns, st.st_ino)
    return m


def sha1_of(p):
    return cas.sha1_file(p)


# ----------------------------------------------------------------------------------------------- one chunk
def run_chunk(co, task, seeds, tree, args, token):
    b, c, a = task["build"], task["chunk"], task["attempt"]
    st, raw = co.call("GET", f"spec/{b}/{c}")
    if st != 200 or hashlib.sha256(raw).hexdigest() != task["spec_sha256"]:
        raise RuntimeError(f"spec {st} / sha256 mismatch")
    spec = pickle.loads(raw)
    t0 = time.time()
    if tree.snap is None or tree.snap.d["snap"] != task["snap"]:
        tree.snap = cas.Snapshot.load(seeds, task["snap"])
        np_ = tree.materialize(tree.snap)
        log(f"snapshot: {len(tree.snap.files)} files indexed, {np_} placeholders made")
    nf, nb = tree.fetch(seeds, spec.get("files", []))
    tf = time.time() - t0
    log(f"chunk {a}: {len(spec['items'])} looks; prefetched {nf} objects, {nb / 2**20:.1f} MiB in {tf:.1f} s")
    lz = tree.lazy_state(seeds, token)
    before = stat_map(WRITE_ROOTS)
    sp = f"{tree.state}/spec.pkl"
    with open(sp, "wb") as f:
        f.write(raw)
    res_p = f"{tree.state}/result.json"
    if os.path.exists(res_p):
        os.remove(res_p)
    env = dict(os.environ, HM3_LAZY_STATE=lz)
    for k, v in (spec.get("env") or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    env["LOOKPOOL_MIN_AVAIL_GB"] = os.environ.get("HM3_MIN_AVAIL_GB", "3")   # (the node's own memory guard)
    stop = threading.Event()

    def beat():
        while not stop.wait(60):
            co.call("POST", "heartbeat", {"build": b, "chunk": c, "attempt": a})
    hb = threading.Thread(target=beat, daemon=True)
    hb.start()
    t1 = time.time()
    with open(f"{tree.state}/build.log", "wb") as lf:
        rc = subprocess.run(["nice", "-n", str(args.get("nice", 19)), sys.executable, "-I", f"{HERE}/lookbuild.py", sp,
                             "--workers", str(args["workers"]), "--result", res_p], env=env, stdout=lf,
                            stderr=subprocess.STDOUT).returncode
    stop.set()
    tb = time.time() - t1
    misses = tree.lazy_done(lz)
    after = stat_map(WRITE_ROOTS)
    files, same, deleted = {}, {}, sorted(set(before) - set(after))
    known = spec.get("known") or {}
    snapf = tree.snap.files
    for p, sig in after.items():
        if before.get(p) == sig or any(x in p for x in SKIP_RX):
            continue
        s = sha1_of(p)
        if snapf.get(p, [None])[0] == s:   # (an input fetched / lazily filled: not a result)
            continue
        if known.get(p) == s:
            same[p] = s
            continue
        stt = os.stat(p)
        files[p] = [s, stt.st_size, stt.st_mtime_ns, stt.st_mode & 0o7777]
    result = json.load(open(res_p)) if os.path.exists(res_p) else {"errors": {"*": f"lookbuild rc {rc}"}}
    logtail = open(f"{tree.state}/build.log", "rb").read()[-200000:].decode("utf-8", "replace")
    idx = {"v": 1, "build": b, "chunk": c, "attempt": a, "node": args["node"], "klass": node_class(), "rc": rc,
           "files": files, "same": same, "deleted": deleted, "result": result, "misses": misses,
           "times": {"fetch_s": round(tf, 1), "build_s": round(tb, 1), "prefetch_bytes": nb}, "log": logtail}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:zst") as tf_:
        ib = json.dumps(idx, sort_keys=True).encode()
        ti = tarfile.TarInfo("_index.json")
        ti.size = len(ib)
        tf_.addfile(ti, io.BytesIO(ib))
        for p in sorted(files):
            tf_.add(p, arcname=p.lstrip("/"), recursive=False)
    body = buf.getvalue()
    st, _ = co.call("PUT", f"result/{b}/{c}/{a}", raw=body, headers={"X-Sha256": hashlib.sha256(body).hexdigest()},
                    timeout=600)
    log(f"chunk {a}: built in {tb:.0f} s (rc {rc}, {len(result.get('errors') or {})} look errors, {misses} lazy "
        f"misses); result {len(files)} files + {len(same)} same, {len(body) / 2**20:.1f} MiB -> {st}")
    tree.save()
    return st == 200


def main():
    a = sys.argv[1:]

    def opt(k, d=None):
        return a[a.index(k) + 1] if k in a else d
    token = open(opt("--token-file")).read().strip() if opt("--token-file") else os.environ.get("HM3_DIST_TOKEN")
    args = {"node": opt("--node", socket.gethostname()), "workers": int(opt("--workers", "4")),
            "ram": float(opt("--ram-gb", f"{ram_gb():.1f}")), "nice": int(opt("--nice", "19"))}
    state = opt("--state", "/srv/work/.hm3dist")
    idle_exit = float(opt("--idle-exit", "180"))
    max_chunks = int(opt("--max-chunks", "0"))
    co = Coord(opt("--coord"), token)
    pin = subprocess.run([sys.executable, "-I", f"{HERE}/cpupin.py", "--check"], capture_output=True, text=True)
    log(f"node class {node_class()}; cpu pin {'ok' if pin.returncode == 0 else 'FAILED ' + pin.stdout.strip()}")
    if pin.returncode != 0 and os.environ.get("HM3_PIN_OVERRIDE") != "1":
        return 3
    for d in (os.environ.get("TMPDIR"), os.environ.get("INCR_DIR")):
        if d:
            os.makedirs(d, exist_ok=True)
    tree = Tree(state)
    seeds, idle_since, done = None, time.time(), 0
    while True:
        st, b = co.call("POST", "claim", {"node": args["node"], "klass": node_class(), "ram_gb": args["ram"],
                                          "cpus": args["workers"]})
        if st == 410:
            log("queue finished")
            break
        if st == 204 or st != 200:
            if time.time() - idle_since > idle_exit:
                log(f"idle {idle_exit:.0f} s: exiting")
                break
            time.sleep(10)
            continue
        task = json.loads(b)
        idle_since = time.time()
        if seeds is None or seeds.urls != task["seeds"]:
            seeds = cas.Seeds(task["seeds"], token=token)
        probe = None
        if tree.snap is not None and tree.snap.objects:
            probe = f"packs/{next(iter(tree.snap.objects.values()))[0]}.pack"
        healthy = seeds.probe(probe)
        for u, s_ in seeds.stats.items():
            co.call("POST", "seedreport", {"seed": u, "ok": s_.get("ok"), "mbps": s_.get("probe_mbps")})
        if not healthy:
            co.call("POST", "fail", {"build": task["build"], "chunk": task["chunk"], "attempt": task["attempt"],
                                     "error": "no healthy seed"})
            log("no healthy seed")
            time.sleep(30)
            continue
        try:
            ok = run_chunk(co, task, seeds, tree, args, token)
        except Exception as e:   # noqa: BLE001
            log(f"chunk failed: {type(e).__name__}")
            co.call("POST", "fail", {"build": task["build"], "chunk": task["chunk"], "attempt": task["attempt"],
                                     "error": repr(e)[:1500]})
            ok = False
        for u, s_ in seeds.stats.items():
            if s_["s"] > 0:
                co.call("POST", "seedreport", {"seed": u, "ok": True, "mbps": round(s_["bytes"] / s_["s"] / 1e6, 1),
                                               "bytes": s_["bytes"], "s": s_["s"]})
                s_["bytes"], s_["s"] = 0, 0.0
        done += 1 if ok else 0
        idle_since = time.time()
        if max_chunks and done >= max_chunks:
            break
    log(f"{done} chunks done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
