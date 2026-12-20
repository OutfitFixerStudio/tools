"""aibb.py: exact codec for AIBB (SBehaviorTreeInfo, BIN1) resources.
SBehaviorTreeInfo {TArray<SBehaviorTreeEntityReference> m_references; TArray<SBehaviorTreeInputPinCondition> m_inputPinConditions}
SBehaviorTreeEntityReference {bool m_bList; ZString m_sName} (0x18); SBehaviorTreeInputPinCondition {ZString m_sName} (0x10).
BIN1 layout written by IOI's serializer (as observed): root (0x30), then for each array: pad to 8, u32 count right
before the elements, elements, then each element's string data (u32 len+1, chars, NUL), in order.
usage: aibb.py decode <in> [out.json] | encode <in.json> <out> | roundtrip <in>...
"""
import sys, struct, json

RELOC = 0x12EBA5ED


def decode(b):
    assert b[:4] == b'BIN1'
    size = struct.unpack('>I', b[8:12])[0]
    d = b[16:16 + size]
    o = 16 + size; segs = []
    while o + 8 <= len(b):
        sid, n = struct.unpack_from('<II', b, o)
        if sid == 0 and n == 0 and not any(b[o:]): break
        segs.append((sid, b[o + 8:o + 8 + n])); o += 8 + n
    q = lambda x: struct.unpack_from('<q', d, x)[0]

    def zs(x):
        n = struct.unpack_from('<I', d, x)[0] & 0x3fffffff; p = q(x + 8)
        return d[p:p + n].decode('latin1')

    def arr(x, esz, fn):
        bgn, end = q(x), q(x + 8)
        if bgn == -1: return []
        return [fn(e) for e in range(bgn, end, esz)]
    refs = arr(0, 0x18, lambda e: {'m_bList': bool(d[e]), 'm_sName': zs(e + 8)})
    pins = arr(0x18, 0x10, lambda e: {'m_sName': zs(e)})
    return {'header': b[:16].hex(), 'm_references': refs, 'm_inputPinConditions': pins,
            'segments': [s for s, _ in segs], 'trailer': b[o:].hex()}


def encode(j):
    out = bytearray(0x30); relocs = []
    strings = []  # (field offset, text)

    def put_arr(field, elems, esz, writer):
        if not elems:
            struct.pack_into('<qqq', out, field, -1, -1, -1); relocs.extend([field, field + 8, field + 0x10]); return
        while (len(out) + 4) % 8: out.append(0)
        out.extend(struct.pack('<I', len(elems)))
        base = len(out); out.extend(bytes(esz * len(elems)))
        struct.pack_into('<qqq', out, field, base, base + esz * len(elems), base + esz * len(elems))
        relocs.extend([field, field + 8, field + 0x10])
        local = []
        for i, e in enumerate(elems):
            writer(base + i * esz, e, local)
        for fo, s in local:
            while len(out) % 4: out.append(0)
            enc = s.encode('latin1')
            out.extend(struct.pack('<I', len(enc) + 1)); p = len(out); out.extend(enc + b'\0')
            struct.pack_into('<Iiq', out, fo, len(enc) | 0x40000000, 0, p); relocs.append(fo + 8)

    def w_ref(e, v, local):
        out[e] = 1 if v['m_bList'] else 0; local.append((e + 8, v['m_sName']))

    def w_pin(e, v, local):
        local.append((e, v['m_sName']))
    put_arr(0, j['m_references'], 0x18, w_ref)
    put_arr(0x18, j['m_inputPinConditions'], 0x10, w_pin)
    hdr = bytearray(bytes.fromhex(j['header'])); struct.pack_into('>I', hdr, 8, len(out))
    relocs.sort()
    res = bytes(hdr) + bytes(out)
    for sid in j['segments']:
        assert sid == RELOC
        seg = struct.pack('<I', len(relocs)) + struct.pack(f'<{len(relocs)}I', *relocs)
        res += struct.pack('<II', sid, len(seg)) + seg
    return res + bytes.fromhex(j['trailer'])


if __name__ == '__main__':
    c = sys.argv[1]
    if c == 'decode':
        j = decode(open(sys.argv[2], 'rb').read())
        s = json.dumps(j, indent=1)
        open(sys.argv[3], 'w').write(s) if len(sys.argv) > 3 else print(s)
    elif c == 'encode':
        open(sys.argv[3], 'wb').write(encode(json.load(open(sys.argv[2]))))
    elif c == 'roundtrip':
        ok = True
        for p in sys.argv[2:]:
            b = open(p, 'rb').read(); j = decode(b); e = encode(json.loads(json.dumps(j)))
            print(f'{p.split("/")[-1]}: {len(b)} B, refs {j["m_references"]}, pins {j["m_inputPinConditions"]} -> {"IDENTICAL" if e == b else "DIFF"}')
            ok &= e == b
        sys.exit(0 if ok else 1)
