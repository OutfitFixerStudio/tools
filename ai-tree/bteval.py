"""bteval.py: offline evaluator for compiled HITMAN 3 behaviour trees (AIBZ), decoded exactly by aibz2.

It mirrors the game's evaluator (0x1404abc50, see README.md):
  * pre-order walk of the threaded tree;
  * scope: conditions left to right, short-circuit; modifier bit0 = NOT; pass -> first child (or next), fail -> next;
  * sticky rule: if a scope fails on a condition WITHOUT the interrupt bit (0x2) and the actor's current behaviour
    node lies inside that scope, the walk goes down the path to the current node (0x1404ac130); nested scopes on
    the path are re-checked (0x1404b1440) and only a failing [interrupt] condition aborts. Reaching the node means
    "keep running the current behaviour";
  * match (slot) node: if a promoted behaviour fills that slot -> it wins; otherwise next;
  * sequence / leaf -> that is the result.
Variables are entity SETS (Scene0-63, Ctx0-63, Dyn0-63). Context init (0x1404b14e0): Dyn0 = self, Dyn1 = Hitman,
Dyn2 = known entities in sight, Dyn3 = seen recently, Dyn4 = current sound sources. A condition filters the set of
its first variable argument per entity; the passing entities are assigned to assignTo.

Condition values come from a facts file (JSON):
  {
    "vars":    {"Dyn0": ["me"], "Dyn1": ["hm"], "Dyn2": ["hm"]},        # initial sets (Dyn0/Dyn1 default me/hm)
    "facts":   [["IsSharedEventCurrent(entity=hm, type=AISET_Surrendering)", true],
                ["HasGoal(type=AIG_Arrest)", ["hm"]],                     # producers return an entity list
                ["IsOfActorType(entity=me, type=eAT_Guard)", true],
                ["IsCurrent(entity=hm, type=AIET_InSight*", true]],      # fnmatch patterns, first match wins
    "slots":   {"BT_OVERRIDE": "NpcHold placed behaviour"},              # promoted behaviours by m_sMatch
    "current": "StandOffArrest(*",                                        # optional current behaviour: #id, @off or a
                                                                          # pattern matching exactly one leaf
    "default": false,
    "include": ["common-guard.json"]                                    # fact lists appended after "facts"
  }
A fact key is matched (fnmatch) against the condition signature in which every variable argument is replaced by the
entity being tested (first var argument) or by the '|'-joined set (other var arguments), e.g.
"MaxDistance(a0=me, a1=hm, a2=10f)". It is also tried against the raw signature ("...(entity=Dyn0, ...)").
Conditions no fact matches take "default" (false) and are listed at the end, so a scenario can be completed.

usage: bteval.py <tree.AIBZ> <facts.json> [-v] [--all]
  -v      print every visited scope with the condition that decided it
  --all   also list every condition value used (the scenario's full assumption set)
"""
import fnmatch
import json
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aibz2  # noqa: E402

VT = {0: 'Scene', 1: 'Ctx', 2: 'Dyn'}


def var_name(v):
    t, i = v['var']
    return None if t == -1 else f'{VT.get(t, t)}{i}'


