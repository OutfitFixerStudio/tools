"""aibz2.py: exact AIBZ (compiled behaviour tree, BIN1) decoder / encoder for HITMAN 3 (3.300).

Format (verified against the exe, see README.md):
  BIN1 header (16 B: 'BIN1', 00 08 01 00, BE u32 data size, 0), data, segments (0x12EBA5ED = relocations,
  sorted u32 offsets of every 8-byte pointer field; BIN1 null = -1 and is relocated too), raw trailer.
  data @0: tree root = BT_ConditionScope (0x28) + {ptr pEnd (patched by the installer 0x1404b1c10 to data+size),
           ptr refsBegin, ptr refsEnd} (refs = ZString[] of scene-reference names) = 0x40 B.
  BT_ConditionScope (0): u32 type, pad, ptr firstChild, ptr next, ptr condBegin, ptr condEnd   (0x28)
  BT_Match (2):          u32 type, pad, ptr next, ZString name                                 (0x20)
  BT_Sequence (3) / BT_Random (1): u32 type, pad, ptr itemsBegin, ptr itemsEnd (0x18); items = ptr[] (u32 count prefix)
  behaviours/commands (>=4): SBehavior_<Name> reflected struct (size/props from the exe's IClassType tables)
  conditions: SCondition_<Name> (SConditionBase{u32 type, u32 modifiers(bit0 negate, bit1 'soft'), var assignTo})
  'next' = pre-order successor after the node's subtree (the evaluator 0x1404abc50 has no backtracking).
  ZString = {u32 len|0x40000000, pad, ptr chars}; chars are preceded by u32 (len+1) and NUL-terminated.

Model: an ordered list of blocks (exact file order); every pointer is symbolic (target block id + delta).
Encoding re-lays the blocks, keeps each block's original leading pad bytes, recomputes every pointer and the
relocation table. Tree links (firstChild/next) are DERIVED from the tree structure when encoding and the
decoder checks that derived == stored, so structural edits (insertions) re-thread the tree correctly.

CLI:
  aibz2.py decode <in.AIBZ> <out.json>      structured JSON (diffable)
  aibz2.py text   <in.AIBZ> [out.txt]       readable tree text with block ids and anchors
  aibz2.py encode <in.json> <out.AIBZ>
  aibz2.py roundtrip <in.AIBZ>...           decode->encode, byte compare (also via JSON)
"""
import sys, struct, re, json, os, collections, copy

HERE = os.path.dirname(os.path.abspath(__file__))
TYPES = os.environ.get('AIBZ_TYPES', os.path.join(HERE, 'data', 'types.json'))   # (reflect.py output)
ZHMGEN = os.environ.get('ZHMGEN_H', 'ZHMTools/Libraries/ResourceLib/Src/Generated/HM3/ZHMGen.h')   # (ZHMTools checkout)
RELOC = 0x12EBA5ED
NULL = 0xFFFFFFFFFFFFFFFF


def _enums():
    src = open(ZHMGEN).read()
    out = {}
    for name in ('ECompiledBehaviorType', 'ECompiledConditionType', 'EAISharedEventType', 'EAIEventType',
                 'ESituationType', 'EAIGoal', 'EBehaviorTreeVariableType', 'ESituationJoinReason', 'EActorRank',
                 'EActorRole', 'EActorType', 'EKnownEntityType', 'EConversationID', 'EConversationRole',
                 'EGameTension', 'EAIModifiers', 'EAILegalType', 'EAccidentDeathContext', 'EAccidentScaleContext'):
        m = re.search(r'enum class ' + name + r'\b[^{]*\{(.*?)\};', src, re.S)
        if not m: continue
        d = {}
        for k, v in re.findall(r'(\w+) = (-?\d+)', m.group(1)):
            if re.search(r'_(BEGIN|END)$|_Invalid$|NumTypes', k) and int(v) in d: continue
            if re.search(r'_(BEGIN|END)$', k): d.setdefault(int(v), k); continue
            d[int(v)] = k if int(v) not in d or re.search(r'_(BEGIN|END)$', d[int(v)]) else d[int(v)]
        out[name] = d
    return out


