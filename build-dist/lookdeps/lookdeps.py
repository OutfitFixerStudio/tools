"""Incremental class-look builds (incr-1219, PLAN arch-1219 Phase A: A1 look manifests + A3 content-keyed variant caches).

A1  Per-look dependency manifest. A class look is built in a CLEAN worker process (forked from a forkserver that only
    imported the tool modules: every module-level data cache starts empty, so the job really opens every file it uses;
    the parts library bodies are the one warm cache and note their files on every use, see note()). While the look
    job runs, every file it opens, stats or lists is recorded (sys.addaudithook "open" / "os.listdir" / "os.scandir" /
    "glob.glob" + a recording os.stat), plus the .py files of the tool modules it ran and the env switches those
    modules read. <lid>.deps.json next to the look's outputs holds {path: content signature} of all of it, the look's
    deal key (pieces, colours, shape, layering, ...) and the signatures of its outputs (merged PRIM, report json,
    parts json, part PRIMs). The next build skips the look entirely (no job, no merge, no parts) when the deal key, every
    dependency and every output still match. A subprocess started inside a look job makes its manifest "untracked"
    (never skipped).
A3  Variant caches keyed by content (fresh() / computing()): <variant>.dep.json holds the content signatures of the
    variant's inputs (the function's own srcs + every file read while it was computed) and a parameter key. A variant
    is reused when all of them still match, whatever the mtimes say: a rebuilt piece with identical bytes, a snapshot
    copy or a touch no longer cascade. A variant written before this change (no .dep.json) is adopted once by the old
    rule (exists, mtime >= its srcs' mtimes). write_same(): a variant rebuilt with identical bytes keeps its file.

Content signatures: "f:<sha1>" (file), "d" (folder), "-" (missing), "l:<sha1 of the sorted names>" (a listed folder),
"g:<sha1 of the sorted matches>" (a glob). sha1s are cached in <LOOKDEPS_DIR>/sigs.sqlite by (path, size, mtime_ns,
inode), so an unchanged library is checked by stat alone.

env: LOOK_INCR=0      off (default on when INCR=1): every look job runs, as before
     LOOKDEPS_DIR     cache root (default $INCR_DIR/lookdeps, INCR_DIR default /srv/incremental/cache)
     LOOKDEPS_AUDIT=1 A3: report variant reads that are neither in the function's srcs nor recorded (debug)
"""
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading

H = os.path.expanduser("~/project")
INCR_DIR = os.environ.get("INCR_DIR", "/srv/incremental/cache")
DIR = os.environ.get("LOOKDEPS_DIR") or os.path.join(INCR_DIR, "lookdeps")
VERSION = 1
# never recorded: system / interpreter files, temp files, the memo stores (content keyed themselves)
IGNORE_PREFIX = ("/usr/", "/proc/", "/sys/", "/dev/", "/etc/", "/run/", "/tmp/", "/var/", "/opt/", "/srv/work/tmp/",
                 INCR_DIR.rstrip("/") + "/", DIR.rstrip("/") + "/")
IGNORE_SUFFIX = (".pyc", ".so", ".tmp")
IGNORE_RX = re.compile(r"(/site-packages/|/__pycache__/|\.tmp\d+|\.tmp-|/tmp\d+\.PRIM$)")
# code: .py files of loaded modules under these roots are dependencies of every look recorded in the process
CODE_ROOTS = (os.path.realpath(H) + "/", H + "/", "/srv/work/", "/srv/data/project/")
CODE_SKIP = re.compile(os.environ.get("LOOKDEPS_CODE_SKIP", r"$^"))   # (driver scripts whose top level is not build code)


def enabled():
    return os.environ.get("INCR") == "1" and os.environ.get("LOOK_INCR", "1") != "0"


def _norm(p):
    if isinstance(p, bytes):
        p = p.decode(errors="replace")
    p = os.fspath(p)
    return os.path.normpath(p if os.path.isabs(p) else os.path.join(os.getcwd(), p))


def _ignored(p):
    return p.startswith(IGNORE_PREFIX) or p.endswith(IGNORE_SUFFIX) or bool(IGNORE_RX.search(p))


# ------------------------------------------------------------------------------------------------ signatures
_lock = threading.Lock()
_SIG = {}            # (path, size, mtime_ns, ino) -> sha1 (this process)
_db = [None, None]   # (pid, connection)
_real_stat = os.stat


def _conn():
    if _db[0] != os.getpid():
        os.makedirs(DIR, exist_ok=True)
        c = sqlite3.connect(os.path.join(DIR, "sigs.sqlite"), timeout=120, isolation_level=None)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("CREATE TABLE IF NOT EXISTS sigs (path TEXT, size INTEGER, mtime INTEGER, ino INTEGER, sha TEXT, "
                  "PRIMARY KEY (path, size, mtime, ino))")
        _db[0], _db[1] = os.getpid(), c
    return _db[1]


def sha_of(path, st=None):
    """sha1 of a file's bytes, cached by (path, size, mtime_ns, inode) in memory and in sigs.sqlite"""
    st = st or _real_stat(path)
    k = (path, st.st_size, st.st_mtime_ns, st.st_ino)
    v = _SIG.get(k)
    if v is not None:
        return v
    try:
        r = _conn().execute("SELECT sha FROM sigs WHERE path=? AND size=? AND mtime=? AND ino=?", k).fetchone()
    except sqlite3.Error:
        r = None
    if r:
        v = r[0]
    else:
        h = hashlib.sha1()
        with open(path, "rb") as f:   # (inside a recorder this read is noted: it is a dependency anyway)
            for b in iter(lambda: f.read(1 << 22), b""):
                h.update(b)
        v = h.hexdigest()
        try:
            _conn().execute("INSERT OR IGNORE INTO sigs VALUES (?,?,?,?,?)", (*k, v))
        except sqlite3.Error:
            pass
    with _lock:
        _SIG[k] = v
    return v


def sig(path):
    """content signature of a path: f:<sha1> | d | -"""
    try:
        st = _real_stat(path)
    except OSError:
        return "-"
    import stat as _st
    if _st.S_ISDIR(st.st_mode):
        return "d"
    return "f:" + sha_of(path, st)