class Eval:
    def __init__(self, tree, facts):
        self.t = tree
        self.facts = facts.get('facts', [])
        self.slots = facts.get('slots', {})
        self.default = facts.get('default', False)
        self.vars = {'Dyn0': ['me'], 'Dyn1': ['hm']}
        self.vars.update({k: list(v) for k, v in facts.get('vars', {}).items()})
        self.links = tree.derived_links()
        self.parent = {}
        self._index()
        cur = facts.get('current')
        self.current = self._find(cur) if cur else None
        self.unknown = {}
        self.used = {}
        self.trace = []

    # ------------------------------------------------------------------ structure
    def _index(self):
        self.byid = {}

        def walk(b, p):
            self.byid[b.id] = b
            self.parent[b] = p
            for k in b.info.get('kids', []) if b.kind == 'scope' else b.info.get('items', []) if b.kind in ('seq', 'rand') else []:
                walk(k, b)
        walk(self.t.root, None)

    def _find(self, ref):
        if not ref.startswith(('#', '@')):  # a leaf pattern, e.g. "StandOffArrest(*": must match exactly one leaf
            hits = [b for b in self.byid.values() if b.kind == 'leaf' and fnmatch.fnmatchcase(describe(self, b), ref)]
            if len(hits) != 1:
                raise KeyError(f'current {ref!r} matches {len(hits)} leaves')
            return hits[0]
        if ref.startswith('#'):
            return self.byid[int(ref[1:])]
        off = int(ref.lstrip('@'), 16)
        for b in self.byid.values():
            if b.off == off:
                return b
        raise KeyError(ref)

    def ancestors(self, b):
        out = []
        while b is not None:
            out.append(b)
            b = self.parent[b]
        return out[::-1]

    def conds(self, scope):
        cs = scope.ptrs.get(0x18)
        if not cs:
            return []
        arr = cs[0]
        return [arr.ptrs[i][0] for i in sorted(arr.ptrs)]

    # ------------------------------------------------------------------ conditions
    def ptypes(self, b):
        tid = struct.unpack_from('<I', b.raw, 0)[0]
        return {p['name']: p['type'] for p in aibz2.struct_of('b' if b.kind == 'leaf' else 'c', tid)[3]}

    def sig(self, c, subst=None):
        v = dict(c.info['v'])
        for k in ('nConditionModifiers', 'eConditionType', 'assignTo'):
            v.pop(k, None)
        pt = self.ptypes(c)
        parts = []
        for k, x in v.items():
            if subst is not None and isinstance(x, dict) and 'var' in x:
                parts.append(f'{k}={subst.get(var_name(x), var_name(x))}')
            else:
                parts.append(f'{k}={aibz2.fmt_val(k, x, pt.get(k))}')
        return c.info['type'][3:] + '(' + ', '.join(parts) + ')'

    def lookup(self, sigs):
        for key, val in self.facts:
            for s in sigs:
                if fnmatch.fnmatchcase(s, key):
                    return True, val
        return False, None

    def eval_cond(self, c):
        """returns (bool result after NOT, interrupt flag, description)."""
        v = c.info['v']
        mod = v['nConditionModifiers']
        varargs = [(k, x) for k, x in v.items() if isinstance(x, dict) and 'var' in x and k != 'assignTo' and var_name(x)]
        joined = {n: '|'.join(self.vars.get(n, [])) or '{}' for n in (var_name(x) for _, x in varargs)}
        raw = self.sig(c)
        if varargs:
            first = var_name(varargs[0][1])
            inp = self.vars.get(first, [])
            passed = []
            for e in inp:
                s = dict(joined); s[first] = e
                sg = self.sig(c, s)
                hit, val = self.lookup([sg, raw])
                if not hit:
                    val = self.default; self.unknown[sg] = self.unknown.get(sg, 0) + 1
                self.used[sg] = val
                if isinstance(val, list):
                    passed.extend(x for x in val if x not in passed)
                elif val and e not in passed:
                    passed.append(e)
            res = bool(passed)
            out = passed
            desc = self.sig(c, joined)
        else:
            hit, val = self.lookup([raw])
            if not hit:
                val = self.default; self.unknown[raw] = self.unknown.get(raw, 0) + 1
            self.used[raw] = val
            out = list(val) if isinstance(val, list) else []
            res = bool(val)
            desc = raw
        if mod & 1:
            res = not res
        else:
            a = var_name(v['assignTo'])
            if a and res:
                self.vars[a] = out if out else self.vars.get(a, [])
        if not (mod & 1):
            a = var_name(v['assignTo'])
            if a:
                desc += f' -> {a}={"|".join(self.vars.get(a, [])) or "{}"}'
        return res, bool(mod & 2), ('NOT ' if mod & 1 else '') + desc + (' [interrupt]' if mod & 2 else '')

    def eval_scope(self, s):
        for c in self.conds(s):
            r, intr, d = self.eval_cond(c)
            if not r:
                return False, intr, d
        return True, False, None

    # ------------------------------------------------------------------ walk
    def inside(self, node, scope):
        return node is not None and scope in self.ancestors(node)[:-1]

    def keep_current(self, scope):
        path = self.ancestors(self.current)
        i = path.index(scope)
        for b in path[i + 1:-1]:
            if b.kind == 'scope':
                for c in self.conds(b):
                    r, intr, d = self.eval_cond(c)
                    if not r and intr:
                        self.trace.append(f'      keep-current aborted at #{b.id}: {d}')
                        return False
            elif b.kind == 'match' and b.info['name'] not in self.slots:
                return False
        return True

    def run(self, verbose=False):
        node = self.t.root
        while node is not None:
            fc, nx = self.links.get(node, (None, None))
            depth = len(self.ancestors(node)) - 1
            ind = '  ' * depth
            if node.kind == 'scope':
                ok, intr, why = self.eval_scope(node)
                if ok:
                    if verbose: self.trace.append(f'{ind}#{node.id} @{node.off:05x} PASS')
                    node = fc or nx
                    continue
                if verbose: self.trace.append(f'{ind}#{node.id} @{node.off:05x} FAIL on {why}')
                if self.current is not None and not intr and self.inside(self.current, node):
                    if self.keep_current(node):
                        return ('keep', self.current, node)
                node = nx
            elif node.kind == 'match':
                name = node.info['name']
                if name in self.slots:
                    return ('slot', node, self.slots[name])
                if verbose: self.trace.append(f'{ind}#{node.id} @{node.off:05x} SLOT[{name}] empty')
                node = nx
            else:
                return ('node', node, None)
        return ('none', None, None)


