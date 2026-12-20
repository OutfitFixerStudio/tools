"""Planner: affinity chunks + the snapshot index, from the per-look manifests (design section 2 "Planner").

  index_for(manifests, code_roots)      -> Index (files / links / dirs / absent, canonical paths, symlinks resolved)
  plan(looks, index, n_nodes, ...)      -> [Chunk]  (looks that share inputs together, ~target_s of work, LPT order)

A look's input set = the f: deps of its last manifest (+ the files of folders it listed / globbed, indexed so the
worker's skeleton gives the same listings; fetched lazily only if opened). Files read by >= COMMON looks form the common
set (every node fetches it once). Cost: the look's measured seconds (stats jsonl: lid, seconds, vmhwm_gb) when known,
else WARM_S + COLD_S per variant / zone dep whose file is missing now (cold work). Memory class from the last VmHWM.
Looks without a manifest are not planned (they build locally: their inputs are unknown).
"""
import glob
import json
import os
import stat as stmod

WARM_S, COLD_S, MAX_S = 5.3, 45.0, 240.0
COMMON = 50
CODE_DIRS = tuple(os.environ.get("PLAN_CODE_DIRS", "tools").split(","))   # (under H: the build code)
H = "/home/build/project"
EXTRA_CODE = [d for d in os.environ.get("PLAN_EXTRA_CODE", "").split(",") if d]


class Index:
    def __init__(self):
        self.files = {}    # resolved canonical path -> [size, mode, mtime_ns]
        self.links = {}    # canonical symlink path -> target
        self.dirs = set()
        self.absent = set()
        self.alias = {}    # path as the manifests write it -> resolved path

    def resolve(self, p):
        """canonical path -> resolved path, recording every symlink on the way (the worker recreates them)"""
        if p in self.alias:
            return self.alias[p]
        parts = p.strip("/").split("/")
        cur = ""
        for i, comp in enumerate(parts):
            nxt = f"{cur}/{comp}"
            try:
                st = os.lstat(nxt)
            except OSError:
                cur = cur + "/" + "/".join(parts[i:])
                break
            if stmod.S_ISLNK(st.st_mode):
                t = os.readlink(nxt)
                self.links[nxt] = t
                t = t if t.startswith("/") else os.path.normpath(os.path.join(cur or "/", t))
                rest = "/".join(parts[i + 1:])
                r = self.resolve(f"{t}/{rest}" if rest else t)
                self.alias[p] = r
                return r
            cur = nxt
        self.alias[p] = cur
        return cur

    def add_file(self, p):
        r = self.resolve(p)
        if r in self.files:
            return r
        try:
            st = os.stat(r)
        except OSError:
            self.absent.add(r)
            return None
        if not stmod.S_ISREG(st.st_mode):
            if stmod.S_ISDIR(st.st_mode):
                self.dirs.add(r)
            return None
        self.files[r] = [st.st_size, st.st_mode, st.st_mtime_ns]
        self.dirs.add(os.path.dirname(r))
        return r

    def add_listing(self, d):
        r = self.resolve(d)
        try:
            names = os.listdir(r)
        except OSError:
            self.absent.add(r)
            return
        self.dirs.add(r)
        for n in names:
            q = f"{r}/{n}"
            if os.path.isdir(q) and not os.path.islink(q):
                self.dirs.add(q)
            elif os.path.islink(q):
                self.resolve(q)
            else:
                self.add_file(q)


def load_manifest(out):
    try:
        with open(out + ".deps.json") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def look_inputs(m, idx):
    """-> resolved file paths of a look's f: deps (folders it listed / globbed are indexed, not prefetched)"""
    fs = []
    for p, s in m["deps"].items():
        if not isinstance(s, str):
            continue
        if s.startswith("f:"):
            r = idx.add_file(p)
            if r:
                fs.append(r)
        elif s.startswith("l:"):
            idx.add_listing(p)
        elif s.startswith("g:"):
            pat = p
            for q in glob.glob(pat, recursive="**" in pat):
                idx.add_file(q)
            idx.dirs.add(idx.resolve(os.path.dirname(pat.split("*")[0].rstrip("/")) or "/"))
        elif s == "d":
            idx.dirs.add(idx.resolve(p))
        elif s == "-":   # (absent when recorded; it may exist now: then it is indexed like any input)
            if os.path.lexists(idx.resolve(p)):
                idx.add_file(p)
            else:
                idx.absent.add(idx.resolve(p))
    for p in (m.get("code2") or {}).get("mod", {}):
        r = idx.add_file(p)
        if r:
            fs.append(r)
    return fs