def stat_sig(path):
    """cheap signature (outputs): size:mtime_ns:inode, "-" when missing"""
    try:
        st = _real_stat(path)
    except OSError:
        return "-"
    return f"{st.st_size}:{st.st_mtime_ns}:{st.st_ino}"


def list_sig(path):
    try:
        names = sorted(os.listdir(path))
    except OSError:
        return "-"
    return "l:" + hashlib.sha1("\n".join(names).encode()).hexdigest()


def glob_sig(pattern, recursive=False):
    import glob as _g
    with paused():
        hits = sorted(_g.glob(pattern, recursive=recursive))
    return "g:" + hashlib.sha1("\n".join(hits).encode()).hexdigest()


def current(path, s):
    """the signature of path now, of the same kind as recorded signature s"""
    if s.startswith("l:"):
        return list_sig(path)
    if s.startswith("g:"):
        pat, _, rec = path.partition("\x00")
        return glob_sig(pat, rec == "r")
    return sig(path)


# ------------------------------------------------------------------------------------------------ recording
class Recorder:
    def __init__(self):
        self.read, self.stat, self.listed, self.globs, self.written = set(), set(), set(), set(), set()
        self.extra = {}       # path -> signature noted explicitly (cache hits: their recorded inputs)
        self.untracked = []   # reasons the recording is incomplete (subprocess ...)


_rec = []            # stack of active recorders (innermost last); jobs are single-threaded
_paused = [0]
_hooked = [False]


def _add(kind, p):
    if not _rec or _paused[0]:
        return
    try:
        p = _norm(p)
    except (TypeError, ValueError):
        return
    if _ignored(p):
        return
    for r in _rec:
        getattr(r, kind).add(p)


def _hook(event, args):
    if not _rec or _paused[0]:
        return
    if event == "open":
        if not args or not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        mode, flags = (args[1] if len(args) > 1 else None), (args[2] if len(args) > 2 else 0)
        wr = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
            mode is None and isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
        _add("written" if wr else "read", args[0])
    elif event in ("os.listdir", "os.scandir"):
        if args and isinstance(args[0], (str, bytes, os.PathLike)):
            _add("listed", args[0])
    elif event == "glob.glob":
        if args and isinstance(args[0], str):
            pat = _norm(args[0]) + ("\x00r" if len(args) > 1 and args[1] else "")
            for r in _rec:
                r.globs.add(pat)
    elif event in ("os.rename", "os.replace"):
        if len(args) > 1 and isinstance(args[1], (str, bytes, os.PathLike)):
            _add("written", args[1])
    elif event == "os.remove":
        if args and isinstance(args[0], (str, bytes, os.PathLike)):
            _add("written", args[0])
    elif event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn"):
        for r in _rec:
            r.untracked.append(f"{event} {str(args)[:200]}")


def _stat(path, *a, **kw):
    if _rec and not _paused[0] and isinstance(path, (str, bytes, os.PathLike)) and not kw.get("dir_fd"):
        _add("stat", path)
    return _real_stat(path, *a, **kw)


def _install():
    if not _hooked[0]:
        sys.addaudithook(_hook)
        os.stat = _stat
        _hooked[0] = True


@contextlib.contextmanager
def recording():
    _install()
    r = Recorder()
    _rec.append(r)
    try:
        yield r
    finally:
        i = _rec.index(r)
        for q in _rec[i + 1:]:   # variant recordings fresh() opened that never reached written(): dropped
            for k in [k for k, e in _PENDING.items() if e[2] is q]:
                _PENDING.pop(k, None)
        del _rec[i:]


@contextlib.contextmanager
def paused():
    _paused[0] += 1
    try:
        yield
    finally:
        _paused[0] -= 1


def note(paths):
    """explicit dependencies (a process cache handing out data it loaded earlier, e.g. build_lib.Body.get): the
    files are recorded as read by every active recorder"""
    if not _rec or _paused[0]:
        return
    for p in paths:
        _add("read", p)


def note_sigs(d):
    """recorded signatures of a cache hit's inputs (A3 .dep.json): added as they are (already checked current)"""
    if not _rec or _paused[0]:
        return
    for r in _rec:
        r.extra.update(d)


def deps_of(r, skip=()):
    """{path: signature} of a finished recording (written files and `skip` left out: outputs, not inputs)"""
    out = {}
    wr = r.written | set(skip)
    with paused():
        for p in sorted(r.read | r.stat):
            if p in wr or p in out:
                continue
            out[p] = sig(p)
        for p in sorted(r.listed):
            if p not in wr:
                out[p] = list_sig(p)
        for g in sorted(r.globs):
            pat, _, rec = g.partition("\x00")
            out[g] = glob_sig(pat, rec == "r")
        for p, s in r.extra.items():
            if p not in wr:
                out.setdefault(p, s)
    return out


def stale(deps, limit=None):
    """[(path, recorded, now)] of dependencies whose signature changed (at most `limit`)"""
    bad = []
    with paused():
        for p, s in deps.items():
            now = current(p, s)
            if now != s:
                bad.append((p, s, now))
                if limit and len(bad) >= limit:
                    break
    return bad


# ------------------------------------------------------------------------------------------------ code + env
_ENVRX = re.compile(r"""(?:environ(?:\.get)?\s*[\[(]\s*|getenv\(\s*)["']([A-Za-z_][A-Za-z0-9_]*)["']""")


# env names that steer how a build runs, never what it makes (workers, caches, logging, this module's own switches)
_ENV_CONTROL = re.compile(r"^(CLASS_BUILD_WORKERS|INCR|INCR_DIR|INCR_STATS|INCR_TIMING|INCR_AUDIT|INCR_VERIFY|"
                          r"LOOKPOOL_\w+|LOOKDEPS_\w+|LOOK_INCR\w*|BENCH_WORK|HM3_\w+_CACHE_MAX|PRIM_FAST|PRIM_LAZY|TMPDIR|"
                          r"HM3_WORKER_RSS_GB|ROWCACHE\w*)$")
_CODE_AT_LOAD = {}   # module file -> signature taken when the forkserver preloaded it (the code that runs)


