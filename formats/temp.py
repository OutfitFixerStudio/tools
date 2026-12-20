# temp.py: readers for HITMAN 3 TEMP (entity template) and TBLU (template blueprint) resources (BIN1). Library: from temp import *
import struct, sys, zlib, json, re, os
def bin1(d):
    size = struct.unpack_from('>I', d, 8)[0]; data = d[16:16+size]; p = 16+size; types = []
    while p + 8 <= len(d):
        t, s = struct.unpack_from('<II', d, p); pl = d[p+8:p+8+s]
        if t == 0x3989bf9f:
            n = struct.unpack_from('<I', pl, 0)[0]; q = 4 + 4*n
            tc = struct.unpack_from('<I', pl, q)[0]; q += 4
            for _ in range(tc):
                i, _u, ln = struct.unpack_from('<IiI', pl, q); q += 12
                types.append(pl[q:q+ln-1].decode('latin1')); q += ln; q = (q + 3) & ~3
        p += 8 + s
    return data, types
u32 = lambda d, o: struct.unpack_from('<I', d, o)[0]
i32 = lambda d, o: struct.unpack_from('<i', d, o)[0]
u64 = lambda d, o: struct.unpack_from('<Q', d, o)[0]
f32 = lambda d, o: struct.unpack_from('<f', d, o)[0]
def arr(d, o, esz):
    b, e = u64(d, o), u64(d, o+8)
    return [b + k*esz for k in range((e-b)//esz)] if e > b else []
def zstr(d, o):
    n = u32(d, o) & 0x3fffffff; p = u64(d, o+8)
    return d[p:p+n].decode('latin1') if n else ''
# property-name CRC32 -> name from SDK headers + reflection names in exe-ish sources
NAMES = {}
def add_names(text):
    for m in re.finditer(r'\b(m_[A-Za-z0-9_]+)\b', text): NAMES[zlib.crc32(m.group(1).encode())] = m.group(1)
_ID = os.environ.get('TEMP_IDENTS', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'exe_idents.txt'))   # (optional: identifiers, one per word)
if os.path.exists(_ID):
    for w in open(_ID).read().split():
        NAMES.setdefault(zlib.crc32(w.encode()), w)
for root in [r for r in os.environ.get('GLACIER_INCLUDE', '').split(':') if r]:   # (optional: Glacier SDK header dirs, for m_ names)
    for f in os.listdir(root): add_names(open(os.path.join(root, f), errors='ignore').read())
def ref_str(d, o):
    eid, ext, ei = u64(d, o), i32(d, o+8), i32(d, o+12)
    return f"ref(idx={ei}{'' if ext < 0 else f',ext={ext}'}{',exp='+zstr(d,o+16) if (u32(d,o+16)&0x3fffffff) else ''})"
def value(d, types, o):
    t = types[u64(d, o)] if u64(d, o) < len(types) else f'?{u64(d,o)}'; p = u64(d, o+8)
    if t == 'bool': v = d[p] != 0
    elif t in ('int32', 'uint32') or t.startswith('E'): v = i32(d, p)
    elif t == 'float32': v = round(f32(d, p), 4)
    elif t == 'ZString': v = zstr(d, p)
    elif t == 'SEntityTemplateReference': v = ref_str(d, p)
    elif t == 'TArray<SEntityTemplateReference>': v = [ref_str(d, x) for x in arr(d, p, 0x20)]
    elif t == 'ZRuntimeResourceID': v = f"res#{u32(d, p+4)}"
    elif t == 'SMatrix43': v = 'T(' + ','.join(f'{f32(d,p+0x24+4*k):.2f}' for k in range(3)) + ')'
    elif t == 'ZGameTime': v = u64(d, p)
    elif t == 'SVector3': v = tuple(round(f32(d, p + 4*k), 3) for k in range(3))
    else: v = f'<{t}>'
    return t, v
def props(d, types, o):
    out = []
    for p in arr(d, o, 0x18):
        pid = u32(d, p); t, v = value(d, types, p + 8)
        out.append((NAMES.get(pid, f'#{pid:08x}'), t, v))
    return out
def dump(temp_path, refs_path, names=None, hashnames=None):
    d, types = bin1(open(temp_path, 'rb').read())
    refs = [l.split()[0] for l in open(refs_path).read().split('\n') if l]
    subs = arr(d, 0x10, 0x70)
    print('subType', i32(d, 0), 'bp', i32(d, 4), 'root', i32(d, 8), 'subs', len(subs))
    for k, s in enumerate(subs):
        ti = i32(d, s + 0x20); fac = refs[ti] if 0 <= ti < len(refs) else ti
        fac = (hashnames or {}).get(fac, fac)
        nm = names[k] if names and k < len(names) else ''
        print(f"[{k}] {nm} parent={ref_str(d, s)} type={fac}")
        for n, t, v in props(d, types, s + 0x28): print(f"      {n} ({t}) = {v}")
        for n, t, v in props(d, types, s + 0x40): print(f"      post {n} ({t}) = {v}")

def tblu(path):
    d, types = bin1(open(path, 'rb').read())
    subs = arr(d, 0x08, 0xA8)
    names = [zstr(d, s + 0x38) for s in subs]
    ids = [u64(d, s + 0x28) for s in subs]
    out = {'names': names, 'ids': ids, 'pins': {}}
    for label, off in (('pins', 0x38), ('inFwd', 0x50), ('outFwd', 0x68)):
        lst = []
        for p in arr(d, off, 0x38):
            lst.append((i32(d, p), zstr(d, p + 8), i32(d, p + 4), zstr(d, p + 0x18)))
        out['pins'][label] = lst
    return out

def aliases(path):
    d, types = bin1(open(path, 'rb').read())
    subs = arr(d, 0x08, 0xA8)
    names = [zstr(d, s + 0x38) for s in subs]
    out = []
    for k, s in enumerate(subs):
        for a in arr(d, s + 0x48, 0x28):
            out.append((names[k], zstr(d, a), names[i32(d, a + 0x10)] if 0 <= i32(d, a + 0x10) < len(names) else i32(d, a+0x10), zstr(d, a + 0x18)))
    return out
