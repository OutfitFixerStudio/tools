"""Static analysis helpers for HITMAN3.exe: PE layout, .pdata functions, RTTI vtables, SDK pattern symbols, xrefs.

Usage as a library (`from h3re import *`) or CLI:
    venv/bin/python -I h3re.py func <addr>          # function bounds, SDK name, disassembly
    venv/bin/python -I h3re.py xref <addr>          # code locations that call / jump to / rip-reference addr
    venv/bin/python -I h3re.py vt <addr>            # RTTI class + vfunc list of a vtable
    venv/bin/python -I h3re.py who <addr>           # which SDK symbol / RTTI vtable / function contains addr
"""
import bisect
import functools
import json
import os
import re
import struct
import sys

import capstone
import numpy as np
import pefile

HERE = os.path.dirname(os.path.abspath(__file__))
EXE = os.environ.get("H3_EXE", "HITMAN3.exe")   # (path to the game executable)
SDK_SRC = os.environ.get("ZHMMODSDK_SRC", os.path.join(HERE, "sdk-src/ZHMModSDK/Src"))   # (ZHMModSDK checkout, optional)


class Image:
    def __init__(self, path=EXE):
        self.pe = pefile.PE(path, fast_load=True)
        self.base = self.pe.OPTIONAL_HEADER.ImageBase
        self.data = self.pe.get_memory_mapped_image()  # bytes laid out by RVA
        self.mem = np.frombuffer(self.data, dtype=np.uint8)
        self.sections = {s.Name.rstrip(b"\0").decode(): (s.VirtualAddress, s.Misc_VirtualSize) for s in self.pe.sections}
        self.cs = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)
        self.cs.detail = False
        self._load_pdata()

    # --- memory access (addresses are absolute VAs) ---
    def rva(self, va):
        return va - self.base

    def read(self, va, n):
        r = self.rva(va)
        return self.data[r:r + n]

    def q(self, va):
        return struct.unpack_from("<Q", self.data, self.rva(va))[0]

    def d(self, va):
        return struct.unpack_from("<I", self.data, self.rva(va))[0]

    def i32(self, va):
        return struct.unpack_from("<i", self.data, self.rva(va))[0]

    def sec(self, name):
        va, size = self.sections[name]
        return self.base + va, size

    def in_sec(self, va, name):
        s, n = self.sec(name)
        return s <= va < s + n

    def cstr(self, va, n=256):
        b = self.read(va, n)
        return b.split(b"\0", 1)[0].decode("latin1")

    # --- functions from the exception directory ---
    def _load_pdata(self):
        s, n = self.sec(".pdata")
        a = np.frombuffer(self.data, dtype="<u4", count=n // 4, offset=self.rva(s)).reshape(-1, 3)
        a = a[a[:, 0] != 0]
        order = np.argsort(a[:, 0])
        self.fstart = (a[order, 0].astype(np.int64) + self.base)
        self.fend = (a[order, 1].astype(np.int64) + self.base)
        self.funwind = a[order, 2]

    def func_of(self, va):
        """(start, end) of the .pdata entry containing va, walking chained unwind info back to the real start."""
        i = bisect.bisect_right(self.fstart, va) - 1
        if i < 0 or va >= self.fend[i]:
            return None
        start, end = int(self.fstart[i]), int(self.fend[i])
        # chained unwind info (UNW_FLAG_CHAININFO = 4): function fragment; follow to the primary entry
        for _ in range(8):
            ui = self.base + int(self.funwind[bisect.bisect_right(self.fstart, start) - 1])
            flags = self.data[self.rva(ui)] >> 3
            if not flags & 4:
                break
            ncodes = self.data[self.rva(ui) + 2]
            chain = ui + 4 + ((ncodes + 1) & ~1) * 2
            start = self.base + self.d(chain)
        return start, end

    def disasm(self, start, end):
        return list(self.cs.disasm(self.read(start, end - start), start))

    # --- xrefs: rel32 calls/jumps and rip-relative operands, vectorised ---
    @functools.cached_property
    def _text(self):
        s, n = self.sec(".text")
        return s, self.mem[self.rva(s):self.rva(s) + n]

    @functools.cached_property
    def _rel32(self):
        """Signed little-endian int32 starting at every byte offset of .text."""
        t = self._text[1].astype(np.int64)
        v = t[:-3] | (t[1:-2] << 8) | (t[2:-1] << 16) | (t[3:] << 24)
        return np.where(v >= 1 << 31, v - (1 << 32), v)

    def xrefs(self, target):
        """Candidate addresses p (VA of the rel32 field) with p + 4 + rel32 == target, plus imm-trailing variants."""
        s, t = self._text
        rel = self._rel32
        pos = np.arange(len(rel), dtype=np.int64) + s
        out = []
        for extra in (0, 1, 2, 4):  # rip-rel instructions with a trailing immediate end later than the disp
            hits = np.nonzero(pos + 4 + extra + rel == target)[0]
            out += [(int(s + h), extra) for h in hits]
        return out

    def xref_insns(self, target):
        """Decode each candidate to the instruction that really references target (filters false positives)."""
        res = []
        for p, extra in self.xrefs(target):
            f = self.func_of(p)
            if not f:
                continue
            # linear sweep from the containing .pdata range so prefixes decode correctly
            i = bisect.bisect_right(self.fstart, p) - 1
            for ins in self.cs.disasm(self.read(int(self.fstart[i]), int(self.fend[i] - self.fstart[i])), int(self.fstart[i])):
                if ins.address + ins.size == p + 4 + extra and (hex(target) in ins.op_str or "rip" in ins.op_str):
                    res.append(ins)
                    break
                if ins.address > p:
                    break
        return res

    # --- RTTI ---
    @functools.cached_property
    def vtables(self):
        """{vtable VA: demangled-ish class name} via complete object locators."""
        rs, rn = self.sec(".rdata")
        q = np.frombuffer(self.data, dtype="<u8", count=rn // 8, offset=self.rva(rs))
        out = {}
        lo, hi = rs, rs + rn
        cand = np.nonzero((q >= lo) & (q < hi))[0]
        for i in cand:
            col = int(q[i])
            try:
                sig, off, cdo, td, chd, selfr = struct.unpack_from("<IIIiii", self.data, self.rva(col))
            except struct.error:
                continue
            if sig != 1 or selfr != col - self.base:
                continue
            name = self.cstr(self.base + td + 16)
            if not name.startswith(".?A"):
                continue
            vt = rs + (int(i) + 1) * 8
            out[vt] = (name, off)
        return out

    def class_of_vtable(self, vt):
        v = self.vtables.get(vt)
        return v and v[0]


def demangle(n):
    m = re.match(r"\.\?A[VU](.*)@@$", n)
    if not m:
        return n
    parts = m.group(1).split("@")
    return "::".join(reversed([p for p in parts if p]))


# --- SDK pattern symbols ---
_MACRO = re.compile(r"\b(PATTERN_\w+)\s*\(", re.S)


def _c_string(lit):
    return bytes(lit.encode("latin1").decode("unicode_escape"), "latin1")


def _parse_sdk():
    out = []
    for fn in ("Functions.cpp", "Hooks.cpp", "Globals.cpp"):
        src = open(os.path.join(SDK_SRC, fn)).read()
        src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
        src = re.sub(r"//[^\n]*", "", src)
        for m in _MACRO.finditer(src):
            kind = m.group(1)
            if kind.startswith("PATTERN_") and m.start() > 0 and src[m.start() - 1] == "#":
                continue
            body = src[m.end():]
            lits = re.findall(r'"((?:[^"\\]|\\.)*)"', body[:600])
            if len(lits) < 2:
                continue
            pat, mask = _c_string(lits[0]), lits[1]
            rest = body[body.index(mask) + len(mask) + 1:].lstrip().lstrip(",")
            rest = rest[:rest.index(");")]
            args = [a.strip() for a in rest.split(",")]
            out.append((kind, pat, mask, args))
    return out


def _scan(img, pat, mask):
    s, t = img._text
    first = [i for i, c in enumerate(mask) if c == "x"]
    anchor = first[0]
    cand = np.nonzero(t[anchor:len(t) - len(mask) + anchor + 1] == pat[anchor])[0]
    for i in first[1:]:
        cand = cand[t[cand + i] == pat[i]]
        if len(cand) <= 1:
            pass
    return [int(s + c) for c in cand]


def sdk_symbols(img, cache=os.path.join(HERE, "sdk-symbols.json")):
    exe_stamp = os.path.getmtime(EXE)
    if os.path.exists(cache):
        j = json.load(open(cache))
        if j.get("stamp") == exe_stamp:
            return j["syms"]
    syms = []
    for kind, pat, mask, args in _parse_sdk():
        hits = _scan(img, pat, mask)
        rec = {"kind": kind, "hits": len(hits)}
        if kind in ("PATTERN_FUNCTION", "PATTERN_HOOK"):
            rec["name"] = args[0]
            if hits:
                rec["addr"] = hits[0]
        elif kind in ("PATTERN_RELATIVE_FUNCTION", "PATTERN_CALL_HOOK", "PATTERN_RELATIVE_CALL_HOOK"):
            rec["name"] = args[0]
            if hits:
                rec["site"] = hits[0]
                rec["addr"] = hits[0] + 5 + img.i32(hits[0] + 1)
        elif kind in ("PATTERN_VTABLE_FUNCTION", "PATTERN_VTABLE_HOOK"):
            rec["name"], idx = args[1], int(args[0], 0)
            if hits:
                vt = hits[0] + 7 + img.i32(hits[0] + 3)
                rec["vtable"], rec["addr"] = vt, img.q(vt + idx * 8)
        elif kind == "PATTERN_RELATIVE_GLOBAL":
            off = int(args[0], 0)
            rec["name"] = args[-1].rstrip(");").strip()
            if hits:
                p = hits[0] + off
                rec["addr"] = p + 4 + img.i32(p)
        else:
            continue
        syms.append(rec)
    json.dump({"stamp": exe_stamp, "syms": syms}, open(cache, "w"), indent=1)
    return syms


@functools.lru_cache(None)
def image():
    return Image()


def names(img):
    """{addr: name} for SDK functions/hooks/globals and RTTI vtables."""
    n = {}
    for s in sdk_symbols(img):
        if "addr" in s:
            n[s["addr"]] = s["name"]
    for vt, (cls, off) in img.vtables.items():
        n.setdefault(vt, f"vtbl:{demangle(cls)}" + (f"+{off:#x}" if off else ""))
    return n


def annotate(img, ins, nm):
    out = f"{ins.address:x}:  {ins.mnemonic:7} {ins.op_str}"
    targets = [int(h, 16) for h in re.findall(r"0x[0-9a-f]{9,}", ins.op_str)]
    m = re.search(r"\[rip ([+-]) (0x[0-9a-f]+)\]", ins.op_str)
    if m:
        v = ins.address + ins.size + (1 if m.group(1) == "+" else -1) * int(m.group(2), 16)
        out += f"   ; ={v:#x}"
        targets.append(v)
    for v in targets:
        if v in nm:
            out += f"   ; {nm[v]}"
        elif "rip" in ins.op_str and img.in_sec(v, ".rdata"):
            try:
                p = img.q(v)
                if p in nm:
                    out += f"   ; [{nm[p]}]"
            except struct.error:
                pass
    return out


def main(argv):
    img = image()
    nm = names(img)
    cmd, a = argv[0], int(argv[1], 16)
    if cmd == "func":
        f = img.func_of(a)
        print(f"function {f[0]:#x}-{f[1]:#x} {nm.get(f[0], '')}")
        for ins in img.disasm(*f):
            print(("=> " if ins.address <= a < ins.address + ins.size else "   ") + annotate(img, ins, nm))
    elif cmd == "dis":  # dis <addr> <nbytes>: raw linear disassembly across .pdata fragments
        for ins in img.disasm(a, a + int(argv[2], 0)):
            print("   " + annotate(img, ins, nm))
    elif cmd == "xref":
        for ins in img.xref_insns(a):
            f = img.func_of(ins.address)
            fs = f"{f[0]:#x} {nm.get(f[0], '')}" if f else "?"
            print(f"{ins.address:#x}  {ins.mnemonic} {ins.op_str:40}  in {fs}")
    elif cmd == "vt":
        print(nm.get(a, "?"))
        i = 0
        while True:
            p = img.q(a + i * 8)
            if not img.in_sec(p, ".text") or (i and a + i * 8 in img.vtables):
                break
            print(f"  [{i:2}] +{i * 8:#05x} {p:#x} {nm.get(p, '')}")
            i += 1
    elif cmd == "who":
        f = img.func_of(a)
        print("function:", f and (hex(f[0]), nm.get(f[0])))
        print("exact name:", nm.get(a))


if __name__ == "__main__":
    main(sys.argv[1:])