def code_deps():
    """{module .py file: signature} of every loaded tool module (under CODE_ROOTS) and {env name: value} of every
    variable those files read. A module's signature is the one taken at its first code_deps call (lookpool.preload
    calls it in the forkserver right after the imports): a file edited after it was loaded is the edited
    version's signature, so the look stays dirty."""
    files = {}
    for m in list(sys.modules.values()):
        f = getattr(m, "__file__", None)
        if not f or not f.endswith(".py"):
            continue
        f = _norm(f)
        if f.startswith(CODE_ROOTS) and not CODE_SKIP.search(f) and "/site-packages/" not in f:
            if f not in _CODE_AT_LOAD:
                with paused():
                    _CODE_AT_LOAD[f] = sig(f)
            files[f] = _CODE_AT_LOAD[f]
    env = {}
    with paused():
        for f in files:
            try:
                src = open(f, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            for n in _ENVRX.findall(src):
                if not _ENV_CONTROL.match(n):
                    env[n] = os.environ.get(n)
    return files, dict(sorted(env.items()))


# ------------------------------------------------------------------------------------------------ A3 variant caches
def _dep_path(out):
    return out + ".dep.json"


_PENDING = {}   # out -> (srcs signatures at the miss, key, out's stat signature then): written() completes them


def ckey(obj):
    """a cache key with every existing file path in it replaced by that file's content signature (lists made only of
    paths are sorted after): variant names built from it depend on what the inputs ARE, not where they live, so
    seeding / relocating / re-naming an input cache never renames (and recomputes) what is derived from it"""
    with paused():
        return _ckey(obj)


def _ckey(o):
    if isinstance(o, str):
        return sig(o) if o.startswith("/") and os.path.isfile(o) else o
    if isinstance(o, (list, tuple)):
        r = [_ckey(x) for x in o]
        if o and all(isinstance(x, str) and x.startswith("/") for x in o):
            r = sorted(r)
        return r
    if isinstance(o, dict):
        return {k: _ckey(v) for k, v in o.items()}
    return o


# ---- A4 recipes: what a derived file IS (its derivation), independent of its content, for stable resource ids
# A content-named derived file's recipe = md5 of its kind and its key with every input path replaced by that input's
# recipe (recorded here, in process, when the deriving code names it: content_name(..., key=)); a file with a fixed
# name (pieces, piece variants, zones, bodies, other fixed-name variants) is its own recipe (its path under the tree).
_RECIPE = {}       # derived file (normalized) -> recipe
_CNAMED = re.compile(r"variants/[^/]+/[^/]+__(over|cull|head|lover|lcull|conf)_[0-9a-f]{12}\.PRIM$")
RECIPE_FALLBACK = [0]   # content-named inputs whose recipe was unknown here (their content signature stood in)
_ROOTS = None


def _tree_rel(p):
    global _ROOTS
    if _ROOTS is None:
        h = os.path.expanduser("~/project")
        _ROOTS = sorted({os.path.realpath(h) + "/", h + "/", "/srv/work/home/project/"}, key=len, reverse=True)
    r = os.path.realpath(p)
    for root in _ROOTS:
        if r.startswith(root):
            return r[len(root):]
    return r


# fastbuild-1220 (buildnodes-1220 finding): a recipe depended on state nothing keyed - (1) _rkey replaced an input
# path by its recipe only if the file existed or was named in this process (else the raw absolute path stayed in the
# key: machine- and timing-dependent), (2) a content-named input named in ANOTHER process (the deal, another look's
# worker) fell back to its content signature. Now (1) every absolute path under the build tree is replaced, existing
# or not; (2) note_recipe also persists the recipe beside the file (<file>.recipe), read back wherever it is used.
def _recipe_sidecar(p):
    return p + ".recipe"


def recipe(path):
    """the recipe of a library file: recorded (content-named: named in this process, or its .recipe sidecar written
    where it was named), its tree path (fixed name), or - a content-named file named nowhere we know of - "c:" + its
    content signature (counted in RECIPE_FALLBACK)"""
    p = _norm(path)
    r = _RECIPE.get(p)
    if r is not None:
        return r
    if _CNAMED.search(p):
        sc = _recipe_sidecar(p)
        with paused():
            try:
                with open(sc) as f:
                    r = f.read().strip()
            except OSError:
                r = None
            ssig = sig(sc)
        note_sigs({sc: ssig})   # (a dep of the enclosing look / variant / memo, present or absent "-")
        with paused():
            if r and r.startswith("r:"):
                _RECIPE[p] = r
                return r
            RECIPE_FALLBACK[0] += 1
            return "c:" + sig(p)
    return "p:" + _tree_rel(p)


def _in_tree(o):
    r = os.path.realpath(o)
    _tree_rel(o)   # (sets _ROOTS)
    return any(r.startswith(root) for root in _ROOTS)


def _rkey(o):
    if isinstance(o, str):
        return recipe(o) if o.startswith("/") and (_norm(o) in _RECIPE or _in_tree(o)) else o
    if isinstance(o, (list, tuple)):
        r = [_rkey(x) for x in o]
        if o and all(isinstance(x, str) and x.startswith("/") for x in o):
            r = sorted(r)
        return r
    if isinstance(o, dict):
        return {k: _rkey(v) for k, v in o.items()}
    return o


def note_recipe(new, key):
    """record the recipe of derived file `new` named from `key` (paths in it: inputs)"""
    p = _norm(new)
    kind = re.sub(r"_[0-9a-f]{12}\.PRIM$", "", os.path.basename(p))   # (<S>__<kind>)
    with paused():
        _RECIPE[p] = "r:" + hashlib.md5(json.dumps(["r1", _tree_rel(os.path.dirname(p)), kind, _rkey(key)],
                                                    sort_keys=True).encode()).hexdigest()
        sc = _recipe_sidecar(p)
        try:
            with open(sc) as f:
                same = f.read().strip() == _RECIPE[p]
        except OSError:
            same = False
        if not same and os.path.isdir(os.path.dirname(p)):
            tmp = f"{sc}.tmp{os.getpid()}"
            with open(tmp, "w") as f:
                f.write(_RECIPE[p] + "\n")
            os.replace(tmp, sc)
    return p


def content_name(old, new, key=None):
    """`new` (content-named) missing, `old` (its path-named name from before incr-1219) present: hard links under
    the new name (sidecars first, the PRIM last), so the existing cache entry serves it; the caller's freshness check
    then decides exactly as it did for `old`. key (A4): the naming key, its recipe is recorded. -> new"""
    if key is not None:
        note_recipe(new, key)
    if old == new or os.path.exists(new) or not os.path.exists(old):
        return new
    with paused():
        for suf in (".jiggle.json", ".key.json", ".dep.json", ""):
            if os.path.exists(old + suf) and not os.path.exists(new + suf):
                try:
                    os.link(old + suf, new + suf)
                except FileExistsError:
                    pass
                except OSError:   # (another filesystem: a copy)
                    import shutil
                    shutil.copy2(old + suf, new + suf + f".tmp{os.getpid()}")
                    os.replace(new + suf + f".tmp{os.getpid()}", new + suf)
    return new


def written(path):
    """a writer finished `path` (a PRIM / json / npz writer ...): a variant fresh() missed on gets its
    .dep.json with the srcs as they were at the miss (the build's inputs are frozen: the computation used exactly
    those). An identical rebuild that kept the old file counts too (the writer calls this after keeping it)."""
    p = _norm(path)
    e = _PENDING.pop(p, None)
    if e is None:
        return
    deps, key, r = e
    if r in _rec:
        _rec.remove(r)
    if not os.path.exists(p):
        return
    rd = deps_of(r, skip=[p, _dep_path(p), p + ".jiggle.json"])
    rd.update(deps)   # (srcs: as they were at the miss)
    _write_dep(p, rd, key)


def fresh(out, srcs, key=None, legacy=True, legacy_srcs=None):
    """is the cached variant `out` current? True when its .dep.json key matches and every recorded input still has
    its signature (the inputs are then noted for the enclosing look). No .dep.json yet (written before incr-1219):
    the old rule (out exists and is not older than any of srcs) adopts it once, writing a .dep.json of srcs."""
    ok = _fresh(out, srcs, key, legacy, srcs if legacy_srcs is None else legacy_srcs)
    if not ok:   # the caller rebuilds out now: written(out) records these srcs + everything read until then
        with paused():
            srcsig = {_norm(x): sig(_norm(x)) for x in srcs}
        old = _PENDING.pop(_norm(out), None)
        if old is not None and old[2] in _rec:
            _rec.remove(old[2])
        _install()
        r = Recorder()
        _rec.append(r)
        _PENDING[_norm(out)] = (srcsig, json.loads(json.dumps(key, default=str)) if key is not None else None, r)
        while len(_PENDING) > 64:   # misses whose writer never came (an exception, a caller that gave up): forgotten
            _k, e = next(iter(_PENDING.items()))
            _PENDING.pop(_k)
            if e[2] in _rec:
                _rec.remove(e[2])
    return ok


def _fresh(out, srcs, key, legacy, legacy_srcs):
    try:
        st = _real_stat(out)
    except OSError:
        return False
    dp = _dep_path(out)
    try:
        with paused(), open(dp) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = None
    key = json.loads(json.dumps(key, default=str)) if key is not None else None
    if d is not None:
        if d.get("v") != VERSION or d.get("key") != key or d.get("pyenv", envfp()) != envfp():
            return False
        if d.get("out") != stat_sig(out) and d.get("out_sha") != sig(out):   # out replaced by something else
            return False
        if stale(d["deps"], limit=1):
            return False
        note_sigs(d["deps"])
        note([out])
        return True
    if not legacy:
        return False
    try:   # the old rule, over the inputs it looked at (legacy_srcs): the adopted file is what a build without
        # incr-1219 would have used, byte for byte; from then on all of srcs are tracked by content
        if legacy_srcs and st.st_mtime < max(_real_stat(x).st_mtime for x in legacy_srcs):
            return False
    except OSError:
        return False
    with paused():
        deps = {_norm(x): sig(_norm(x)) for x in srcs}
    _write_dep(out, deps, key, adopted=True)
    note_sigs(deps)
    note([out])
    return True


# fastbuild-1220: the runtime the build code runs on. Code keys sign the tool code only (never /usr or site-packages),
# so a pacman -Syu that changed numpy / scipy / python / the BLAS reused every cached look, variant and memo. envfp() =
# python version, numpy / scipy versions + the size / mtime of their core extension modules (a rebuild of the same
# version), numpy's effective CPU dispatch targets, the BLAS / LAPACK / OpenMP libraries the process maps (after importing numpy.linalg, scipy.linalg,
# scipy.sparse, scipy.spatial, so a parent and a worker see the same set), and HM3_IMAGE_DIGEST (a build container's
# image, later). It is part of look_key (every look) and recorded as "pyenv" in variant .dep.json and memo records:
# a different value = a miss. Records written before it (no "pyenv") are taken as made on the current runtime once.
_ENVFP = [None]
_LIBRX = re.compile(r"(blas|lapack|gfortran|quadmath|gomp|omp|mkl|flexiblas)", re.I)


def envfp():
    """computed once per process tree in a clean child of this interpreter (the set of mapped libraries depends on what
    a process imported; a clean child sees the same set from the lookpool parent, the forkserver and every worker) and
    handed down in LOOKDEPS_ENVFP=<interpreter>=<fp> (a child running another interpreter recomputes its own)"""
    if _ENVFP[0] is None:
        exe = os.path.realpath(sys.executable)
        e = os.environ.get("LOOKDEPS_ENVFP", "")
        if e.rpartition("=")[0] == exe:
            _ENVFP[0] = e.rpartition("=")[2]
            return _ENVFP[0]
        import subprocess
        with paused():
            r = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import lookdeps; "
                                "print(lookdeps._envfp_here())", os.path.dirname(os.path.abspath(__file__))],
                               capture_output=True, text=True, env={k: v for k, v in os.environ.items() if k != "LOOKDEPS_ENVFP"})
        fp = r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else "error:" + _envfp_here()
        _ENVFP[0] = fp
        os.environ["LOOKDEPS_ENVFP"] = f"{exe}={fp}"
    return _ENVFP[0]


