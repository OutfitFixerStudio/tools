"""aibzpatch.py: anchored edits on a compiled behaviour tree (AIBZ), applied to the current vanilla file.

Patch file (JSON):
{
  "base": {"hash": "<resource hash>", "sha1": "<sha1 of the base file>"},      # optional; refuse other bases
  "edits": [ {op...}, ... ]                                         # applied in order
}
Anchors (never offsets). An anchor is a dict; all given keys must match; must resolve to exactly one node unless
"nth" is given:
  {"reason": "Escalating to combat from arrest"}      leaf whose ZString field (comment/a0/...) == text
  {"reason~": "Escalating to combat"}                  ... contains text
  {"slot": "BT_OVERRIDE"}                              BT_Match node
  {"leaf": "RenewGoal", "args": {"goalType": "AIG_Kill"}}   leaf by type + (subset of) arguments
  {"if": "IsSharedEventCurrent", "args": {"type": "AISET_Order_Escalate"}}  scope having such a condition
  {"seq": true}                                        a sequence
  {"if_all": [{"cond": "InSituation", "args": {...}}, {"cond": ...}]}  scope having all of these conditions
  + "within": <anchor>   restrict to that node's subtree;  "after_slot": "BT_OVERRIDE"  restrict to the
    priority band between that slot marker and the next one;  "up": n  then go to the n-th ancestor;
    "nth": k             pick the k-th match (pre-order) instead of requiring a unique match
Ops:
  {"op": "set", "at": A, "field": "goalType", "value": "AIG_InvestigateCautious"}    leaf field (in place if same size)
  {"op": "set_cond", "at": A, "cond": i | {"name":..,"args":..}, "field": "type", "value": "AISET_Order_StandDown"}
  {"op": "negate_cond", "at": A, "cond": i}
  {"op": "add_cond", "at": A(scope), "cond": CONDSPEC}           AND another term (re-serialises)
  {"op": "remove_cond", "at": A(scope), "cond": i}
  {"op": "insert", "at": A, "where": "before"|"after"|"first"|"last", "node": NODESPEC}
         before/after: sibling of A (in a scope or a sequence); first/last: child of scope/sequence A
  {"op": "delete", "at": A}
NODESPEC: {"if": [CONDSPEC...], "then": [NODESPEC...]} | {"slot": "NAME"} | {"seq": [NODESPEC...]}
          | {"leaf": "RenewGoal", "args": {"entity": "Ctx1", "goalType": "AIG_Kill", "comment": "..."}}
CONDSPEC: {"cond": "IsSharedEventCurrent", "args": {"entity": "Dyn0", "type": "AISET_Order_Escalate"},
           "not": false, "interrupt": false, "assignTo": "none"}
Values: variables "Dyn<i>" / "Ctx<i>" / "Scene<i>" / "none"; enum names; numbers; strings for ZString fields.

usage: aibzpatch.py apply <base.AIBZ> <patch.json> <out.AIBZ> [--text out.txt]
"""
import sys, os, json, struct, hashlib, copy
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from aibz2 import Tree, Block, struct_of, ptype_name, ENUMS, BT_ID, CT_ID, UNNAMED_ENUMS, FIELD_SIZES

VARS = {'Scene': 0, 'Ctx': 1, 'Dyn': 2}


class PatchError(Exception):
    pass


