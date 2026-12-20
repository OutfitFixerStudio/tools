"""Queue / lease service (design sections 2 + 3b): SQLite + stdlib HTTP, runs on the main host only while a build runs.

  Coord(dbpath, datadir)            the state (resumes from SQLite after a restart)
  serve(coord, binds, token)        HTTP API for workers (bind 10.46.0.1:8481 + LAN / 127.0.0.1)

Worker API (JSON; every request needs "Authorization: Bearer <token>"; a lease is bound to the claimer's source IP):
  POST /claim      {node, klass, ram_gb, cpus, cached: [pack ids]}
                   -> 200 {build, chunk, attempt, kind, snap, seeds, spec_sha256, lease_s} | 204 nothing now | 410 done
  GET  /spec/<build>/<chunk>                                     the chunk spec (pickle bytes, sha256 in the claim)
  POST /heartbeat  {build, chunk, attempt}                       extends the lease (lease_s, default 180 s)
  PUT  /result/<build>/<chunk>/<attempt>   body = result archive, header X-Sha256: its sha256
  POST /fail       {build, chunk, attempt, error}
  POST /seedreport {seed, ok, mbps, bytes, s}                    per-seed health / throughput from the workers
  GET  /status
Chunk kinds: "main" (the plan), "dup" (end-game duplicate of a slow chunk: first result wins, the other is compared),
"verify" (the 3 % sample, re-run on a node of ANOTHER class, compared byte-for-byte via the result indexes).
The build side (dist.run) reads results with take_results() and answers accept(...) / reject(...).
"""
import hashlib
import json
import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LEASE_S = int(os.environ.get("HM3_LEASE_S", "180"))
MEM_GB = {"S": 3.5, "M": 6.0, "L": 10.0}

SCHEMA = """
create table if not exists builds (build text primary key, snap text, seeds text, created real, state text);
create table if not exists tasks (build text, chunk text, kind text, attempt int, state text, eh real, mem text,
    packs text, spec_sha256 text, node text, klass text, ip text, lease_until real, started real, finished real,
    exclude_klass text, result text, result_sha256 text, error text, primary key (build, chunk, attempt));
create table if not exists seeds (seed text primary key, ok int, mbps real, bytes int, s real, reports int, t real);
create table if not exists nodes (node text primary key, klass text, ip text, ram_gb real, cpus int, last real,
    done int default 0, eh real default 0);
"""