def _envfp_here():
    if True:
        import importlib
        d = {"python": sys.version, "image": os.environ.get("HM3_IMAGE_DIGEST")}
        mods = {}
        for name in ("numpy", "numpy.linalg", "numpy._core._multiarray_umath", "numpy.linalg._umath_linalg", "scipy",
                     "scipy.linalg", "scipy.linalg._flapack", "scipy.sparse", "scipy.spatial", "scipy.spatial._ckdtree"):
            try:
                m = importlib.import_module(name)
            except ImportError:
                mods[name] = None
                continue
            f = getattr(m, "__file__", None)
            try:
                st = os.stat(f) if f else None
            except OSError:
                st = None
            mods[name] = [getattr(m, "__version__", None), f, st.st_size if st else None, st.st_mtime_ns if st else None]
        d["mods"] = mods
        try:   # the numpy SIMD paths this process really takes (buildnodes-1220: AVX-512 hosts pin to the main host's set via
            # NPY_DISABLE_CPU_FEATURES; a node that forgot the pin gets other keys instead of sharing the main host's)
            from numpy._core._multiarray_umath import __cpu_dispatch__, __cpu_features__
            d["cpu"] = [t for t in __cpu_dispatch__ if __cpu_features__.get(t)]
        except ImportError:
            d["cpu"] = None
        libs = {}
        try:
            with open("/proc/self/maps") as fh:
                for ln in fh:
                    sp = ln.split(None, 5)
                    if len(sp) == 6 and sp[5].startswith("/") and _LIBRX.search(os.path.basename(sp[5])):
                        p = sp[5].strip()
                        if p not in libs:
                            try:
                                st = os.stat(p)
                                libs[p] = [os.path.realpath(p), st.st_size, st.st_mtime_ns]
                            except OSError:
                                libs[p] = None
        except OSError:
            libs = None
        d["libs"] = libs
        return hashlib.sha1(json.dumps(d, sort_keys=True).encode()).hexdigest()[:16]


