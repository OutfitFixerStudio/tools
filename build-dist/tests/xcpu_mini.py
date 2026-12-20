"""Self-contained remote node test (cross-CPU qualification): seed + queue + worker in ONE container, loopback only.

  python3 -I xcpu_mini.py STORE SNAP SPECDIR OUTDIR [--workers N] [--slot I/N]

STORE: a copy of the pack store (packs/ + snap/<SNAP>.*); SPECDIR: chunk specs (<build>.<chunk>.pkl, as dist.run
wrote them). Starts seed.py on 127.0.0.1:18480 and the coordinator on 127.0.0.1:18481 (threads), queues every spec,
runs worker.py until the queue is empty. Results: OUTDIR/results/*.tar.zst (merged + look_check-validated on the main host).
Needs no network (docker run --network none) and writes only under OUTDIR and the mounted work trees.
"""
import glob
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, f"{HERE}/dist")
import coord as C  # noqa: E402
import seed  # noqa: E402


def main():
    store, snap, specdir, out = sys.argv[1:5]
    w = sys.argv[sys.argv.index("--workers") + 1] if "--workers" in sys.argv else "2"
    os.makedirs(out, exist_ok=True)
    tok = os.urandom(12).hex()
    seed.serve(store, ["127.0.0.1:18480"], token=tok, name="xcpu")
    co = C.Coord(f"{out}/coord.sqlite", out)
    specs = []
    si, sn = (int(x) for x in sys.argv[sys.argv.index("--slot") + 1].split("/")) if "--slot" in sys.argv else (0, 1)
    for j, p in enumerate(sorted(glob.glob(f"{specdir}/*.pkl"))):
        if j % sn != si:
            continue   # (slot I of N runners takes every N-th chunk)
        chunk = os.path.basename(p).rsplit(".", 2)[-2]
        specs.append({"chunk": chunk, "eh": os.path.getsize(p), "mem": "S", "spec": open(p, "rb").read()})
    co.new_build("xcpu", snap, ["http://127.0.0.1:18480"], specs)
    C.serve(co, ["127.0.0.1:18481"], tok)
    time.sleep(0.5)
    t = time.time()
    rc = subprocess.run([sys.executable, "-I", f"{HERE}/dist/worker.py", "--coord", "http://127.0.0.1:18481", "--node",
                         "xcpu", "--workers", w, "--idle-exit", "30"], env=dict(os.environ, HM3_DIST_TOKEN=tok)).returncode
    print(f"xcpu: worker rc {rc} in {time.time() - t:.0f} s; tasks {co.counts('xcpu')}", flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