class Coord:
    def __init__(self, dbpath, datadir):
        self.datadir = datadir
        os.makedirs(f"{datadir}/spec", exist_ok=True)
        os.makedirs(f"{datadir}/results", exist_ok=True)
        self.db = sqlite3.connect(dbpath, check_same_thread=False, isolation_level=None)
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.min_seed_mbps = float(os.environ.get("HM3_SEED_MIN_MBPS", "10"))

    # ---------------------------------------------------------------- build side
    def new_build(self, build, snap, seeds, chunks):
        """chunks: [{chunk, eh, mem, packs: [pid], spec: bytes}] (the 3 % verify sample is the build side's: add_verify)"""
        with self.lock:
            self.db.execute("insert or replace into builds values (?,?,?,?,?)",
                            (build, snap, json.dumps(seeds), time.time(), "open"))
            for c in chunks:
                p = f"{self.datadir}/spec/{build}.{c['chunk']}.pkl"
                with open(p + ".tmp", "wb") as f:
                    f.write(c["spec"])
                os.replace(p + ".tmp", p)
                self.db.execute("insert or replace into tasks (build, chunk, kind, attempt, state, eh, mem, packs, "
                                "spec_sha256, exclude_klass) values (?,?,?,?,?,?,?,?,?,?)",
                                (build, c["chunk"], "main", 1, "todo", c["eh"], c.get("mem", "S"),
                                 json.dumps(c.get("packs", [])), hashlib.sha256(c["spec"]).hexdigest(), None))
            self.cv.notify_all()

    def close_build(self, build):
        with self.lock:
            self.db.execute("update builds set state='closed' where build=?", (build,))
            self.db.execute("update tasks set state='cancelled' where build=? and state in ('todo','leased')", (build,))

    def cancel(self, build, chunk):
        """the build side took a chunk back (built locally): no worker gets it any more"""
        with self.lock:
            self.db.execute("update tasks set state='cancelled' where build=? and chunk=? and state in ('todo','leased')",
                            (build, chunk))

    def mark_taken(self, build, chunk, attempt):
        with self.lock:
            self.db.execute("update tasks set state='taken', finished=? where build=? and chunk=? and attempt=?",
                            (time.time(), build, chunk, attempt))
            self.cv.notify_all()

    def take_results(self, build):
        """-> [(chunk, attempt, kind, node, klass, result path)] finished since the last call (state done -> taken)"""
        with self.lock:
            rows = self.db.execute("select chunk, attempt, kind, node, klass, result from tasks where build=? and "
                                   "state='done'", (build,)).fetchall()
            for r in rows:
                self.db.execute("update tasks set state='taken' where build=? and chunk=? and attempt=?",
                                (build, r[0], r[1]))
            return rows

    def add_verify(self, build, chunk, done_klass):
        """the 3 % sample: the same chunk again on a node of another class"""
        with self.lock:
            a = self.db.execute("select max(attempt) from tasks where build=? and chunk=?", (build, chunk)).fetchone()[0]
            r = self.db.execute("select eh, mem, packs, spec_sha256 from tasks where build=? and chunk=? and attempt=1",
                                (build, chunk)).fetchone()
            self.db.execute("insert into tasks (build, chunk, kind, attempt, state, eh, mem, packs, spec_sha256, "
                            "exclude_klass) values (?,?,?,?,?,?,?,?,?,?)",
                            (build, chunk, "verify", a + 1, "todo", r[0], r[1], r[2], r[3], done_klass))
            self.cv.notify_all()

    def counts(self, build):
        with self.lock:
            return dict(self.db.execute("select state, count(*) from tasks where build=? group by state",
                                        (build,)).fetchall())

    def wait(self, timeout):
        with self.cv:
            self.cv.wait(timeout)

    # ---------------------------------------------------------------- worker side
    def _expire(self, now):
        rows = self.db.execute("select build, chunk, attempt, kind, node from tasks where state='leased' and "
                               "lease_until < ?", (now,)).fetchall()
        for b, c, a, kind, node in rows:
            self.db.execute("update tasks set state='expired' where build=? and chunk=? and attempt=?", (b, c, a))
            if kind in ("main", "verify") and not self.db.execute(
                    "select 1 from tasks where build=? and chunk=? and kind=? and state in ('todo','leased','done',"
                    "'taken')", (b, c, kind)).fetchone():
                mx = self.db.execute("select max(attempt) from tasks where build=? and chunk=?", (b, c)).fetchone()[0]
                self.db.execute("insert into tasks (build, chunk, kind, attempt, state, eh, mem, packs, spec_sha256, "
                                "exclude_klass) select build, chunk, kind, ?, 'todo', eh, mem, packs, spec_sha256, "
                                "exclude_klass from tasks where build=? and chunk=? and attempt=?", (mx + 1, b, c, a))

    def claim(self, node, klass, ip, ram_gb=16, cpus=4, cached=(), lease_s=None):
        now = time.time()
        with self.lock:
            self._expire(now)
            self.db.execute("insert or replace into nodes (node, klass, ip, ram_gb, cpus, last, done, eh) values "
                            "(?,?,?,?,?,?, coalesce((select done from nodes where node=?),0), "
                            "coalesce((select eh from nodes where node=?),0))",
                            (node, klass, ip, ram_gb, cpus, now, node, node))
            b = self.db.execute("select build, snap, seeds from builds where state='open' order by created desc"
                                ).fetchone()
            if not b:
                return 410, None
            build, snap, seeds = b
            cached = set(cached or ())
            best, best_score = None, None
            for row in self.db.execute("select chunk, kind, attempt, eh, mem, packs, spec_sha256, exclude_klass from "
                                       "tasks where build=? and state='todo'", (build,)).fetchall():
                chunk, kind, attempt, eh, mem, packs, sha, excl = row
                if kind == "verify" and excl == klass:
                    continue
                fits = MEM_GB.get(mem, 3.5) * 1.15 <= max(ram_gb - 2, 1)
                hit = len(cached & set(json.loads(packs)))
                score = (1 if fits else 0, 1 if kind != "verify" else 0, hit, eh)
                if best_score is None or score > best_score:
                    best, best_score = row, score
            if best is None:
                dup = self._endgame(build, node, klass, now)
                if dup is None:
                    left = self.db.execute("select count(*) from tasks where build=? and state in ('todo','leased')",
                                           (build,)).fetchone()[0]
                    return (204 if left else 410), None
                best = dup
            chunk, kind, attempt = best[0], best[1], best[2]
            self.db.execute("update tasks set state='leased', node=?, klass=?, ip=?, lease_until=?, started=? where "
                            "build=? and chunk=? and attempt=?", (node, klass, ip, now + (lease_s or LEASE_S), now,
                                                                   build, chunk, attempt))
            return 200, {"build": build, "chunk": chunk, "attempt": attempt, "kind": kind, "snap": snap,
                         "seeds": self._seed_order(json.loads(seeds)), "spec_sha256": best[6], "lease_s": LEASE_S}

    def _endgame(self, build, node, klass, now):
        """nothing left to claim: duplicate the longest-running leased main chunk of ANOTHER node (once)"""
        rows = self.db.execute("select chunk, attempt, eh, mem, packs, spec_sha256, started, node from tasks where "
                               "build=? and state='leased' and kind='main' order by started", (build,)).fetchall()
        for chunk, attempt, eh, mem, packs, sha, started, owner in rows:
            if owner == node or now - started < 60:
                continue
            if self.db.execute("select 1 from tasks where build=? and chunk=? and kind='dup'", (build, chunk)).fetchone():
                continue
            mx = self.db.execute("select max(attempt) from tasks where build=? and chunk=?", (build, chunk)).fetchone()[0]
            self.db.execute("insert into tasks (build, chunk, kind, attempt, state, eh, mem, packs, spec_sha256) values "
                            "(?,?,?,?,?,?,?,?,?)", (build, chunk, "dup", mx + 1, "todo", eh, mem, packs, sha))
            return (chunk, "dup", mx + 1, eh, mem, packs, sha, None)
        return None

    def _seed_order(self, seeds):
        """healthy seeds first (worker reports), slow / failing ones last (still listed: the worker probes itself)"""
        st = {s: (ok, mbps) for s, ok, mbps in self.db.execute("select seed, ok, mbps from seeds").fetchall()}

        def k(s):
            ok, mbps = st.get(s, (1, None))
            bad = ok == 0 or (mbps is not None and mbps < self.min_seed_mbps)
            return (1 if bad else 0, -(mbps or 0))
        return sorted(seeds, key=k)

    def _lease_ok(self, build, chunk, attempt, ip):
        r = self.db.execute("select state, ip from tasks where build=? and chunk=? and attempt=?",
                            (build, chunk, attempt)).fetchone()
        return r is not None and r[0] == "leased" and r[1] == ip

    def heartbeat(self, build, chunk, attempt, ip):
        with self.lock:
            if not self._lease_ok(build, chunk, attempt, ip):
                return 409
            self.db.execute("update tasks set lease_until=? where build=? and chunk=? and attempt=?",
                            (time.time() + LEASE_S, build, chunk, attempt))
            return 200

    def result(self, build, chunk, attempt, ip, body, sha):
        with self.lock:
            if not self._lease_ok(build, chunk, attempt, ip):
                return 409
        if hashlib.sha256(body).hexdigest() != sha:
            return 400
        p = f"{self.datadir}/results/{build}.{chunk}.{attempt}.tar.zst"
        with open(p + ".tmp", "wb") as f:
            f.write(body)
        os.replace(p + ".tmp", p)
        with self.lock:
            r = self.db.execute("select node, eh from tasks where build=? and chunk=? and attempt=?",
                                (build, chunk, attempt)).fetchone()
            self.db.execute("update tasks set state='done', finished=?, result=?, result_sha256=? where build=? and "
                            "chunk=? and attempt=?", (time.time(), p, sha, build, chunk, attempt))
            self.db.execute("update nodes set done=done+1, eh=eh+? where node=?", (r[1] or 0, r[0]))
            self.cv.notify_all()
        return 200

    def fail(self, build, chunk, attempt, ip, error):
        with self.lock:
            if not self._lease_ok(build, chunk, attempt, ip):
                return 409
            self.db.execute("update tasks set state='failed', finished=?, error=? where build=? and chunk=? and "
                            "attempt=?", (time.time(), str(error)[:2000], build, chunk, attempt))
            self.cv.notify_all()
            return 200

    def seedreport(self, seed, ok, mbps, nbytes, s):
        with self.lock:
            self.db.execute("insert into seeds values (?,?,?,?,?,1,?) on conflict(seed) do update set ok=excluded.ok, "
                            "mbps=coalesce(excluded.mbps, mbps), bytes=bytes+excluded.bytes, s=s+excluded.s, "
                            "reports=reports+1, t=excluded.t", (seed, 1 if ok else 0, mbps, nbytes or 0, s or 0,
                                                                time.time()))

    def status(self):
        with self.lock:
            return {"builds": [dict(zip(("build", "snap", "state"), r)) for r in
                               self.db.execute("select build, snap, state from builds order by created desc limit 3")],
                    "tasks": dict(self.db.execute("select state, count(*) from tasks group by state").fetchall()),
                    "nodes": [dict(zip(("node", "klass", "done", "eh", "last"), r)) for r in
                              self.db.execute("select node, klass, done, eh, last from nodes")],
                    "seeds": [dict(zip(("seed", "ok", "mbps", "bytes", "s"), r)) for r in
                              self.db.execute("select seed, ok, mbps, bytes, s from seeds")]}

    def spec_path(self, build, chunk):
        return f"{self.datadir}/spec/{build}.{chunk}.pkl"