ENUMS = _enums()
BT = ENUMS['ECompiledBehaviorType']
CT = ENUMS['ECompiledConditionType']
BT_ID = {v: k for k, v in BT.items()}
CT_ID = {v: k for k, v in CT.items()}
_T = json.load(open(TYPES))
FIELD_SIZES = {'int32': 4, 'uint32': 4, 'float32': 4, 'bool': 1, 'ZBehaviorTreeVariable': 8, '0x142377ec0': 16}
VARTYPE = {-1: 'Invalid', 0: 'Scene', 1: 'Ctx', 2: 'Dyn'}


def struct_of(kind, t):
    """(name, size, align, props) for a leaf behaviour / condition type id."""
    if kind == 'b':
        n = BT.get(t)
        s = _T.get('SBehavior_' + n[3:]) if n else None
    else:
        n = CT.get(t)
        s = _T.get('SCondition_' + n[3:]) if n else None
    if s is None:
        raise KeyError(f'no reflected struct for {kind}{t} {n}')
    props = sorted(s.get('props', []), key=lambda p: p['offset'])
    if kind == 'c':
        props = sorted(_T['SConditionBase']['props'], key=lambda p: p['offset']) + props
    return n, s['size'], s['align'], props


def ptype_name(p):
    t = p['type']
    return 'ZString' if t == '0x142377ec0' else t


class Block:
    __slots__ = ('id', 'kind', 'off', 'size', 'align', 'pad', 'raw', 'ptrs', 'info', 'phase')

    def __init__(self, kind, off, size, align=8):
        self.id = None; self.kind = kind; self.off = off; self.size = size; self.align = align
        self.pad = b''; self.raw = None; self.ptrs = {}; self.info = {}
        self.phase = 4 if kind in ('carr', 'iarr', 'zarr') else 0  # arrays: u32 count prefix, elements 8-aligned


