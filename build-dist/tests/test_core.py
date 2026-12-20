"""Unit tests without containers or build code: pack store + seed (Range, auth, READY gate) + fetch + coordinator
(claim, lease bound to IP, expiry re-queue, end-game dup, verify on another class, results).

  python3 -I tests/test_core.py [TMPDIR]
"""
import hashlib
import json
import os
import random
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dist"))
import cas  # noqa: E402
import coord as C  # noqa: E402
import seed  # noqa: E402


def http(method, url, obj=None, raw=None, token="t0k", headers=None):
    data = raw if raw is not None else (json.dumps(obj).encode() if obj is not None else None)
    r = urllib.request.Request(url, data=data, method=method)
    r.add_header("Authorization", f"Bearer {token}")
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def main():
    base = tempfile.mkdtemp(dir=sys.argv[1] if len(sys.argv) > 1 else None)
    src = f"{base}/src"
    os.makedirs(src)
    rnd = random.Random(1)
    files = {}
    for i in range(60):
        p = f"{src}/f{i:03d}.bin"
        b = bytes(rnd.getrandbits(8) for _ in range(rnd.randint(0, 200000))) if i % 3 else b"x" * rnd.randint(0, 300000)
        open(p, "wb").write(b)
        st = os.stat(p)
        files[p] = [cas.sha1_file(p), st.st_size, st.st_mode, st.st_mtime_ns]
    open(f"{src}/dup.bin", "wb").write(open(f"{src}/f001.bin", "rb").read())   # same content twice: one object
    files[f"{src}/dup.bin"] = [cas.sha1_file(f"{src}/dup.bin"), 0, 0o100644, 0]
    cas.PACK_TARGET = 1 << 20
    st = cas.Store(f"{base}/store")
    ps = sorted(files)
    st.add_groups([[(p, files[p][0]) for p in ps[:20]], [(p, files[p][0]) for p in ps[20:]]], cas.RootMap())
    st.write_snapshot("s1", files, links={f"{src}/ln": "f000.bin"}, dirs=[src], absent=[f"{src}/gone"])
    npk = len([f for f in os.listdir(f"{base}/store/packs") if f.endswith(".pack")])
    assert npk >= 3, npk
    # second publish of the same content adds nothing
    newp, nb = st.add_groups([[(p, files[p][0]) for p in ps]], cas.RootMap())
    assert not newp and nb == 0
    # seed: auth, health, READY gate, ranges
    seed.serve(f"{base}/store", ["127.0.0.1:18580"], token="t0k", name="t")
    time.sleep(0.3)
    assert http("GET", "http://127.0.0.1:18580/health", token="bad")[0] == 403
    code, b = http("GET", "http://127.0.0.1:18580/health")
    assert code == 200 and json.loads(b)["snaps"] == ["s1"], b
    assert http("GET", "http://127.0.0.1:18580/../etc/passwd")[0] == 404
    os.rename(f"{base}/store/snap/s1.READY", f"{base}/store/snap/s1.READY.x")
    assert http("GET", "http://127.0.0.1:18580/snap/s1.json.zst")[0] == 404   # not READY -> not served
    os.rename(f"{base}/store/snap/s1.READY.x", f"{base}/store/snap/s1.READY")
    pk = sorted(f for f in os.listdir(f"{base}/store/packs") if f.endswith(".pack"))[0]
    whole = open(f"{base}/store/packs/{pk}", "rb").read()
    code, part = http("GET", f"http://127.0.0.1:18580/packs/{pk}", headers={"Range": "bytes=10-99"})
    assert code == 206 and part == whole[10:100]
    code, part = http("GET", f"http://127.0.0.1:18580/packs/{pk}", headers={"Range": "bytes=-5"})
    assert code == 206 and part == whole[-5:]
    # client: dead seed first, then the live one; every object verified
    seeds = cas.Seeds(["http://127.0.0.1:18599", "http://127.0.0.1:18580"], token="t0k")
    good = seeds.probe(f"packs/{pk}")
    assert good == ["http://127.0.0.1:18580"], seeds.stats
    snap = cas.Snapshot.load(seeds, "s1")
    got = {}
    nbytes = cas.fetch_objects(seeds, snap, [v[0] for v in files.values()], lambda s, d: got.__setitem__(s, d))
    for p, v in files.items():
        assert hashlib.sha1(got[v[0]]).hexdigest() == v[0]
        assert got[v[0]] == open(p, "rb").read()
    print(f"cas/seed ok: {npk} packs, {len(got)} objects, {nbytes} bytes fetched")
    # coordinator
    co = C.Coord(f"{base}/coord.sqlite", f"{base}/coord")
    C.LEASE_S = 2
    co.new_build("b1", "s1", ["http://x"], [{"chunk": f"c{i}", "eh": 10 - i, "mem": "S", "packs": [], "spec": b"spec%d" % i}
                                            for i in range(3)])
    C.serve(co, ["127.0.0.1:18581"], "t0k")
    time.sleep(0.2)
    u = "http://127.0.0.1:18581"
    code, b = http("POST", f"{u}/claim", {"node": "n1", "klass": "A"})
    t1 = json.loads(b)
    assert code == 200 and t1["chunk"] == "c0", b   # largest first
    code, spec = http("GET", f"{u}/spec/b1/c0")
    assert hashlib.sha256(spec).hexdigest() == t1["spec_sha256"]
    body = b"result-bytes"
    assert http("PUT", f"{u}/result/b1/c0/1", raw=body, headers={"X-Sha256": "bad"})[0] == 400
    assert http("PUT", f"{u}/result/b1/c0/1", raw=body, headers={"X-Sha256": hashlib.sha256(body).hexdigest()})[0] == 200
    assert http("PUT", f"{u}/result/b1/c0/1", raw=body, headers={"X-Sha256": hashlib.sha256(body).hexdigest()})[0] == 409
    rs = co.take_results("b1")
    assert [r[0] for r in rs] == ["c0"]
    co.add_verify("b1", "c0", "A")
    code, b = http("POST", f"{u}/claim", {"node": "n1", "klass": "A"})
    t2 = json.loads(b)
    assert t2["chunk"] == "c1" and t2["kind"] == "main"      # verify never goes to class A
    code, b = http("POST", f"{u}/claim", {"node": "n2", "klass": "B"})
    t3 = json.loads(b)
    assert t3["chunk"] == "c2"                                # main work before verify
    code, b = http("POST", f"{u}/claim", {"node": "n3", "klass": "B"})
    t4 = json.loads(b)
    assert t4["chunk"] == "c0" and t4["kind"] == "verify", b
    # lease expiry -> re-queued with a new attempt; the old lease can no longer post
    time.sleep(2.5)
    code, b = http("POST", f"{u}/claim", {"node": "n4", "klass": "C"})
    t5 = json.loads(b)
    assert t5["attempt"] > 1 and t5["chunk"] in ("c1", "c2", "c0"), b
    assert http("POST", f"{u}/heartbeat", {"build": "b1", "chunk": t2["chunk"], "attempt": t2["attempt"]})[0] == 409
    print("coord ok:", co.status()["tasks"])
    print("ALL OK")


if __name__ == "__main__":
    main()