def make_handler(coord, token):
    class H(BaseHTTPRequestHandler):
        server_version = "hm3-coord/1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *a):
            if os.environ.get("HM3_COORD_LOG") == "1":
                super().log_message(fmt, *a)

        def _reply(self, code, obj=None, raw=None):
            b = raw if raw is not None else (json.dumps(obj).encode() if obj is not None else b"")
            self.send_response(code)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Content-Type", "application/octet-stream" if raw is not None else "application/json")
            self.end_headers()
            if b:
                self.wfile.write(b)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def _ok(self):
            if token and self.headers.get("Authorization") != f"Bearer {token}":
                self._body()
                self._reply(403, {"error": "token"})
                return False
            return True

        def do_GET(self):
            if not self._ok():
                return
            p = self.path.strip("/").split("/")
            if p == ["status"]:
                return self._reply(200, coord.status())
            if len(p) == 3 and p[0] == "spec":
                try:
                    return self._reply(200, raw=open(coord.spec_path(p[1], p[2]), "rb").read())
                except OSError:
                    return self._reply(404, {"error": "no spec"})
            self._reply(404, {"error": "?"})

        def do_POST(self):
            if not self._ok():
                return
            ip = self.client_address[0]
            try:
                d = json.loads(self._body() or b"{}")
            except ValueError:
                return self._reply(400, {"error": "json"})
            p = self.path.strip("/")
            if p == "claim":
                code, obj = coord.claim(d.get("node", ip), d.get("klass", "?"), ip, float(d.get("ram_gb", 16)),
                                        int(d.get("cpus", 4)), d.get("cached") or ())
                return self._reply(code, obj)
            if p == "heartbeat":
                return self._reply(coord.heartbeat(d["build"], d["chunk"], int(d["attempt"]), ip), {})
            if p == "fail":
                return self._reply(coord.fail(d["build"], d["chunk"], int(d["attempt"]), ip, d.get("error")), {})
            if p == "seedreport":
                coord.seedreport(d["seed"], d.get("ok"), d.get("mbps"), d.get("bytes"), d.get("s"))
                return self._reply(200, {})
            self._reply(404, {"error": "?"})

        def do_PUT(self):
            if not self._ok():
                return
            p = self.path.strip("/").split("/")
            body = self._body()
            if len(p) == 4 and p[0] == "result":
                code = coord.result(p[1], p[2], int(p[3]), self.client_address[0], body, self.headers.get("X-Sha256", ""))
                return self._reply(code, {})
            self._reply(404, {"error": "?"})
    return H


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


def serve(coord, binds, token=None):
    servers = []
    h = make_handler(coord, token)
    for b in binds:
        host, port = b.rsplit(":", 1)
        try:
            s = _Server((host, int(port)), h)
        except OSError as e:   # (wgbuild down: the LAN / loopback binds still serve local + LAN workers)
            print(f"coord: {b} not bindable ({e.strerror}); skipped", flush=True)
            continue
        threading.Thread(target=s.serve_forever, daemon=True).start()
        servers.append(s)
    return servers