def _write_dep(out, deps, key, adopted=False):
    d = {"v": VERSION, "key": key, "out": stat_sig(out), "out_sha": sig(out), "deps": deps, "pyenv": envfp()}
    if adopted:
        d["adopted"] = True
    tmp = f"{_dep_path(out)}.tmp{os.getpid()}"
    with paused():
        with open(tmp, "w") as f:
            json.dump(d, f, indent=0)
        os.replace(tmp, _dep_path(out))


# ------------------------------------------------------------------------------------------------ A8c value memos
# A computed value (no file of its own: pair_poke's poke depth, a piece variant's refusal) cached under
# DIR/memo/<ns>/<key sha>.json with what the computation really depended on: every file it read (content signatures,
# like the variant .dep.json) and the code that RAN (the .py files whose functions executed, sys.monitoring
# PY_START, + the env names those files read). The keys they replace (pipeline/incr.py: code_fp of whole tool
# folders + stat signatures of lib/bodies and lib/variants/<pid>) changed with every unrelated code edit and with
# every variant the build itself wrote, so comb1219 had 0 hits in 612 pair_poke lookups (the deal's ~15+ min).
_MON = []          # active monitors (nested memos)


class _Mon:
    """what one memo computation executed: code objects (monitored) and the recorded code of the memos it hit
    (nested memos: their code did not run here but their values are part of this one's)"""
    __slots__ = ("codes", "fn", "mod", "env", "glb")

    def __init__(self):
        self.codes, self.fn, self.mod, self.env, self.glb = set(), {}, {}, {}, {}
_MON_ID = [None]


def _mon_start():
    m = getattr(sys, "monitoring", None)
    if m is None:
        return None
    if _MON_ID[0] is None:
        for tid in (4, 3):
            try:
                m.use_tool_id(tid, "lookdeps")
            except ValueError:
                continue
            _MON_ID[0] = tid

            def _cb(code, _off):
                for st in _MON:
                    st.codes.add(code)
                return m.DISABLE
            m.register_callback(tid, m.events.PY_START, _cb)
            break
        else:
            return None
    st = _Mon()
    _MON.append(st)
    m.restart_events()   # (code that ran before was DISABLEd: it must report again for this memo)
    m.set_events(_MON_ID[0], m.events.PY_START)
    return st


def _mon_stop(st):
    if st is None:
        return
    _MON.remove(st)
    if not _MON:
        sys.monitoring.set_events(_MON_ID[0], 0)


# ---- per-function code signatures (stage 3): a memo depends on the functions that RAN, not on whole files
_CSIG = {}      # code object -> signature (per process)
_MODIDX = {}    # module file -> (module, {code key: code}, {id(code): key})


def _crepr(c):
    """repr of a code constant, stable across processes (frozensets sorted: string hashes are randomized)"""
    if isinstance(c, frozenset):
        return "frozenset(" + repr(sorted(_crepr(x) for x in c)) + ")"
    if isinstance(c, tuple):
        return "(" + ",".join(_crepr(x) for x in c) + ",)"
    return repr(c)


def _body(code):
    """the code object's behaviour without line numbers / positions: bytecode, exception table, constants (nested
    code by its own body), names, argument shape, flags"""
    cs = []
    for c in code.co_consts:
        cs.append(("<code>", _body_sig(c)) if hasattr(c, "co_code") else _crepr(c))
    return repr((code.co_qualname, code.co_code, code.co_exceptiontable, tuple(cs), code.co_names, code.co_varnames,
                 code.co_freevars, code.co_cellvars, code.co_flags, code.co_argcount, code.co_posonlyargcount,
                 code.co_kwonlyargcount))


def _body_sig(code):
    s_ = _CSIG.get(code)
    if s_ is None:
        s_ = _CSIG[code] = hashlib.sha1(_body(code).encode("utf-8", "surrogatepass")).hexdigest()
    return s_


def _module_of(f):
    for m in list(sys.modules.values()):
        mf = getattr(m, "__file__", None)
        if mf and _norm(mf) == f:
            return m
    return None


