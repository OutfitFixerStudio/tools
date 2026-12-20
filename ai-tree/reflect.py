"""reflect.py: recover Glacier-2 reflected type info (IType/IClassType/IEnumType) from HITMAN3.exe statically.
ITypes live in .data with a static name pointer (+0x10) and STypeID* (+0x18, in .bss).
Class details (property/base tables) are written by a per-type static-init function; we emulate its
rip-relative stores (lea/mov reg; mov [rip+X], reg/imm) to recover them.
usage: reflect.py build            -> data/types.json
       reflect.py show <regex>     -> print matching class layouts
"""
import sys, struct, re, json, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
OUT = os.environ.get("AIBZ_TYPES", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "types.json"))

def build():
    from ana import img, xrefs_fast
    import numpy as np
    ds, dn = img.sec(".data"); rs, rn = img.sec(".rdata")
    arr = np.frombuffer(img.data, dtype="<u8", count=dn // 8, offset=img.rva(ds))
    # candidate IType: q[+0x10] in .rdata (name), q[+0x18] outside rdata/text (STypeID in .data/.bss)
    lo, hi = rs, rs + rn
    cand = np.nonzero((arr[2:] >= lo) & (arr[2:] < hi))[0]
    types = {}
    for i in cand:
        t = ds + int(i) * 8
        name_p = int(arr[i + 2]); tid = int(arr[i + 3])
        if not (0x142000000 < tid < 0x146000000) or img.in_sec(tid, ".rdata") or img.in_sec(tid, ".text"): continue
        hdr = img.read(t + 8, 8)
        size, align, _, flags = struct.unpack_from("<HBBH", hdr, 0)
        if align not in (1, 2, 4, 8, 16) or flags == 0 or flags > 0x7ff: continue
        try: nm = img.cstr(name_p)
        except Exception: continue
        if not nm or not re.match(r"^[A-Za-z_][\w:<>, *&]*$", nm): continue
        types[t] = dict(addr=t, name=nm, size=size, align=align, flags=flags, typeid=tid)
    tid2name = {v["typeid"]: v["name"] for v in types.values()}
    return img, xrefs_fast, types, tid2name

def emulate_init(img, func, base, span=0x70):
    """return {offset: value} for stores into [base, base+span) inside func (very small emulator)."""
    f = img.func_of(func)
    if not f: return {}
    regs = {}; out = {}
    for ins in img.disasm(*f):
        ops = ins.op_str
        m = re.match(r"(lea|mov) (\w+), (?:qword ptr )?\[rip ([+-]) (0x[0-9a-f]+)\]$", ops and f"{ins.mnemonic} {ops}")
        if m and m.group(1) == "lea":
            regs[m.group(2)] = ins.address + ins.size + (1 if m.group(3) == "+" else -1) * int(m.group(4), 16); continue
        m = re.match(r"xor (e\w\w|r\w+d?), \1$", f"{ins.mnemonic} {ops}")
        if m:
            r = m.group(1); regs[r] = 0; regs["r" + r[1:]] = 0; regs[r.rstrip("d")] = 0; continue
        m = re.match(r"mov (\w+), (0x[0-9a-f]+|\d+)$", f"{ins.mnemonic} {ops}")
        if m: regs[m.group(1)] = int(m.group(2), 0); continue
        m = re.match(r"mov (byte|word|dword|qword) ptr \[rip ([+-]) (0x[0-9a-f]+)\], (\w+)$", f"{ins.mnemonic} {ops}")
        if m:
            dst = ins.address + ins.size + (1 if m.group(2) == "+" else -1) * int(m.group(3), 16)
            src = m.group(4); w = {"byte": 1, "word": 2, "dword": 4, "qword": 8}[m.group(1)]
            if src.startswith("0x") or src.isdigit(): v = int(src, 0)
            else:
                v = regs.get(src)
                if v is None:
                    for alias in ("r" + src[1:], src[:-1] if src.endswith("d") else None, "e" + src[1:]):
                        if alias and alias in regs: v = regs[alias]; break
                if v is None and src in ("dx", "edx", "rdx", "dl") and "rdx" in regs: v = regs["rdx"]
            if base <= dst < base + span and v is not None:
                for k in range(w): out[dst - base + k] = (v >> (8 * k)) & 0xff
    return out

def class_info(img, xrefs_fast, t):
    fs = {img.func_of(i.address)[0] for i in xrefs_fast(t) if img.func_of(i.address)}
    fs |= {img.func_of(i.address)[0] for i in xrefs_fast(t + 0x40) if img.func_of(i.address)}
    bytes_ = {}
    for f in fs: bytes_.update(emulate_init(img, f, t))
    def rd(off, n):
        if all((off + k) in bytes_ for k in range(n)):
            return int.from_bytes(bytes(bytes_[off + k] for k in range(n)), "little")
        return int.from_bytes(img.read(t + off, n), "little")
    return dict(nprops=rd(0x30, 2), nctors=rd(0x32, 2), nbases=rd(0x34, 2), nifaces=rd(0x36, 2), npins=rd(0x38, 2),
                props=rd(0x40, 8), ctors=rd(0x48, 8), bases=rd(0x50, 8), ifaces=rd(0x58, 8), pins=rd(0x60, 8))

def enum_info(img, t):
    # IEnumType: IType (0x30) + TArrayRef{begin,end}: often static
    b, e = img.q(t + 0x30), img.q(t + 0x38)
    items = []
    if b and e and 0 < e - b < 0x10000 and img.in_sec(b, ".rdata"):
        for p in range(b, e, 16):
            items.append([img.cstr(img.q(p)), struct.unpack("<i", img.read(p + 8, 4))[0]])
    return items

def main():
    if sys.argv[1] == "build":
        pat = re.compile(sys.argv[2]) if len(sys.argv) > 2 else re.compile(r"^(S(Behavior|Condition|Compiled)\w*|ECompiled\w+|EAI\w+|ESituation\w*|EBT\w*)$")
        img, xr, types, tid2name = build()
        res = {}
        for t, v in types.items():
            if not pat.match(v["name"]): continue
            if v["flags"] & 4:
                ci = class_info(img, xr, t)
                props = []
                if ci["props"] and img.in_sec(ci["props"], ".rdata"):
                    for k in range(ci["nprops"]):
                        p = ci["props"] + 0x38 * k
                        props.append(dict(name=img.cstr(img.q(p)), id=img.d(p + 8), type=tid2name.get(img.q(p + 0x10), hex(img.q(p + 0x10))),
                                          offset=img.q(p + 0x18), flags=img.d(p + 0x20)))
                bases = []
                if ci["bases"] and img.in_sec(ci["bases"], ".rdata"):
                    for k in range(ci["nbases"]):
                        p = ci["bases"] + 16 * k
                        bases.append(dict(type=tid2name.get(img.q(p), hex(img.q(p))), offset=img.q(p + 8)))
                v.update(props=props, bases=bases, nprops=ci["nprops"])
            elif v["flags"] & 8:
                v["items"] = enum_info(img, t)
            res[v["name"]] = v
        json.dump(res, open(OUT, "w"), indent=0)
        print(len(types), "types total;", len(res), "matched ->", OUT)
    elif sys.argv[1] == "show":
        T = json.load(open(OUT)); pat = re.compile(sys.argv[2])
        for n, v in sorted(T.items()):
            if pat.search(n):
                print(f"{n} size={v['size']:#x} align={v['align']} flags={v['flags']:#x} bases={[ (b['type'], b['offset']) for b in v.get('bases', [])]}")
                for p in v.get("props", []): print(f"    +{p['offset']:#06x} {p['type']:30} {p['name']}")
                if v.get("items"): print("    enum", len(v["items"]), v["items"][:6])
if __name__ == "__main__": main()