def code_files(idx):
    fs = []
    for d in [f"{H}/{c}" for c in CODE_DIRS] + EXTRA_CODE:
        r = idx.resolve(d)
        for dp, dns, fns in os.walk(r):
            dns[:] = [x for x in dns if x != "__pycache__"]
            idx.dirs.add(dp)
            for fn in fns:
                if fn.endswith(".py"):
                    q = idx.add_file(f"{dp}/{fn}")
                    if q:
                        fs.append(q)
    return fs


class Chunk:
    def __init__(self, cid):
        self.cid, self.looks, self.eh, self.mem, self.files = cid, [], 0.0, "S", set()

    def to_json(self):
        return {"chunk": self.cid, "looks": [x[0] for x in self.looks], "eh": round(self.eh, 1), "mem": self.mem,
                "files": len(self.files)}


def mem_class(gb):
    return "S" if gb < 3.5 else ("M" if gb < 6 else "L")


def cost_of(lid, m, idx_files, stats):
    st = stats.get(lid)
    if st and st.get("seconds"):
        return float(st["seconds"]), mem_class(st.get("vmhwm_gb", 2.5))
    cold = sum(1 for p, s in m["deps"].items() if isinstance(s, str) and s.startswith("f:") and
               ("/lib/variants/" in p or "/lib/zones/" in p) and not os.path.exists(p))
    return min(MAX_S, WARM_S + COLD_S * cold), "S"


def plan(looks, idx, n_nodes, stats=None, target_s=600.0, common=COMMON, log=print):
    """looks [(lid, lk, out, manifest)] -> (chunks, common files, per-look file sets, code files)"""
    stats = stats or {}
    files_of, cost, mem = {}, {}, {}
    for lid, _lk, out, m in looks:
        files_of[lid] = set(look_inputs(m, idx))
        od = os.path.dirname(out)
        for o in [out] + list(m.get("outputs") or {}):   # (output folders must exist on the worker)
            idx.dirs.add(idx.resolve(os.path.dirname(o)))
            if os.path.dirname(o) != od and os.path.isfile(o):
                # shared outputs that exist here (parts/store/*: content-addressed, reused if present) travel as
                # inputs: the node reuses them as a build here would instead of re-making them
                r = idx.add_file(o)
                if r:
                    files_of[lid].add(r)
    code = code_files(idx)
    refs = {}
    for lid, fs in files_of.items():
        for f in fs:
            refs.setdefault(f, set()).add(lid)
    common_set = {f for f, ls in refs.items() if len(ls) >= common} | set(code)
    for lid, _lk, _out, m in looks:
        cost[lid], mem[lid] = cost_of(lid, m, idx.files, stats)
    total = sum(cost.values())
    target = max(30.0, min(target_s, total / max(1, 2 * n_nodes)))
    size = {f: idx.files[f][0] for f in refs if f in idx.files}
    unassigned = set(files_of)
    order = sorted(unassigned, key=lambda x: -cost[x])
    chunks = []
    while unassigned:
        c = Chunk(f"c{len(chunks):04d}")
        seed = next(x for x in order if x in unassigned)
        overlap = {}

        def add(lid):
            unassigned.discard(lid)
            c.looks.append((lid, cost[lid]))
            c.eh += cost[lid]
            if "LMS".index(mem[lid]) < "LMS".index(c.mem):
                c.mem = mem[lid]
            for f in files_of[lid] - common_set:
                if f in c.files:
                    continue
                c.files.add(f)
                for o in refs.get(f, ()):
                    if o in unassigned:
                        overlap[o] = overlap.get(o, 0) + size.get(f, 0)
            overlap.pop(lid, None)
        add(seed)
        while c.eh < target and unassigned:
            cand = [(v, o) for o, v in overlap.items() if o in unassigned]
            nxt = max(cand)[1] if cand else next(x for x in order if x in unassigned)
            add(nxt)
        chunks.append(c)
    chunks.sort(key=lambda c: -c.eh)
    fetch = sum(sum(size.get(f, 0) for f in c.files) for c in chunks)
    log(f"plan: {len(looks)} looks -> {len(chunks)} chunks (target {target:.0f} s), common {len(common_set)} files "
        f"{sum(idx.files[f][0] for f in common_set if f in idx.files) / 2**20:.0f} MiB, chunk-specific "
        f"{fetch / 2**30:.2f} GiB, {len(idx.files)} files indexed")
    return chunks, common_set, files_of, code