def _walk_codes(m):
    """{"<qualname>#<n>": code} of every code object reachable from module m (functions, methods, nested functions,
    lambdas in their parents' constants); n numbers equal qualnames in definition order"""
    seen, out, cnt = set(), {}, {}

    def add(c):
        if id(c) in seen:
            return
        seen.add(id(c))
        n = cnt.get(c.co_qualname, 0)
        cnt[c.co_qualname] = n + 1
        out[f"{c.co_qualname}#{n}"] = c
        for k in c.co_consts:
            if hasattr(k, "co_code"):
                add(k)

    def obj(o, depth=0):
        f = getattr(o, "__func__", o)
        f = getattr(f, "__wrapped__", f)   # (functools wrappers: lru_cache ...)
        c = getattr(f, "__code__", None)
        if c is not None and _norm(c.co_filename) == _norm(m.__file__):
            add(c)
        elif isinstance(o, type) and depth < 3 and o.__module__ == m.__name__:
            for v in list(vars(o).values()):
                obj(v, depth + 1)
        elif isinstance(o, (property,)):
            for g in (o.fget, o.fset, o.fdel):
                if g is not None:
                    obj(g, depth)
    for v in list(vars(m).values()):
        obj(v)
    return out


def _index(f):
    """(module, {key: code}, {id(code): key}) of a tool module file"""
    if f not in _MODIDX:
        m = _module_of(f)
        idx = _walk_codes(m) if m is not None else {}
        _MODIDX[f] = (m, idx, {id(c): k for k, c in idx.items()})
    return _MODIDX[f]


# fastbuild-1220 (code keys v3): a module's top-level code is signed as
#   "mod"  its SKELETON: the top-level statements that are not a docstring, a def, a class or a plain assignment to
#          names (imports, sys.path edits, if / try blocks, calls ...), AST without positions;
#   "glb"  per module-level NAME the executed code reads (LOAD_GLOBAL, attribute names on tool modules, identifier
#          strings in its constants: getattr(BL, "X")), the AST of every top-level statement that assigns it (+ the
#          names those expressions use, closed over the module), a def's header (decorators, defaults) or a class's
#          data (bases, decorators, body minus method bodies); "-" = not defined at module level (a builtin).
# v2 signed the whole module's code: adding one module-level constant made every build dirty although only about a
# third really used the new code.
import ast as _ast   # noqa: E402

_AST = {}   # module file -> (skeleton sig, {name: sig}, {name: names its definition uses}, {qualname: def header sig})


def _h(x):
    return hashlib.sha1(x.encode("utf-8", "surrogatepass")).hexdigest()


def _dump(node):
    return _ast.dump(node, annotate_fields=False, include_attributes=False)


def _names_in(node):
    return {n.id for n in _ast.walk(node) if isinstance(n, _ast.Name)} | \
        {n.attr for n in _ast.walk(node) if isinstance(n, _ast.Attribute)}


def _def_header(node):
    """a def's decorators, arguments (defaults) and return annotation - not its body (the code signs that)"""
    return _dump(_ast.Module(body=[], type_ignores=[])) + repr([_dump(d) for d in node.decorator_list]) + \
        _dump(node.args) + (_dump(node.returns) if node.returns is not None else "")


def _targets(st):
    """plain name targets of a top-level assignment statement, or None (not a plain assignment)"""
    if isinstance(st, (_ast.Assign,)):
        out = []
        for t in st.targets:
            els = t.elts if isinstance(t, (_ast.Tuple, _ast.List)) else [t]
            if not all(isinstance(e, _ast.Name) for e in els):
                return None
            out += [e.id for e in els]
        return out
    if isinstance(st, (_ast.AnnAssign, _ast.AugAssign)) and isinstance(st.target, _ast.Name):
        return [st.target.id]
    return None