class Tree:
    """decoded AIBZ"""

    def __init__(self):
        self.header = b''; self.segments = []; self.trailer = b''; self.blocks = []; self.root = None

    # ------------------------------------------------------------------ decode
    @classmethod
    def load(cls, path_or_bytes):
        b = open(path_or_bytes, 'rb').read() if isinstance(path_or_bytes, str) else path_or_bytes
        assert b[:4] == b'BIN1', 'not BIN1'
        t = cls()
        size = struct.unpack('>I', b[8:12])[0]
        t.header = b[:16]
        data = b[16:16 + size]
        o = 16 + size; relocs = []
        while o + 8 <= len(b):
            sid, ssz = struct.unpack_from('<II', b, o)
            if sid == 0 and ssz == 0 and not any(b[o:]):
                break
            seg = b[o + 8:o + 8 + ssz]
            t.segments.append([sid, seg])
            if sid == RELOC:
                n = struct.unpack_from('<I', seg)[0]
                relocs = list(struct.unpack_from(f'<{n}I', seg, 4))
            o += 8 + ssz
        t.trailer = b[o:]
        t._decode(data, relocs)
        return t

    def _decode(self, data, relocs):
        self.data = data
        R = set(relocs)
        self.relocs_in = relocs
        u32 = lambda o: struct.unpack_from('<I', data, o)[0]
        q = lambda o: struct.unpack_from('<Q', data, o)[0]
        at = {}  # off -> Block
        order = []
        pending_ptrs = []  # (block, field_off_in_block, target_off)

        def ptr(blk, fo):
            o = blk.off + fo
            assert o in R, f'pointer field {o:#x} not relocated'
            v = q(o)
            blk.ptrs[fo] = v  # resolved later to (block, delta)
            return None if v == NULL else v

        def new(kind, off, size, align=8):
            if off in at:
                return at[off], False
            blk = Block(kind, off, size, align); at[off] = blk; order.append(blk)
            return blk, True

        def zstring(blk, fo):
            n = u32(blk.off + fo)
            p = ptr(blk, fo + 8)
            if p is not None:
                strblk(p, n & 0x3fffffff)
            return (data[p:p + (n & 0x3fffffff)].decode('latin1') if p is not None else None)

        def strblk(p, n):
            blk, isnew = new('str', p - 4, 4 + n + 1, 4)
            if isnew:
                pre = u32(p - 4)
                assert pre == n + 1, f'string prefix {pre} != {n + 1} at {p:#x}'
                assert data[p + n] == 0
                blk.info = {'s': data[p:p + n].decode('latin1')}
            return blk

        def leafprops(blk, props, base=0):
            vals = {}
            for pr in props:
                fo = base + pr['offset']; tn = ptype_name(pr)
                if tn == 'ZString':
                    vals[pr['name']] = {'str': zstring(blk, fo)}
                elif tn == 'ZBehaviorTreeVariable':
                    vals[pr['name']] = {'var': [struct.unpack_from('<i', data, blk.off + fo)[0], u32(blk.off + fo + 4)]}
                elif tn == 'float32':
                    vals[pr['name']] = struct.unpack_from('<f', data, blk.off + fo)[0]
                elif tn == 'bool':
                    vals[pr['name']] = data[blk.off + fo]
                else:
                    vals[pr['name']] = struct.unpack_from('<i', data, blk.off + fo)[0]
            return vals

        def cond(p):
            t = u32(p)
            n, size, align, props = struct_of('c', t)
            blk, isnew = new('cond', p, size, align)
            if isnew:
                blk.info = {'type': n, 'v': leafprops(blk, props)}
            return blk

        def condarr(b_, e_):
            blk, isnew = new('carr', b_ - 4, e_ - b_ + 4, 8)
            if isnew:
                assert u32(b_ - 4) == (e_ - b_) // 8, f'carr count prefix at {b_ - 4:#x}'
                for i in range(4, e_ - b_ + 4, 8):
                    cond(ptr(blk, i))
            return blk

        def node(o):
            t = u32(o)
            if t == 0:
                size = 0x40 if o == 0 else 0x28
                blk, isnew = new('scope', o, size)
                if not isnew: return blk
                fc = ptr(blk, 8); nx = ptr(blk, 0x10); cb = ptr(blk, 0x18); ce = ptr(blk, 0x20)
                if o == 0:
                    ptr(blk, 0x28); rb = ptr(blk, 0x30); re_ = ptr(blk, 0x38)
                    if rb is not None:
                        ab, _ = new('zarr', rb - 4, re_ - rb + 4, 8)
                        assert u32(rb - 4) == (re_ - rb) // 16
                        ab.info = {'names': []}
                        for i in range(rb, re_, 16):
                            ab.info['names'].append(zstring(ab, i - rb + 4))
                if cb is not None:
                    condarr(cb, ce)
                kids = []
                c = fc
                while c is not None:
                    kb = node(c); kids.append(kb)
                    if kb.kind in ('scope', 'match'):
                        c2 = blk_next_raw(kb)
                        if c2 == nx: break
                        c = c2
                    else:
                        break
                blk.info = {'kids': kids}
                return blk
            if t == 2:
                blk, isnew = new('match', o, 0x20)
                if isnew:
                    ptr(blk, 8)
                    blk.info = {'name': zstring(blk, 0x10)}
                return blk
            if t in (1, 3):
                blk, isnew = new('seq' if t == 3 else 'rand', o, 0x18)
                if not isnew: return blk
                ib = ptr(blk, 8); ie = ptr(blk, 0x10)
                items = []
                if ib is not None:
                    ab, _ = new('iarr', ib - 4, ie - ib + 4, 8)
                    assert u32(ib - 4) == (ie - ib) // 8, f'iarr count prefix at {ib - 4:#x}'
                    for i in range(4, ie - ib + 4, 8):
                        items.append(node(ptr(ab, i)))
                    blk.info['arr'] = ab
                blk.info.update(items=items)
                return blk
            n, size, align, props = struct_of('b', t)
            blk, isnew = new('leaf', o, size, align)
            if isnew:
                blk.info = {'type': n, 'v': leafprops(blk, props)}
            return blk

        def blk_next_raw(kb):
            v = kb.ptrs[8 if kb.kind == 'match' else 0x10]
            return None if v == NULL else v

        self.root = node(0)
        # ---- order blocks by offset, compute pads, check coverage
        order.sort(key=lambda b: b.off)
        # leaves/conditions: the reflected struct size can exceed what the compiler allocated (runtime-only
        # trailing members, e.g. SBehavior_EscortOut 0x18 vs 0x10 in the file). Shrink to the next block,
        # never below the end of the last reflected property.
        self.shrunk = collections.Counter()
        for i, b in enumerate(order[:-1]):
            nx = order[i + 1].off
            if b.kind in ('leaf', 'cond') and b.off + b.size > nx:
                kind = 'b' if b.kind == 'leaf' else 'c'
                tid = struct.unpack_from('<I', data, b.off)[0]
                _, _, _, props = struct_of(kind, tid)
                ext = max([p['offset'] + FIELD_SIZES.get(p['type'], 4) for p in props] + [4])
                assert nx - b.off >= ext, f'{b.info.get("type")} @{b.off:#x}: room {nx - b.off:#x} < props {ext:#x}'
                self.shrunk[(b.info.get('type'), b.size, nx - b.off)] += 1
                b.size = nx - b.off
        pos = 0
        for i, b in enumerate(order):
            if b.off < pos:
                pv = order[i - 1]
                raise AssertionError(f"overlap at {b.off:#x} ({b.kind}) < {pos:#x}; prev {pv.kind} @{pv.off:#x} {pv.info.get('type')} size {pv.size:#x}")
            b.pad = data[pos:b.off]
            b.raw = data[b.off:b.off + b.size]
            b.id = i
            pos = b.off + b.size
        self.tail = data[pos:]
        self.blocks = order
        # resolve pointers to (block, delta)
        starts = [b.off for b in order]
        import bisect
        for b in order:
            for fo, v in list(b.ptrs.items()):
                if v == NULL:
                    b.ptrs[fo] = None; continue
                i = bisect.bisect_right(starts, v) - 1
                tb = order[i]
                assert tb.off <= v <= tb.off + tb.size, f'dangling ptr {v:#x}'
                b.ptrs[fo] = (tb, v - tb.off)
        # [begin, end) pairs: the end pointer belongs to the array block (delta = array size), not to the
        # block that happens to start right after it
        for b in order:
            pairs = [(0x18, 0x20)] if b.kind == 'scope' else [(8, 0x10)] if b.kind in ('seq', 'rand') else []
            if b.kind == 'scope' and b.off == 0: pairs.append((0x30, 0x38))
            for bf, ef in pairs:
                if b.ptrs.get(bf) is None: continue
                ab = b.ptrs[bf][0]; ev = q(b.off + ef)
                assert ab.off <= ev <= ab.off + ab.size, f'end pointer outside its array at {b.off + ef:#x}'
                b.ptrs[ef] = (ab, ev - ab.off)
        # every reloc must be a known pointer field
        known = {b.off + fo for b in order for fo in b.ptrs}
        extra = sorted(R - known)
        assert not extra, f'{len(extra)} relocations not explained, first {extra[:5]}'
        assert not any(set(relocs) ^ known), 'reloc set mismatch'
        # gaps: report
        self.gaps = [(b.off - len(b.pad), b.pad) for b in order if b.pad]
        # structural check: derived links == stored
        self.check_links()

    # ------------------------------------------------------------------ structure helpers
    def nodes_preorder(self):
        out = []

        def walk(b):
            out.append(b)
            if b.kind == 'scope':
                for k in b.info['kids']: walk(k)
            elif b.kind in ('seq', 'rand'):
                pass  # items are separate nodes laid out after the array; walked separately
        walk(self.root)
        return out

    def derived_links(self):
        """{scope/match block: (firstChild, next)} from the tree structure."""
        res = {}

        def walk(b, after):
            if b.kind == 'scope':
                kids = b.info['kids']
                res[b] = (kids[0] if kids else None, after)
                for i, k in enumerate(kids):
                    walk(k, kids[i + 1] if i + 1 < len(kids) else after)
            elif b.kind == 'match':
                res[b] = (None, after)
        walk(self.root, None)
        return res

    def check_links(self):
        bad = []
        for b, (fc, nx) in self.derived_links().items():
            if b.kind == 'scope':
                s_fc = b.ptrs[8]; s_nx = b.ptrs[0x10]
                if (s_fc[0] if s_fc else None) is not fc or (s_nx[0] if s_nx else None) is not nx:
                    bad.append(b)
            else:
                s_nx = b.ptrs[8]
                if (s_nx[0] if s_nx else None) is not nx:
                    bad.append(b)
        self.link_mismatch = bad
        assert not bad, f'{len(bad)} nodes whose stored links differ from the derived tree threading, first {bad[0].off:#x}'

    # ------------------------------------------------------------------ encode
    def encode(self, rethread=True):
        if rethread:
            for b, (fc, nx) in self.derived_links().items():
                if b.kind == 'scope':
                    b.ptrs[8] = (fc, 0) if fc else None
                    b.ptrs[0x10] = (nx, 0) if nx else None
                else:
                    b.ptrs[8] = (nx, 0) if nx else None
        # layout
        pos = 0
        for b in self.blocks:
            pad = b.pad
            if (pos + len(pad) + b.phase) % b.align:
                need = (-(pos + b.phase)) % b.align
                pad = bytes(need)
            b.off = pos + len(pad); b.pad = pad
            pos = b.off + b.size
        total = pos + len(self.tail)
        out = bytearray(total)
        relocs = []
        for b in self.blocks:
            out[b.off - len(b.pad):b.off] = b.pad
            out[b.off:b.off + b.size] = b.raw
            for fo, tgt in sorted(b.ptrs.items()):
                v = NULL if tgt is None else tgt[0].off + tgt[1]
                struct.pack_into('<Q', out, b.off + fo, v)
                relocs.append(b.off + fo)
        out[pos:] = self.tail
        relocs.sort()
        hdr = bytearray(self.header); struct.pack_into('>I', hdr, 8, total)
        res = bytearray(hdr) + out
        for sid, seg in self.segments:
            if sid == RELOC:
                seg = struct.pack('<I', len(relocs)) + struct.pack(f'<{len(relocs)}I', *relocs)
            res += struct.pack('<II', sid, len(seg)) + seg
        res += self.trailer
        return bytes(res)

    # ------------------------------------------------------------------ JSON (diffable) form
    def to_json(self):
        bl = []
        for b in self.blocks:
            d = {'id': b.id, 'kind': b.kind, 'align': b.align}
            if b.pad: d['pad'] = b.pad.hex()
            d['raw'] = b.raw.hex()
            if b.ptrs:
                d['ptrs'] = {str(fo): (None if t is None else [t[0].id, t[1]]) for fo, t in sorted(b.ptrs.items())}
            info = {}
            for k, v in b.info.items():
                if k == 'kids' or k == 'items': info[k] = [x.id for x in v]
                elif k == 'arr': info[k] = v.id
                else: info[k] = v
            if info: d['info'] = info
            bl.append(d)
        return {'format': 'aibz2/1', 'header': self.header.hex(), 'segments': [[s, '' if s == RELOC else g.hex()] for s, g in self.segments],
                'trailer': self.trailer.hex(), 'tail': self.tail.hex(), 'root': self.root.id, 'blocks': bl}

    @classmethod
    def from_json(cls, j):
        t = cls()
        t.header = bytes.fromhex(j['header']); t.trailer = bytes.fromhex(j['trailer']); t.tail = bytes.fromhex(j['tail'])
        t.segments = [[s, bytes.fromhex(g)] for s, g in j['segments']]
        blocks = []
        for d in j['blocks']:
            b = Block(d['kind'], 0, len(d['raw']) // 2, d['align'])
            b.id = d['id']; b.pad = bytes.fromhex(d.get('pad', '')); b.raw = bytes.fromhex(d['raw'])
            blocks.append(b)
        byid = {b.id: b for b in blocks}
        for d, b in zip(j['blocks'], blocks):
            b.ptrs = {int(fo): (None if v is None else (byid[v[0]], v[1])) for fo, v in d.get('ptrs', {}).items()}
            info = dict(d.get('info', {}))
            for k in ('kids', 'items'):
                if k in info: info[k] = [byid[x] for x in info[k]]
            if 'arr' in info: info['arr'] = byid[info['arr']]
            b.info = info
        t.blocks = blocks; t.root = byid[j['root']]
        return t

    # ------------------------------------------------------------------ text
    def text(self):
        out = []
        F = fmt_val

        def ptypes(b):
            tid = struct.unpack_from('<I', b.raw, 0)[0]
            return {p['name']: p['type'] for p in struct_of('b' if b.kind == 'leaf' else 'c', tid)[3]}

        def leafstr(b):
            v = b.info['v']; pt = ptypes(b)
            return b.info['type'][3:] + '(' + ', '.join(f'{k}={F(k, x, pt.get(k))}' for k, x in v.items()) + ')'

        def condstr(c):
            v = dict(c.info['v']); mod = v.pop('nConditionModifiers'); v.pop('eConditionType', None)
            a = v.pop('assignTo'); pt = ptypes(c)
            s = ('NOT ' if mod & 1 else '') + c.info['type'][3:] + '(' + ', '.join(f'{k}={F(k, x, pt.get(k))}' for k, x in v.items()) + ')'
            if a['var'][0] != -1: s += f' -> {F("assignTo", a)}'
            if mod & 2: s += ' [interrupt]'
            return s

        def walk(b, d):
            ind = '  ' * d
            if b.kind == 'scope':
                cs = b.ptrs.get(0x18)
                conds = []
                if cs:
                    arr = cs[0]
                    conds = [arr.ptrs[i][0] for i in sorted(arr.ptrs)]
                out.append(f'{ind}#{b.id} @{b.off:05x} IF ' + (' AND '.join(condstr(c) for c in conds) or 'true'))
                for k in b.info['kids']: walk(k, d + 1)
            elif b.kind == 'match':
                out.append(f'{ind}#{b.id} @{b.off:05x} SLOT[{b.info["name"]}]')
            elif b.kind in ('seq', 'rand'):
                out.append(f'{ind}#{b.id} @{b.off:05x} {"SEQUENCE" if b.kind == "seq" else "RANDOM"}')
                for k in b.info['items']: walk(k, d + 1)
            else:
                out.append(f'{ind}#{b.id} @{b.off:05x} {leafstr(b)}')
        walk(self.root, 0)
        return '\n'.join(out)


# reflected enum property types whose IType has no static name (resolved by usage)
UNNAMED_ENUMS = {'0x144626dc8': 'EGameTension', '0x1446339a0': 'EAIModifiers', '0x1446339b8': 'EAILegalType',
                 '0x1446339d0': 'EAccidentDeathContext', '0x144635158': 'EAccidentScaleContext'}


def fmt_val(k, x, tname=None):
    tname = UNNAMED_ENUMS.get(tname, tname)
    if isinstance(x, int) and tname in ENUMS:
        return ENUMS[tname].get(x, str(x))
    if isinstance(x, dict) and 'var' in x:
        t, i = x['var']
        return 'none' if t == -1 else f'{VARTYPE.get(t, t)}{i}'
    if isinstance(x, dict) and 'str' in x:
        return json.dumps(x['str'])
    if isinstance(x, float):
        return f'{x:g}f'
    return str(x)


def main(argv):
    cmd = argv[0]
    if cmd == 'decode':
        t = Tree.load(argv[1]); json.dump(t.to_json(), open(argv[2], 'w'), indent=1)
    elif cmd == 'text':
        t = Tree.load(argv[1]); s = t.text()
        if len(argv) > 2: open(argv[2], 'w').write(s + '\n')
        else: print(s)
    elif cmd == 'encode':
        t = Tree.from_json(json.load(open(argv[1]))); open(argv[2], 'wb').write(t.encode())
    elif cmd == 'roundtrip':
        ok = True
        for p in argv[1:]:
            b = open(p, 'rb').read()
            t = Tree.load(b)
            e1 = t.encode()
            t2 = Tree.from_json(json.loads(json.dumps(t.to_json())))
            e2 = t2.encode()
            r = (e1 == b, e2 == b)
            ok &= all(r)
            kinds = collections.Counter(x.kind for x in t.blocks)
            print(f'{os.path.basename(p)}: {len(b)} B, {len(t.blocks)} blocks {dict(kinds)}, relocs {len(t.relocs_in)}, '
                  f'gaps {len(t.gaps)} ({sum(len(g) for _, g in t.gaps)} B), tail {len(t.tail)} B -> '
                  f'direct {"IDENTICAL" if r[0] else "DIFF"}, via JSON {"IDENTICAL" if r[1] else "DIFF"}')
        return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
