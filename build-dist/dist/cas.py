"""Content-addressed pack store + snapshot index + HTTP(S range) client (buildnodes-1220 design sections 3, 3b).

Store layout (on a seed; immutable files only, so a mirror is a plain `rsync --ignore-existing`):
    packs/<pid>.pack              zstd frames, one per object (an object = one file's bytes, keyed by sha1)
    packs/<pid>.idx.json          {sha1: [offset, length, raw_size]}
    snap/<snap>.json.zst          snapshot index: {"v", "snap", "files": {path: [sha1, size, mode, mtime_ns]}, "links": {path:
                                  target}, "dirs": [path...], "absent": [path...], "objects": {sha1: [pid, off, len, raw]}}
    snap/<snap>.READY             written last: a seed serves a snapshot only when its READY exists
Writer state (the main host only, never served): <store>/../state/objects.sqlite (sha1 -> pid/off/len/raw) and
hashcache.sqlite ((path, size, mtime_ns, ino) -> sha1).

Paths in the index are CANONICAL (the main host absolute paths: /home/build/project/..., /srv/work/...);
`root_map` translates them to where the bytes are on the publishing host (a sandbox, the build's snapshot dir).
sha1 = sha1 of the file content, the same value as lookdeps' "f:<sha1>" signatures.
"""
import hashlib
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from compression import zstd
from concurrent.futures import ThreadPoolExecutor

PACK_TARGET = 32 << 20
LEVEL = 3


# --------------------------------------------------------------------------------------------------- helpers
def sha1_file(p):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def sha1_bytes(b):
    return hashlib.sha1(b).hexdigest()


def write_json_zst(path, obj):
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(zstd.compress(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode(), LEVEL))
    os.replace(tmp, path)


def read_json_zst(data_or_path):
    b = data_or_path if isinstance(data_or_path, (bytes, bytearray)) else open(data_or_path, "rb").read()
    return json.loads(zstd.decompress(b))


class RootMap:
    """canonical path -> host path: longest matching prefix wins; identity when nothing matches"""

    def __init__(self, pairs=()):
        self.pairs = sorted(((c.rstrip("/"), h.rstrip("/")) for c, h in pairs), key=lambda x: -len(x[0]))

    def __call__(self, p):
        for c, h in self.pairs:
            if p == c or p.startswith(c + "/"):
                return h + p[len(c):]
        return p


class HashCache:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("create table if not exists h (path text primary key, size int, mtime int, ino int, sha1 text)")
        self.lock = threading.Lock()

    def sha1(self, p, st=None):
        st = st or os.stat(p)
        with self.lock:
            r = self.db.execute("select size, mtime, ino, sha1 from h where path=?", (p,)).fetchone()
        if r and r[:3] == (st.st_size, st.st_mtime_ns, st.st_ino):
            return r[3]
        s = sha1_file(p)
        with self.lock:
            self.db.execute("insert or replace into h values (?,?,?,?,?)", (p, st.st_size, st.st_mtime_ns, st.st_ino, s))
        return s

    def commit(self):
        with self.lock:
            self.db.commit()


# --------------------------------------------------------------------------------------------------- writer
class Store:
    """the publishing side (the main host): adds objects into new packs and writes snapshot indexes"""

    def __init__(self, root, state=None):
        self.root = root
        self.state = state or os.path.join(os.path.dirname(root.rstrip("/")), "state")
        for d in (f"{root}/packs", f"{root}/snap", self.state):
            os.makedirs(d, exist_ok=True)
        self.db = sqlite3.connect(f"{self.state}/objects.sqlite")
        self.db.execute("create table if not exists o (sha1 text primary key, pid text, off int, len int, raw int)")
        self.hc = HashCache(f"{self.state}/hashcache.sqlite")

    def has(self, sha1):
        return self.db.execute("select 1 from o where sha1=?", (sha1,)).fetchone() is not None

    def where(self, sha1):
        r = self.db.execute("select pid, off, len, raw from o where sha1=?", (sha1,)).fetchone()
        return list(r) if r else None

    def add_groups(self, groups, rmap, log=print):
        """groups: [[(canonical path, sha1), ...], ...] in affinity order. Objects not yet stored are packed, a group's
        objects together (a new pack starts when the current one passes PACK_TARGET). -> (new packs, new bytes)"""
        new_packs, new_bytes = [], 0
        cur = None

        def close():
            nonlocal cur
            if cur is None:
                return
            f, pid, idx = cur
            f.close()
            os.replace(f"{self.root}/packs/{pid}.pack.tmp", f"{self.root}/packs/{pid}.pack")
            with open(f"{self.root}/packs/{pid}.idx.json.tmp", "w") as fh:
                json.dump(idx, fh, sort_keys=True)
            os.replace(f"{self.root}/packs/{pid}.idx.json.tmp", f"{self.root}/packs/{pid}.idx.json")
            self.db.executemany("insert or ignore into o values (?,?,?,?,?)",
                                [(s, pid, o, n, r) for s, (o, n, r) in idx.items()])
            self.db.commit()
            new_packs.append(pid)
            cur = None
        seen = set()
        for g in groups:
            for p, s in g:
                if s in seen or self.has(s):
                    continue
                seen.add(s)
                data = open(rmap(p), "rb").read()
                if sha1_bytes(data) != s:   # (the file changed since it was hashed: never publish a mismatch)
                    raise RuntimeError(f"cas: {p} changed while publishing")
                z = zstd.compress(data, LEVEL)
                if cur is None:
                    pid = time.strftime("%Y%m%d%H%M%S") + "-" + os.urandom(4).hex()
                    cur = (open(f"{self.root}/packs/{pid}.pack.tmp", "wb"), pid, {})
                f, pid, idx = cur
                off = f.tell()
                f.write(z)
                idx[s] = [off, len(z), len(data)]
                new_bytes += len(z)
                if f.tell() >= PACK_TARGET:
                    close()
            # (a group never shares a pack with the next one unless the pack is still small: keeps chunk fetches local)
            if cur is not None and cur[0].tell() >= PACK_TARGET // 4:
                close()
        close()
        log(f"cas: {len(new_packs)} new packs, {new_bytes / 2**20:.1f} MiB compressed")
        return new_packs, new_bytes

    def write_snapshot(self, snap, files, links=None, dirs=None, absent=None):
        """files {canonical path: [sha1, size, mode, mtime_ns]} (every sha1 stored) -> snap/<snap>.json.zst + READY"""
        objects = {}
        for p, (s, *_rest) in files.items():
            w = self.where(s)
            if w is None:
                raise RuntimeError(f"cas: object of {p} not stored")
            objects[s] = w
        d = {"v": 1, "snap": snap, "t": time.strftime("%F %T"), "files": files, "links": links or {},
             "dirs": sorted(dirs or []), "absent": sorted(absent or []), "objects": objects}
        write_json_zst(f"{self.root}/snap/{snap}.json.zst", d)
        with open(f"{self.root}/snap/{snap}.READY", "w") as f:
            f.write(hashlib.sha256(open(f"{self.root}/snap/{snap}.json.zst", "rb").read()).hexdigest() + "\n")
        return f"{self.root}/snap/{snap}.json.zst"


