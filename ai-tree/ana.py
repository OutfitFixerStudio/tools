"""ana.py: batch static helpers on top of h3re.
  vt <Class|0xvt> [n]   vfuncs with size + referenced strings/calls
  fs <0xfunc>           strings + named calls referenced by a function
  str <substring>       .rdata strings containing substring -> referencing functions
  callers <0xfunc>      functions calling addr (with names)
"""
import os, sys, re, struct, bisect
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from h3re import *
img = image(); nm = names(img)
cls = {}
for vt, (c, off) in img.vtables.items():
    if off == 0: cls.setdefault(re.sub(r'^\?A0x[0-9a-f]+::', '', demangle(c)), vt)
# reverse map: function -> list of (class, slot)
slot_of = {}
for vt, (c, off) in img.vtables.items():
    i = 0
    while True:
        p = img.q(vt + i*8)
        if not img.in_sec(p, ".text") or (i and vt + i*8 in img.vtables): break
        slot_of.setdefault(p, []).append(f"{re.sub(r'^.?A0x[0-9a-f]+::','',demangle(c))}[{i}]" + (f"+{off:#x}" if off else ""))
        i += 1
        if i > 400: break
def fname(a):
    if a in nm: return nm[a]
    s = slot_of.get(a)
    return (s[0] + (f"(+{len(s)-1})" if len(s) > 1 else "")) if s else ""
def is_str(v):
    if not (img.in_sec(v, ".rdata") or img.in_sec(v, ".data")): return None
    try: b = img.read(v, 200)
    except Exception: return None
    s = b.split(b"\0", 1)[0]
    if len(s) >= 4 and all(32 <= c < 127 for c in s): return s.decode()
    return None
def func_refs(f):
    out = []
    st, en = img.func_of(f) or (f, f + 1)
    for ins in img.disasm(st, en):
        m = re.search(r"\[rip ([+-]) (0x[0-9a-f]+)\]", ins.op_str)
        if m:
            v = ins.address + ins.size + (1 if m.group(1) == "+" else -1) * int(m.group(2), 16)
            s = is_str(v)
            if s: out.append(("s", ins.address, s)); continue
            if v in nm: out.append(("g", ins.address, nm[v]))
        if ins.mnemonic in ("call", "jmp") and ins.op_str.startswith("0x"):
            t = int(ins.op_str, 16)
            n = fname(t)
            if n and not (st <= t < en): out.append(("c", ins.address, f"{t:#x} {n}"))
    return (st, en), out
def cmd_fs(a, short=False):
    (st, en), refs = func_refs(a)
    print(f"func {st:#x}-{en:#x} ({en-st}b) {fname(st)}")
    seen = set()
    for k, ad, s in refs:
        if short and (k, s) in seen: continue
        seen.add((k, s)); print(f"   {k} {ad:#x} {s}")
def vt_of(x):
    return int(x, 16) if x.startswith("0x") else cls[x]
import numpy as _np
_X = None
def xrefs_fast(target):
    global _X
    if _X is None:
        z = _np.load(os.environ.get("H3_XIDX", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "xidx.npz"))); _X = (z["tgt"], z["site"])
    tg, si = _X
    lo = _np.searchsorted(tg, target); hi = _np.searchsorted(tg, target, "right")
    res = []
    for p in si[lo:hi]:
        p = int(p); i = bisect.bisect_right(img.fstart, p) - 1
        if i < 0: continue
        fs, fe = int(img.fstart[i]), int(img.fend[i])
        if p >= fe: continue
        for ins in img.cs.disasm(img.read(fs, fe - fs), fs):
            if ins.address < p < ins.address + ins.size and ins.address + ins.size >= p + 4:
                if hex(target) in ins.op_str or "rip" in ins.op_str: res.append(ins)
                break
            if ins.address > p: break
    return res
def cmd_vt(x, verbose=True):
    vt = vt_of(x); i = 0
    print(f"vtable {vt:#x} {demangle(img.vtables[vt][0])}")
    while True:
        p = img.q(vt + i*8)
        if not img.in_sec(p, ".text") or (i and vt + i*8 in img.vtables): break
        f = img.func_of(p); sz = f[1]-f[0] if f else 0
        (st, en), refs = func_refs(p)
        strs = sorted({s for k, _, s in refs if k == "s"})[:6]
        others = slot_of.get(p, [])
        shared = f" shared:{len(others)}" if len(others) > 3 else ""
        print(f"  [{i:2}] {p:#x} {sz:5}b{shared} {nm.get(p,'')} {' | '.join(strs)[:300]}")
        i += 1
def cmd_str(sub):
    rs, rn = img.sec(".rdata")
    data = img.read(rs, rn)
    for m in re.finditer(re.escape(sub.encode()), data):
        # find string start
        a = m.start()
        while a > 0 and 32 <= data[a-1] < 127: a -= 1
        e = data.index(b"\0", m.start())
        s = data[a:e].decode("latin1"); va = rs + a
        fns = sorted({img.func_of(i.address)[0] for i in xrefs_fast(va) if img.func_of(i.address)})
        print(f"{va:#x} {s[:150]!r}")
        for f in fns[:12]: print(f"     <- {f:#x} {fname(f)}")
def cmd_callers(a):
    seen = set()
    for ins in xrefs_fast(a):
        f = img.func_of(ins.address)
        if f and f[0] not in seen:
            seen.add(f[0]); print(f"{f[0]:#x} {fname(f[0])}  ({ins.mnemonic} at {ins.address:#x})")
if __name__ == "__main__":
    c = sys.argv[1]
    for a in sys.argv[2:]:
        if c == "fs": cmd_fs(int(a, 16), short=True)
        elif c == "vt": cmd_vt(a)
        elif c == "str": cmd_str(a)
        elif c == "callers": cmd_callers(int(a, 16))