def describe(ev, b):
    if b.kind in ('seq', 'rand'):
        return 'SEQUENCE[' + '; '.join(describe(ev, k) for k in b.info['items']) + ']'
    v = b.info['v']; pt = ev.ptypes(b)
    return b.info['type'][3:] + '(' + ', '.join(f'{k}={aibz2.fmt_val(k, x, pt.get(k))}' for k, x in v.items()) + ')'


def path_text(ev, b):
    out = []
    for a in ev.ancestors(b):
        if a.kind == 'scope':
            cs = ev.conds(a)
            out.append(f'#{a.id} @{a.off:05x} IF ' + (' AND '.join(condtext(ev, c) for c in cs) if cs else 'true'))
    return out


def condtext(ev, c):
    v = c.info['v']; mod = v['nConditionModifiers']; a = var_name(v['assignTo'])
    return ('NOT ' if mod & 1 else '') + ev.sig(c) + (f' -> {a}' if a else '') + (' [interrupt]' if mod & 2 else '')


def main(argv):
    if len(argv) < 2:
        print(__doc__); return 2
    tree = aibz2.Tree.load(argv[0])
    facts = json.load(open(argv[1]))
    for inc in facts.get('include', []):  # included fact lists come after the scenario's own facts
        facts.setdefault('facts', []).extend(json.load(open(os.path.join(os.path.dirname(argv[1]), inc))))
    ev = Eval(tree, facts)
    kind, node, extra = ev.run(verbose='-v' in argv)
    print(f'# scenario: {facts.get("name", os.path.basename(argv[1]))}')
    if facts.get('note'): print(f'# {facts["note"]}')
    if '-v' in argv:
        print('## trace'); print('\n'.join(ev.trace))
    print('## result')
    if kind == 'node':
        print(f'behaviour node #{node.id} @{node.off:05x}: {describe(ev, node)}')
        print('path:'); print('\n'.join('  ' + p for p in path_text(ev, node)))
    elif kind == 'keep':
        print(f'KEEP current behaviour #{node.id} @{node.off:05x}: {describe(ev, node)}  (scope #{extra.id} failed without an [interrupt] condition)')
    elif kind == 'slot':
        print(f'SLOT {node.info["name"]} (#{node.id} @{node.off:05x}) -> promoted behaviour: {extra}')
        print('path:'); print('\n'.join('  ' + p for p in path_text(ev, node)))
    else:
        print('no behaviour selected')
    print('## variables'); print('  ' + ', '.join(f'{k}={"|".join(v) or "{}"}' for k, v in sorted(ev.vars.items())))
    if ev.unknown:
        print(f'## conditions without a fact (took default {ev.default}): {len(ev.unknown)}')
        for s in sorted(ev.unknown): print('  ' + s)
    if '--all' in argv:
        print('## all condition values used')
        for s, v in ev.used.items(): print(f'  {s} = {v}')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