# --------------------------------------------------------------------------------------------------- client
class Seeds:
    """HTTP seeds (the main host, the mirror host; LAN or wgbuild addresses). Health = a real data read, never a handshake (the
    11-26 the mirror host lesson: handshakes worked, data didn't). Per-seed throughput is measured and reported."""

    def __init__(self, urls, timeout=20, token=None):
        self.urls = list(urls)
        self.timeout = timeout
        self.token = token
        self.stats = {u: {"ok": None, "bytes": 0, "s": 0.0, "errors": 0} for u in self.urls}
        self.lock = threading.Lock()

    def _req(self, url, rng=None, timeout=None):
        r = urllib.request.Request(url)
        if rng:
            r.add_header("Range", f"bytes={rng[0]}-{rng[1]}")
        if self.token:
            r.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(r, timeout=timeout or self.timeout) as resp:
            return resp.read()

    def probe(self, probe_path=None, min_mbps=10.0):
        """GET /health + a 1 MiB range read of probe_path (a pack) with a 5 s timeout -> healthy seeds, fastest first"""
        good = []
        for u in self.urls:
            t = time.time()
            try:
                h = json.loads(self._req(f"{u}/health", timeout=5))
                if not h.get("ok"):
                    raise RuntimeError("not ok")
                n = 0
                if probe_path:
                    n = len(self._req(f"{u}/{probe_path}", rng=(0, (1 << 20) - 1), timeout=5))
                dt = max(time.time() - t, 1e-3)
                mbps = n / dt / 1e6
                self.stats[u].update(ok=True, probe_mbps=round(mbps, 1))
                if not probe_path or n == 0 or mbps >= min_mbps or dt < 0.2:
                    good.append((dt, u))
                else:
                    self.stats[u]["ok"] = False
            except (OSError, ValueError, RuntimeError, urllib.error.URLError) as e:
                self.stats[u].update(ok=False, error=repr(e)[:200])
        self.urls = [u for _dt, u in sorted(good)] or self.urls
        return [u for _dt, u in sorted(good)]

    def get(self, path, rng=None):
        last = None
        for u in list(self.urls):
            t = time.time()
            try:
                b = self._req(f"{u}/{path}", rng=rng)
                with self.lock:
                    st = self.stats[u]
                    st["bytes"] += len(b)
                    st["s"] += time.time() - t
                return b
            except (OSError, urllib.error.URLError) as e:
                last = e
                with self.lock:
                    self.stats[u]["errors"] += 1
        raise RuntimeError(f"cas: {path} from every seed failed: {last!r}")


class Snapshot:
    def __init__(self, d):
        self.d = d
        self.files, self.objects = d["files"], d["objects"]

    @classmethod
    def load(cls, seeds, snap):
        return cls(read_json_zst(seeds.get(f"snap/{snap}.json.zst")))


def fetch_objects(seeds, snapshot, sha1s, put, parallel=6, max_gap=1 << 20):
    """fetch the objects sha1s (from their packs, coalescing near ranges of one pack into one range GET), verify each,
    call put(sha1, raw bytes). -> bytes transferred"""
    by_pack = {}
    for s in set(sha1s):
        pid, off, ln, raw = snapshot.objects[s]
        by_pack.setdefault(pid, []).append((off, ln, raw, s))
    jobs = []
    for pid, objs in by_pack.items():
        objs.sort()
        run = [objs[0]]
        for o in objs[1:]:
            if o[0] - (run[-1][0] + run[-1][1]) <= max_gap and (o[0] + o[1] - run[0][0]) <= (64 << 20):
                run.append(o)
            else:
                jobs.append((pid, run))
                run = [o]
        jobs.append((pid, run))
    total = [0]
    lock = threading.Lock()

    def one(job):
        pid, run = job
        a, b = run[0][0], run[-1][0] + run[-1][1] - 1
        blob = seeds.get(f"packs/{pid}.pack", rng=(a, b))
        for off, ln, raw, s in run:
            data = zstd.decompress(blob[off - a:off - a + ln])
            if len(data) != raw or sha1_bytes(data) != s:
                raise RuntimeError(f"cas: object {s} from pack {pid} failed verification")
            put(s, data)
        with lock:
            total[0] += len(blob)
    with ThreadPoolExecutor(parallel) as ex:
        for _ in ex.map(one, jobs):
            pass
    return total[0]