class Editor:
    def __init__(self, tree):
        self.t = tree
        self.next_id = max(b.id for b in tree.blocks) + 1
        self._index()

    # ---------------------------------------------------------------- structure
    def _index(self):
        self.parent = {}
        self.pre = []

        def walk(b, p):
            self.parent[b] = p; self.pre.append(b)
            for k in self.children(b): walk(k, b)
        walk(self.t.root, None)

    @staticmethod
    def children(b):
        if b.kind == 'scope': return b.info['kids']
        if b.kind in ('seq', 'rand'): return b.info['items']
        return []

    def subtree(self, b):
        out = [b]
        for k in self.children(b): out += self.subtree(k)
        return out

    def owned(self, b):
        """node blocks + arrays/conds/strings only reachable from this node (not via tree links)"""
        res = []
        for n in self.subtree(b):
            res.append(n)
            for fo, tg in n.ptrs.items():
                if tg is None: continue
                if n.kind == 'scope' and fo in (8, 0x10): continue
                if n.kind == 'match' and fo == 8: continue
                if n.kind in ('seq', 'rand') and fo in (8, 0x10):
                    res.append(tg[0]); continue
                res.append(tg[0])
                if tg[0].kind == 'carr':
                    for _, c in tg[0].ptrs.items():
                        res.append(c[0])
                        for _, s in c[0].ptrs.items():
                            if s: res.append(s[0])
        seen = set(); out = []
        for x in res:
            if id(x) not in seen: seen.add(id(x)); out.append(x)
        return out

    # ---------------------------------------------------------------- values
    def _ptypes(self, kind, tid):
        return struct_of(kind, tid)[3]

    def parse_value(self, ptype, v):
        tn = UNNAMED_ENUMS.get(ptype, ptype)
        if tn == 'ZBehaviorTreeVariable':
            if v in (None, 'none'): return (-1, 0)
            for k, n in VARS.items():
                if isinstance(v, str) and v.startswith(k) and v[len(k):].isdigit(): return (n, int(v[len(k):]))
            raise PatchError(f'bad variable {v!r}')
        if tn in ENUMS and isinstance(v, str):
            inv = {n: k for k, n in ENUMS[tn].items()}
            if v not in inv: raise PatchError(f'{v!r} is not a {tn}')
            return inv[v]
        return v

    def write_field(self, b, prop, value):
        """write one reflected property into b.raw (+ string block handling). returns True if same-size."""
        kind = 'b' if b.kind == 'leaf' else 'c'
        tn = ptype_name(prop); fo = prop['offset']
        raw = bytearray(b.raw)
        v = self.parse_value(prop['type'], value)
        if tn == 'ZString':
            self._set_zstring(b, raw, fo, value)
        elif tn == 'ZBehaviorTreeVariable':
            struct.pack_into('<iI', raw, fo, *v)
        elif tn == 'float32':
            struct.pack_into('<f', raw, fo, float(v))
        elif tn == 'bool':
            raw[fo] = 1 if v else 0
        else:
            struct.pack_into('<i', raw, fo, int(v))
        b.raw = bytes(raw)
        b.info.setdefault('v', {})[prop['name']] = ({'str': value} if tn == 'ZString' else {'var': list(v)} if tn == 'ZBehaviorTreeVariable' else v)

    def _set_zstring(self, b, raw, fo, text):
        enc = text.encode('latin1')
        struct.pack_into('<Ii', raw, fo, len(enc) | 0x40000000, 0)
        old = b.ptrs.get(fo + 8)
        if old is not None:
            sb = old[0]
        else:
            sb = self._new('str', 4, align=4)
            self._place([sb], after=b)
        sb.raw = struct.pack('<I', len(enc) + 1) + enc + b'\0'; sb.size = len(sb.raw); sb.info = {'s': text}
        b.ptrs[fo + 8] = (sb, 4)

    # ---------------------------------------------------------------- block creation / placement
    def _new(self, kind, size, align=8):
        b = Block(kind, 0, size, align); b.id = self.next_id; self.next_id += 1
        b.raw = bytes(size); b.pad = b''
        return b

    def _place(self, blocks, after=None, before=None):
        L = self.t.blocks
        if after is not None:
            i = L.index(after) + 1
        else:
            i = L.index(before)
        L[i:i] = blocks

    def make_cond(self, spec):
        name = spec['cond']; tid = CT_ID.get('CT_' + name)
        if tid is None: raise PatchError(f'unknown condition {name}')
        n, size, align, props = struct_of('c', tid)
        c = self._new('cond', size, align)
        raw = bytearray(size)
        mod = (1 if spec.get('not') else 0) | (2 if (spec.get('interrupt') or spec.get('soft')) else 0)
        struct.pack_into('<II', raw, 0, tid, mod)
        a = self.parse_value('ZBehaviorTreeVariable', spec.get('assignTo', 'none'))
        struct.pack_into('<iI', raw, 8, *a)
        c.raw = bytes(raw); c.info = {'type': n, 'v': {}}
        pmap = {p['name']: p for p in props}
        for k, v in spec.get('args', {}).items():
            if k not in pmap: raise PatchError(f'{name} has no field {k}; fields {list(pmap)}')
            self.write_field(c, pmap[k], v)
        return c

    def make_node(self, spec, extra):
        """returns (node block, [node blocks in pre-order], [aux blocks]); extra collects strings etc."""
        if 'if' in spec:
            s = self._new('scope', 0x28); s.raw = struct.pack('<I', 0) + bytes(0x24)
            conds = [self.make_cond(c) for c in spec['if']]
            nodes = [s]; aux = []
            kids = []
            for k in spec.get('then', []):
                kb, kn, ka = self.make_node(k, extra); kids.append(kb); nodes += kn; aux += ka
            s.info = {'kids': kids}
            s.ptrs = {8: None, 0x10: None, 0x18: None, 0x20: None}
            if conds:
                arr = self._carr(s, conds); aux += [arr] + conds
            return s, nodes, aux
        if 'slot' in spec:
            m = self._new('match', 0x20); raw = bytearray(0x20); struct.pack_into('<I', raw, 0, 2); m.raw = bytes(raw)
            m.ptrs = {8: None}; m.info = {'name': spec['slot']}
            sb = self._new('str', 4, 4); raw = bytearray(m.raw)
            enc = spec['slot'].encode()
            struct.pack_into('<Ii', raw, 0x10, len(enc) | 0x40000000, 0); m.raw = bytes(raw)
            sb.raw = struct.pack('<I', len(enc) + 1) + enc + b'\0'; sb.size = len(sb.raw); sb.info = {'s': spec['slot']}
            m.ptrs[0x18] = (sb, 4)
            return m, [m], [sb]
        if 'seq' in spec:
            s = self._new('seq', 0x18); s.raw = struct.pack('<I', 3) + bytes(0x14)
            items = []; nodes = [s]; aux = []
            arr = self._new('iarr', 4); arr.phase = 4
            nodes.append(arr)
            for k in spec['seq']:
                kb, kn, ka = self.make_node(k, extra); items.append(kb); nodes += kn; aux += ka
            s.info = {'items': items, 'arr': arr}
            self._rebuild_iarr(s)
            return s, nodes, aux
        if 'leaf' in spec:
            tid = BT_ID.get('BT_' + spec['leaf'])
            if tid is None: raise PatchError(f'unknown behaviour {spec["leaf"]}')
            n, size, align, props = struct_of('b', tid)
            lb = self._new('leaf', size, align)
            lb.raw = struct.pack('<I', tid) + bytes(size - 4); lb.info = {'type': n, 'v': {}}
            pmap = {p['name']: p for p in props}
            aux = []
            for k, v in spec.get('args', {}).items():
                if k not in pmap: raise PatchError(f'{n} has no field {k}; fields {list(pmap)}')
                if ptype_name(pmap[k]) == 'ZString':
                    raw = bytearray(lb.raw); enc = v.encode('latin1')
                    struct.pack_into('<Ii', raw, pmap[k]['offset'], len(enc) | 0x40000000, 0); lb.raw = bytes(raw)
                    sb = self._new('str', 4, 4)
                    sb.raw = struct.pack('<I', len(enc) + 1) + enc + b'\0'; sb.size = len(sb.raw); sb.info = {'s': v}
                    lb.ptrs[pmap[k]['offset'] + 8] = (sb, 4); aux.append(sb)
                    lb.info['v'][k] = {'str': v}
                else:
                    self.write_field(lb, pmap[k], v)
            # ZString fields not given: IOI writes "" with a real (empty) string; do the same
            for p in props:
                if ptype_name(p) == 'ZString' and p['offset'] + 8 not in lb.ptrs:
                    raw = bytearray(lb.raw); struct.pack_into('<Ii', raw, p['offset'], 0x40000000, 0); lb.raw = bytes(raw)
                    sb = self._new('str', 5, 4); sb.raw = struct.pack('<I', 1) + b'\0'; sb.size = 5; sb.info = {'s': ''}
                    lb.ptrs[p['offset'] + 8] = (sb, 4); aux.append(sb)
            return lb, [lb], aux
        raise PatchError(f'bad node spec {spec}')

    def _carr(self, scope, conds):
        arr = scope.ptrs.get(0x18)
        arr = arr[0] if arr else self._new('carr', 4)
        arr.phase = 4
        arr.raw = struct.pack('<I', len(conds)) + bytes(8 * len(conds)); arr.size = len(arr.raw)
        arr.ptrs = {4 + 8 * i: (c, 0) for i, c in enumerate(conds)}
        scope.ptrs[0x18] = (arr, 4); scope.ptrs[0x20] = (arr, arr.size)
        return arr

    def _rebuild_iarr(self, s):
        arr = s.info['arr']; items = s.info['items']
        arr.raw = struct.pack('<I', len(items)) + bytes(8 * len(items)); arr.size = len(arr.raw)
        arr.ptrs = {4 + 8 * i: (c, 0) for i, c in enumerate(items)}
        s.ptrs[8] = (arr, 4); s.ptrs[0x10] = (arr, arr.size)

    def scope_conds(self, s):
        cs = s.ptrs.get(0x18)
        if not cs: return []
        arr = cs[0]
        return [arr.ptrs[k][0] for k in sorted(arr.ptrs)]

    # ---------------------------------------------------------------- anchors
    def resolve(self, a):
        cands = self.pre
        if 'within' in a:
            w = self.resolve(a['within']); cands = self.subtree(w)
        if 'after_slot' in a:  # nodes between that slot marker and the next slot marker (pre-order)
            ms = [i for i, b in enumerate(self.pre) if b.kind == 'match']
            st = [i for i in ms if self.pre[i].info['name'] == a['after_slot']]
            if len(st) != 1: raise PatchError(f'slot {a["after_slot"]} found {len(st)} times')
            depth = lambda x: 0 if self.parent[x] is None else 1 + depth(self.parent[x])
            d0 = depth(self.pre[st[0]])
            nx = [i for i in ms if i > st[0] and depth(self.pre[i]) <= d0]  # nested slots (combat) do not end the band
            region = set(id(b) for b in self.pre[st[0] + 1:(nx[0] if nx else len(self.pre))])
            cands = [b for b in cands if id(b) in region]
        res = [b for b in cands if self._match(b, a)]
        if 'nth' in a:
            if a['nth'] >= len(res): raise PatchError(f'anchor {a}: only {len(res)} matches')
            res = [res[a['nth']]]
        if len(res) != 1:
            raise PatchError(f'anchor {json.dumps(a)} matched {len(res)} nodes (need exactly 1)' +
                             (': ' + ', '.join(f'#{b.id}' for b in res[:8]) if res else ''))
        b = res[0]
        for _ in range(a.get('up', 0)):
            b = self.parent[b]
            if b is None: raise PatchError(f'anchor {a}: up past root')
        return b

    def _args_match(self, blk, args):
        v = blk.info.get('v', {})
        kind = 'b' if blk.kind == 'leaf' else 'c'
        props = {p['name']: p for p in struct_of(kind, struct.unpack_from('<I', blk.raw)[0])[3]}
        for k, want in args.items():
            if k not in v: return False
            have = v[k]
            if isinstance(have, dict) and 'var' in have:
                if tuple(have['var']) != self.parse_value('ZBehaviorTreeVariable', want): return False
            elif isinstance(have, dict) and 'str' in have:
                if have['str'] != want: return False
            else:
                try:
                    if have != self.parse_value(props[k]['type'], want): return False
                except PatchError:
                    return False
        return True

    def _match(self, b, a):
        if 'reason' in a or 'reason~' in a:
            if b.kind != 'leaf': return False
            strs = [x['str'] for x in b.info['v'].values() if isinstance(x, dict) and 'str' in x and x['str'] is not None]
            if 'reason' in a and a['reason'] not in strs: return False
            if 'reason~' in a and not any(a['reason~'] in s for s in strs): return False
        if 'slot' in a and not (b.kind == 'match' and b.info['name'] == a['slot']): return False
        if 'leaf' in a:
            if b.kind != 'leaf' or b.info['type'] != 'BT_' + a['leaf']: return False
            if not self._args_match(b, a.get('args', {})): return False
        if 'if' in a:
            if b.kind != 'scope': return False
            if not any(c.info['type'] == 'CT_' + a['if'] and self._args_match(c, a.get('args', {})) for c in self.scope_conds(b)):
                return False
        if 'if_all' in a:
            if b.kind != 'scope': return False
            cs = self.scope_conds(b)
            for want in a['if_all']:
                if not any(c.info['type'] == 'CT_' + want['cond'] and self._args_match(c, want.get('args', {})) for c in cs):
                    return False
        if a.get('seq') and b.kind != 'seq': return False
        return True

    def _cond_index(self, s, sel):
        conds = self.scope_conds(s)
        if isinstance(sel, int): return sel
        for i, c in enumerate(conds):
            if c.info['type'] == 'CT_' + sel['name'] and self._args_match(c, sel.get('args', {})): return i
        raise PatchError(f'no condition {sel} on #{s.id}')

    # ---------------------------------------------------------------- ops
    def apply(self, e):
        op = e['op']
        if op == 'set':
            b = self.resolve(e['at'])
            if b.kind != 'leaf': raise PatchError('set needs a behaviour/command node')
            props = {p['name']: p for p in struct_of('b', struct.unpack_from('<I', b.raw)[0])[3]}
            if e['field'] not in props: raise PatchError(f'{b.info["type"]} has no field {e["field"]}; fields {list(props)}')
            self.write_field(b, props[e['field']], e['value'])
        elif op in ('set_cond', 'negate_cond', 'remove_cond'):
            s = self.resolve(e['at']); i = self._cond_index(s, e['cond']); conds = self.scope_conds(s); c = conds[i]
            if op == 'set_cond':
                props = {p['name']: p for p in struct_of('c', struct.unpack_from('<I', c.raw)[0])[3]}
                self.write_field(c, props[e['field']], e['value'])
            elif op == 'negate_cond':
                raw = bytearray(c.raw); raw[4] ^= 1; c.raw = bytes(raw)
            else:
                conds.pop(i); self._drop([c])
                if conds: self._carr(s, conds)
                else:
                    arr = s.ptrs[0x18][0]; s.ptrs[0x18] = None; s.ptrs[0x20] = None; self._drop([arr])
        elif op == 'add_cond':
            s = self.resolve(e['at']); conds = self.scope_conds(s)
            c = self.make_cond(e['cond'])
            had = bool(conds)
            arr = self._carr(s, conds + [c])
            if not had: self._place([arr], after=s)
            self._place([c], after=arr)
        elif op == 'insert':
            a = self.resolve(e['at']); where = e.get('where', 'after')
            nb, nodes, aux = self.make_node(e['node'], None)
            if where in ('first', 'last'):
                par, lst = a, self.children(a)
                idx = 0 if where == 'first' else len(lst)
            else:
                par = self.parent[a]
                if par is None: raise PatchError('cannot insert a sibling of the root')
                lst = self.children(par); idx = lst.index(a) + (1 if where == 'after' else 0)
            if par.kind not in ('scope', 'seq'): raise PatchError(f'#{par.id} cannot have children')
            # layout: node blocks go right after the previous sibling's whole subtree (or after the parent),
            # so that every scope's descendants stay inside [firstChild, next) as the evaluator assumes
            if idx == 0:
                anchor = par.info['arr'] if par.kind == 'seq' else par
            else:
                prev_owned = self.owned(lst[idx - 1]); L = self.t.blocks
                anchor = max(prev_owned, key=lambda x: L.index(x))
            self._place(nodes + aux, after=anchor)
            lst.insert(idx, nb)
            if par.kind == 'seq': self._rebuild_iarr(par)
            if par.kind == 'scope' and nb.kind == 'leaf' and idx < len(lst) - 1:
                raise PatchError('a behaviour before another sibling would make the later siblings unreachable')
        elif op == 'delete':
            b = self.resolve(e['at']); par = self.parent[b]
            if par is None: raise PatchError('cannot delete the root')
            lst = self.children(par); lst.remove(b)
            self._drop(self.owned(b))
            if par.kind == 'seq': self._rebuild_iarr(par)
        else:
            raise PatchError(f'unknown op {op}')
        self._index()

    def _drop(self, blocks):
        ids = {id(x) for x in blocks}
        self.t.blocks = [x for x in self.t.blocks if id(x) not in ids]


def apply_patch(base_bytes, patch, log=print):
    base = patch.get('base', {})
    if 'sha1' in base:
        h = hashlib.sha1(base_bytes).hexdigest()
        if not h.startswith(base['sha1']):
            raise PatchError(f'base sha1 {h[:12]} != {base["sha1"]} (game updated? re-check the anchors)')
    t = Tree.load(base_bytes)
    ed = Editor(t)
    for i, e in enumerate(patch['edits']):
        ed.apply(e)
        log(f'  edit {i}: {e["op"]} ok')
    return t.encode()


if __name__ == '__main__':
    if sys.argv[1] == 'apply':
        base = open(sys.argv[2], 'rb').read(); patch = json.load(open(sys.argv[3]))
        out = apply_patch(base, patch)
        open(sys.argv[4], 'wb').write(out)
        t2 = Tree.load(out)  # strict re-decode: relocations, coverage, threading
        print(f'wrote {sys.argv[4]}: {len(out)} B ({len(out) - len(base):+d}), re-decoded cleanly: {len(t2.blocks)} blocks')
        if '--text' in sys.argv:
            open(sys.argv[sys.argv.index('--text') + 1], 'w').write(t2.text() + '\n')