def _ast_index(f):
    if f in _AST:
        return _AST[f]
    try:
        tree = _ast.parse(open(f, "rb").read(), f)
    except (OSError, SyntaxError, ValueError):
        _AST[f] = None
        return None
    skel, defs, uses, heads = [], {}, {}, {}
    body = tree.body
    if body and isinstance(body[0], _ast.Expr) and isinstance(getattr(body[0], "value", None), _ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]   # (the docstring)
    for st in body:
        if isinstance(st, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
            defs.setdefault(st.name, []).append("def:" + _def_header(st))
            uses.setdefault(st.name, set()).update(*([_names_in(d) for d in st.decorator_list] + [_names_in(st.args)]))
            heads[st.name] = heads.get(st.name, []) + [_def_header(st)]
            continue
        if isinstance(st, _ast.ClassDef):
            data = []
            for b in st.body:
                if isinstance(b, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                    data.append("def:" + b.name + ":" + _def_header(b))
                    heads[f"{st.name}.{b.name}"] = heads.get(f"{st.name}.{b.name}", []) + [_def_header(b)]
                else:
                    data.append(_dump(b))
            defs.setdefault(st.name, []).append("class:" + repr([_dump(x) for x in st.bases + st.decorator_list])
                                                + repr([_dump(k) for k in st.keywords]) + repr(data))
            u = set()
            for x in st.bases + st.decorator_list + [b for b in st.body if not isinstance(
                    b, (_ast.FunctionDef, _ast.AsyncFunctionDef))]:
                u |= _names_in(x)
            uses.setdefault(st.name, set()).update(u)
            continue
        t = _targets(st)
        if t is not None:
            d = _dump(st)
            for n in t:
                defs.setdefault(n, []).append(d)
                uses.setdefault(n, set()).update(_names_in(st.value) if st.value is not None else set())
            continue
        if isinstance(st, (_ast.Import, _ast.ImportFrom)):   # (also per name: an alias pointing elsewhere)
            for a in st.names:
                n = (a.asname or a.name).split(".")[0]
                defs.setdefault(n, []).append(_dump(st))
                if isinstance(st, _ast.ImportFrom) and a.name != "*":
                    uses.setdefault(n, set()).add("\0" + a.name)   # (from m import X: X wherever a tool module has it)
        skel.append(_dump(st))
    sigs = {n: _h(repr(v)) for n, v in defs.items()}
    _AST[f] = (_h(repr(skel)), sigs, uses, {q: _h(repr(v)) for q, v in heads.items()})
    return _AST[f]


def _skeleton(f):
    """signature of tool module f's top-level statements besides defs / classes / plain assignments (v3, above)"""
    a = _ast_index(f)
    return a[0] if a is not None else None


def _glb_sig(f, n):
    """sig of module-level name n of module file f ("-": none)"""
    a = _ast_index(f)
    if a is None:
        return None
    return a[1].get(n, "-")


_GNAMES = {}   # code -> (global names, attribute / string names)
_IDRX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _code_names(code):
    r = _GNAMES.get(code)
    if r is None:
        import dis
        g = set()
        try:
            for ins in dis.get_instructions(code):
                if ins.opname in ("LOAD_GLOBAL", "LOAD_NAME", "STORE_GLOBAL", "DELETE_GLOBAL"):
                    g.add(ins.argval if isinstance(ins.argval, str) else str(ins.argval).split(" ")[-1])
        except Exception:   # noqa: BLE001
            g = set(code.co_names)
        g = {x.replace("NULL + ", "").strip() for x in g}
        other = (set(code.co_names) - g) | {c for c in code.co_consts if isinstance(c, str) and _IDRX.match(c)}
        r = _GNAMES[code] = (frozenset(g), frozenset(other))
    return r


def _glb_of(codes, files):
    """{"<file>::<name>": sig} for the executed code objects `codes` (their module files `files` + tool imports)"""
    out = {}

    def add(f, n, seen):
        k = f"{f}::{n}"
        if k in out or (f, n) in seen:
            return
        seen.add((f, n))
        a = _ast_index(f)
        if a is None:
            return
        out[k] = a[1].get(n, "-")
        for u in a[2].get(n, ()):   # (the names its definition uses, in the same module)
            if u.startswith("\0"):
                for f2, a2 in idx.items():
                    if a2 is not None and u[1:] in a2[1]:
                        add(f2, u[1:], seen)
            elif u in a[1]:
                add(f, u, seen)
    seen = set()
    idx = {f: _ast_index(f) for f in sorted(files)}
    for c in codes:
        f = _norm(c.co_filename)
        if f not in idx:
            continue
        g, other = _code_names(c)
        for n in g:
            add(f, n, seen)
        q = c.co_qualname
        top = q.split(".")[0]
        if "<locals>" not in q:
            add(f, top, seen)   # (its own def header / its class's data)
            hq = idx[f][3].get(q) if idx[f] else None
            if hq is not None:
                out[f"{f}::@{q}"] = hq
        for n in other:   # attribute / string names: wherever a tool module defines them
            for f2, a2 in idx.items():
                if a2 is not None and n in a2[1]:
                    add(f2, n, seen)
    return out


def _glb_current(k, s_):
    f, _, n = k.partition("::")
    a = _ast_index(f)
    if a is None:
        return False
    if n.startswith("@"):
        return a[3].get(n[1:]) == s_
    return a[1].get(n, "-") == s_


def _tool_imports(m):
    """tool module files module m refers to (module objects, and functions / classes taken from tool modules)"""
    out = set()
    for v in list(vars(m).values()):
        mf = getattr(v, "__file__", None) if isinstance(v, type(sys)) else \
            getattr(sys.modules.get(getattr(v, "__module__", None) or ""), "__file__", None)
        if mf:
            mf = _norm(mf)
            if mf.startswith(CODE_ROOTS) and mf.endswith(".py") and not mf.endswith(("/lookdeps.py", "/primfast.py", "/lookpool.py")):
                out.add(mf)
    return out


def _code_key_sig(code):
    """(key, signature) of an executed code object: key "<file>::<qualname>#<n>" (None when the module's index
    can't find it again: such a record is never reused), signature = its body"""
    f = _norm(code.co_filename)
    _m, idx, rev = _index(f)
    key = rev.get(id(code))
    if key is None or idx.get(key) is not code:
        return None, None
    return f"{f}::{key}", _body_sig(code)


def _code_of(mon):
    """{code key: signature} of the executed tool code, {env name: value} its files read; ok=False when some executed
    tool code can't be keyed (the record is then not stored)"""
    out, files, ok = {}, set(), True
    with paused():
        for c in mon.codes:
            f = c.co_filename
            if not f.startswith("/") or "/site-packages/" in f or not f.endswith(".py"):
                continue
            f = _norm(f)
            if not f.startswith(CODE_ROOTS) or f.endswith(("/lookdeps.py", "/primfast.py", "/lookpool.py")):
                continue   # (this module: VERSION; primfast: proven byte-identical to the reader it replaces;
                #            lookpool: runs the look, makes nothing - fastbuild-1220)
            if c.co_qualname == "<module>":
                continue   # (import-time code: what it defined is signed through the functions / data used)
            k, s_ = _code_key_sig(c)
            if k is None:
                ok = False
                if os.environ.get("LOOKDEPS_DEBUG"):
                    print(f"lookdeps: unkeyable code {f}:{c.co_qualname}:{c.co_firstlineno}", file=sys.stderr)
                continue
            out[k] = s_
            files.add(f)
    ran = [c for c in mon.codes if c.co_qualname != "<module>" and _norm(c.co_filename) in files]
    mods, todo, imp = {}, list(files), {}
    while todo:   # the executed modules' data and that of the tool modules they use (closure)
        f = todo.pop()
        if f in mods:
            continue
        mods[f] = _skeleton(f)
        if mods[f] is None:
            ok = False
        m = _index(f)[0]
        if m is not None:
            imp[f] = m.__name__
            todo.extend(_tool_imports(m) - set(mods))
    env = {}
    with paused():
        for f in sorted(files):
            try:
                src = open(f, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            for n in _ENVRX.findall(src):
                if not _ENV_CONTROL.match(n):
                    env[n] = os.environ.get(n)
    env.update(mon.env)
    for f, s_ in mon.mod.items():   # (nested memo hits: their recorded code; a conflict = it changed meanwhile)
        if mods.setdefault(f, s_) != s_:
            ok = False
    for k, s_ in mon.fn.items():
        if out.setdefault(k, s_) != s_:
            ok = False
    with paused():
        glb = _glb_of(ran, set(mods))
    if any(v is None for v in glb.values()):
        ok = False
    for k, s_ in mon.glb.items():
        if glb.setdefault(k, s_) != s_:
            ok = False
    return {"v": 3, "fn": out, "mod": mods, "imp": imp, "glb": glb}, env, ok


def _import_tool(f, name):
    """a look manifest's check (lookpool's parent): import tool module f as `name` the way the look build did (its
    folder on sys.path), so its recorded functions can be compared. False: it can't be imported"""
    import importlib.util
    try:
        d = os.path.dirname(f)
        if d not in sys.path:
            sys.path.append(d)
        if name in sys.modules:
            return _norm(getattr(sys.modules[name], "__file__", "") or "") == f
        sp = importlib.util.spec_from_file_location(name, f)
        mod = importlib.util.module_from_spec(sp)
        sys.modules[name] = mod
        try:
            sp.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop(name, None)
            raise
        _MODIDX.pop(f, None)
        return True
    except Exception:   # noqa: BLE001
        return False


def _code_current(key, recorded):
    """is the code behind `key` (as loaded in this process) still the one recorded?"""
    f, _, q = key.partition("::")
    m, idx, _rev = _index(f)
    if m is None:   # (module not imported in this process: a miss, never an import with side effects here)
        if os.environ.get("LOOKDEPS_DEBUG"):
            print(f"lookdeps: code not loaded: {key}", file=sys.stderr)
        _MODIDX.pop(f, None)
        return False
    c = idx.get(q)
    ok = c is not None and _body_sig(c) == recorded
    if not ok and os.environ.get("LOOKDEPS_DEBUG"):
        print(f"lookdeps: code changed / not found: {key} ({'missing' if c is None else 'changed'})", file=sys.stderr)
    return ok


def memo(ns, key, fn, store=lambda v: True, force=False):
    """fn() -> JSON-able value, cached under (ns, key) with its recorded dependencies (above). store(v) False: not
    cached (the caller has its own cache for that outcome). The deps are noted into the enclosing recordings (a
    look manifest), hit or miss. INCR != 1 / LOOKDEPS=0: fn()."""
    if not (force or enabled()):   # (force: rowcache.py, the table generators, outside INCR builds)
        return fn()
    kj = json.dumps([ns, key], sort_keys=True, default=str)
    kh = hashlib.sha1(kj.encode()).hexdigest()
    path = os.path.join(DIR, "memo", ns, kh[:2], kh + ".json")
    rec = None
    with paused():
        try:
            rec = json.load(open(path))
        except (OSError, ValueError):
            rec = None
    if rec is not None and rec.get("k") == kj and rec.get("v_") == VERSION and "code2" in rec \
            and rec.get("pyenv", envfp()) == envfp():   # (stage-2 records
        # signed whole files: recomputed once)
        st_ = stale(rec["deps"], limit=1)
        ok = not st_
        if st_ and os.environ.get("LOOKDEPS_DEBUG"):
            print(f"lookdeps: memo {ns} dep changed: {st_}", file=sys.stderr)
        if ok:
            with paused():
                ok = rec["code2"].get("v") == 3 and all(_skeleton(f) == s_ for f, s_ in rec["code2"]["mod"].items()) \
                    and all(_glb_current(k_, s_) for k_, s_ in rec["code2"].get("glb", {}).items()) \
                    and all(_code_current(k_, s_) for k_, s_ in rec["code2"]["fn"].items())
                ok = ok and all(os.environ.get(n) == v_ for n, v_ in rec["env"].items())
        if ok and os.environ.get("LOOKDEPS_VERIFY") == "1":   # proof mode: recompute, must equal the cached value
            v2 = json.loads(json.dumps(fn()))
            if v2 != rec["v"]:
                raise RuntimeError(f"lookdeps.memo verify {ns} {key}: cached {rec['v']!r:.300} != computed {v2!r:.300}")
            _MEMO_STATS[ns + ":verified"] = _MEMO_STATS.get(ns + ":verified", 0) + 1
        if ok:
            note_sigs(rec["deps"])   # (code: a look manifest signs its loaded code itself)
            for m_ in _MON:   # enclosing memos depend on this one's code too
                m_.fn.update(rec["code2"]["fn"])
                m_.mod.update(rec["code2"]["mod"])
                m_.glb.update(rec["code2"].get("glb", {}))
                m_.env.update(rec["env"])
            _MEMO_STATS[ns + ":hit"] = _MEMO_STATS.get(ns + ":hit", 0) + 1
            return rec["v"]
    st = _mon_start()
    try:
        with recording() as r:
            v = fn()
    finally:
        _mon_stop(st)
    _MEMO_STATS[ns + ":miss"] = _MEMO_STATS.get(ns + ":miss", 0) + 1
    if st is None or r.untracked or not store(v):
        return v
    deps = deps_of(r)
    # tool sources read as files (linecache: a warning / traceback printing its source line) are code, signed per
    # function in code2: as data deps they would make every edit of that file a miss
    deps = {p: s_ for p, s_ in deps.items()
            if not (p.endswith(".py") and _norm(p).startswith(CODE_ROOTS) and "/site-packages/" not in p)}
    code, env, ok = _code_of(st)
    if not ok:
        return v
    with paused():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump({"v_": VERSION, "k": kj, "v": v, "deps": deps, "code2": code, "env": env, "pyenv": envfp()}, f, indent=0)
        os.replace(tmp, path)
    return v


_MEMO_STATS = {}


@contextlib.contextmanager
def computing(out, srcs, key=None):
    """around the code that (re)builds variant `out` from srcs: records what it reads and writes out's .dep.json
    (srcs + every file read, minus what it wrote) when it finishes without an exception"""
    key = json.loads(json.dumps(key, default=str)) if key is not None else None
    with recording() as r:
        yield r
    if not os.path.exists(out):
        return
    deps = deps_of(r, skip=[out, _dep_path(out), out + ".jiggle.json", out + ".key.json"])
    with paused():
        for x in srcs:
            deps.setdefault(_norm(x), sig(_norm(x)))
    if os.environ.get("LOOKDEPS_AUDIT") == "1":
        extra = sorted(set(deps) - {_norm(x) for x in srcs})
        if extra:
            print(f"lookdeps audit {os.path.basename(out)}: read beyond srcs: {extra[:12]}", file=sys.stderr, flush=True)
    _write_dep(out, deps, key)
    note_sigs(deps)


def same_bytes(a, b):
    """do files a and b hold the same bytes (b missing: False)"""
    try:
        sa, sb = _real_stat(a), _real_stat(b)
    except OSError:
        return False
    if sa.st_size != sb.st_size:
        return False
    with paused():
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                x, y = fa.read(1 << 22), fb.read(1 << 22)
                if x != y:
                    return False
                if not x:
                    return True
