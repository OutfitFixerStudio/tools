"""incr-1219 A8a: numpy fast path for io_scene_glacier's PRIM vertex buffers (file_prim/format.py VertexBuffer.read /
.write), the hot loop of every look merge and part build (~45 % of a class look: one Python call per byte).

Same objects, same values, same bytes:
  read   the vertex block is decoded with numpy in the same float64 operations, in the same order, as the
         io_binary helpers (((short * scale) / 0x7FFF) + bias, ((ubyte * 2) / 255) - 1, ubyte / 255 ...), then turned
         into the same Vertex objects holding Python ints / floats (tolist()).
  write  vectorised only when every value is a Python float / int (or numpy float64 / int64) and finite, and every
         byte / short lands in range; otherwise (numpy float32 scalars, out-of-range values the original raises on,
         NaN) the original per-vertex writer runs, so errors and float32 arithmetic stay exactly as before.
install() patches format.VertexBuffer in this process (PRIM_FAST=0: not). `python3 -I primfast.py verify PRIM...`
compares old vs fast (objects + bytes) on real files.

fastbuild-1220 v2 (PRIM_LAZY, default 1): a read keeps the vertex block as numpy COLUMNS (the same float64 / int64
values the v1 reader turns into objects) and builds the Vertex objects only when something touches
VertexBuffer.vertices (that list is then the truth, as before). Untouched buffers are written from the columns with
the same operations as _write_fast (calc_bb / calc_UVbb / the sub-mesh tail on the columns too), so a merge or a part
split (class_looks) never builds a Vertex object: ~85 % of a cached look's time was building and re-reading them.
Readers that only need arrays (primmerge.arrays / set_bbox / check, primweighted.vertex_arrays,
class_looks._max_joint) get them from the columns; those wrappers install only while the wrapped function's source
is the one they were written against (sha pinned below), else the original runs. `primfast.py verify2 PRIM...`
proves v2 == v1 per file (objects, written bytes, every array reader).
"""
import io
import os
import struct
import sys

import numpy as np

_ORIG = {}
_STATS = {"read": 0, "write": 0, "write_fallback": 0, "lazy_read": 0, "lazy_write": 0, "materialized": 0}
LAZY = os.environ.get("PRIM_LAZY", "1") != "0"


def _F():
    import primweighted as PW
    return PW.F


class _Cols:
    """a vertex block as numpy columns (v2): exactly the values the v1 reader puts into Vertex objects"""
    __slots__ = ("n", "nuv", "hi", "weighted", "pos", "w0", "j0", "w1", "j1", "ntb", "uvs", "colors", "color1")


def _decode(br, num_vertices, num_uvchannels, mesh, sub_mesh_color1, sub_mesh_flags, flags):
    """the v1 reader's numpy part -> _Cols (same float64 operations, same order)"""
    c = _Cols()
    n = c.n = num_vertices
    c.nuv = num_uvchannels
    f = br.file
    hi = c.hi = mesh.prim_object.properties.isHighResolution()
    sc, bi = mesh.pos_scale, mesh.pos_bias
    if hi:
        raw = np.frombuffer(f.read(12 * n), dtype="<f4").reshape(n, 3).astype(np.float64)
        c.pos = np.stack([((raw[:, i] * sc[i]) + bi[i]) for i in range(3)], 1)
    else:
        raw = np.frombuffer(f.read(8 * n), dtype="<i2").reshape(n, 4).astype(np.float64)
        c.pos = np.stack([((raw[:, i] * sc[i]) / 0x7FFF) + bi[i] for i in range(4)], 1)
    weighted = c.weighted = flags.isWeightedObject()
    c.w0 = c.j0 = c.w1 = c.j1 = None
    if weighted:
        wj = np.frombuffer(f.read(12 * n), dtype=np.uint8).reshape(n, 12)
        c.w0 = wj[:, 0:4].astype(np.float64) / 255
        c.j0 = wj[:, 4:8].astype(np.int64)
        c.w1 = wj[:, 8:10].astype(np.float64) / 255
        c.j1 = wj[:, 10:12].astype(np.int64)
    stride = 12 + 4 * num_uvchannels
    blk = f.read(stride * n)
    nb = np.frombuffer(blk, dtype=np.uint8).reshape(n, stride)
    c.ntb = (nb[:, :12].astype(np.int64) * 2).astype(np.float64) / 255 - 1
    c.uvs = []
    tsb = mesh.tex_scale_bias
    for k in range(num_uvchannels):
        s_ = np.frombuffer(nb[:, 12 + 4 * k:16 + 4 * k].tobytes(), dtype="<i2").reshape(n, 2).astype(np.float64)
        c.uvs.append(np.stack([((s_[:, i] * tsb[i]) / 0x7FFF) + tsb[2 + i] for i in range(2)], 1))
    c.colors = c.color1 = None
    if not mesh.prim_object.properties.useColor1() or weighted:
        if not sub_mesh_flags.useColor1():
            c.colors = np.frombuffer(f.read(4 * n), dtype=np.uint8).reshape(n, 4).astype(np.int64)
        else:
            c.color1 = (sub_mesh_color1[0], sub_mesh_color1[1], sub_mesh_color1[2], sub_mesh_color1[3])
    return c


def _objects(c):
    """_Cols -> the v1 reader's Vertex objects (identical lists, values and types)"""
    F = _F()
    n = c.n
    pos = c.pos.tolist()
    if c.hi:
        for p in pos:
            p.append(1)
    weighted = c.weighted
    if weighted:
        w0, j0, w1, j1 = c.w0.tolist(), c.j0.tolist(), c.w1.tolist(), c.j1.tolist()
    ntb = c.ntb.tolist()
    uvs = [u.tolist() for u in c.uvs]
    num_uvchannels = c.nuv
    colors = c.colors.tolist() if c.colors is not None else None
    color1 = c.color1 is not None
    c1 = c.color1
    V = F.Vertex
    new = object.__new__
    out = [None] * n
    for k in range(n):
        v = new(V)
        v.position = pos[k]
        if weighted:
            a, b = w1[k], j1[k]
            v.weight = [w0[k], [a[0], a[1], 0, 0]]
            v.joint = [j0[k], [b[0], b[1], 0, 0]]
        else:
            v.weight = [[0] * 4 for _ in range(2)]
            v.joint = [[0] * 4 for _ in range(2)]
        t = ntb[k]
        v.normal, v.tangent, v.bitangent = t[0:4], t[4:8], t[8:12]
        v.uv = [uvs[ch][k] for ch in range(num_uvchannels)]
        if colors is not None:
            v.color = colors[k]
        elif color1:
            v.color = [c1[0], c1[1], c1[2], c1[3]]
        else:
            v.color = [0xFF] * 4
        out[k] = v
    return out


def _read(self, br, num_vertices, num_uvchannels, mesh, sub_mesh_color1, sub_mesh_flags, flags):
    c = _decode(br, num_vertices, num_uvchannels, mesh, sub_mesh_color1, sub_mesh_flags, flags)
    if LAZY:
        d = self.__dict__
        d.pop("_v", None)
        d["_c"] = c
        _STATS["lazy_read"] += 1
    else:
        self.vertices = _objects(c)
    _STATS["read"] += 1


# ---- v2: VertexBuffer.vertices as a property (columns until first touched)
def _vb_get(self):
    d = self.__dict__
    c = d.pop("_c", None)
    if c is not None:
        d["_v"] = _objects(c)
        _STATS["materialized"] += 1
    return d.get("_v")


def _vb_set(self, v):
    d = self.__dict__
    d.pop("_c", None)
    d["_v"] = v


def cols(vb):
    """the _Cols of a VertexBuffer never touched as objects, else None"""
    return vb.__dict__.get("_c")


def take(c, rows):
    """_Cols of the given vertex rows (copies, in that order)"""
    t = _Cols()
    t.n, t.nuv, t.hi, t.weighted = len(rows), c.nuv, c.hi, c.weighted
    t.pos, t.ntb = c.pos[rows], c.ntb[rows]
    t.w0, t.j0, t.w1, t.j1 = ((c.w0[rows], c.j0[rows], c.w1[rows], c.j1[rows]) if c.weighted else (None,) * 4)
    t.uvs = [u[rows] for u in c.uvs]
    t.colors = c.colors[rows] if c.colors is not None else None
    t.color1 = c.color1
    return t


def set_cols(vb, c):
    """vb holds columns c (objects only when touched)"""
    d = vb.__dict__
    d.pop("_v", None)
    d["_c"] = c


def _vb_len(vb):
    c = vb.__dict__.get("_c")
    return c.n if c is not None else len(vb.vertices)


def _vb_nuv(vb):
    c = vb.__dict__.get("_c")
    return c.nuv if c is not None else len(vb.vertices[0].uv)


_OKT = (float, int, np.float64, np.int64)


_FLOATS = {float, int, np.float64, np.int64}


def _types_ok(rows, allowed):
    """every value of every row has a type in `allowed` (C-level scan: map / chain / set)"""
    from itertools import chain
    return set(map(type, chain.from_iterable(rows))) <= allowed


def _arr(rows, width):
    """list of lists -> float64 (n, width) array, or None when a row has another width, a value isn't a plain
    float / int, or a value is not finite"""
    if rows and set(map(len, rows)) != {width}:
        return None
    if not _types_ok(rows, _FLOATS):
        return None
    a = np.array(rows, dtype=np.float64).reshape(len(rows), width)
    if not np.isfinite(a).all():
        return None
    return a


def _q_short(vals, scale, bias):
    """writeShortQuantizedVecScaledBiased, vectorised: int(round(((v - b) * 0x7FFF) / s)) clamped to +-0x7FFF"""
    q = np.rint(((vals - np.asarray(bias, dtype=np.float64)) * 0x7FFF) / np.asarray(scale, dtype=np.float64))
    return np.clip(q, -0x7FFF, 0x7FFF).astype("<i2")


def _write_fast(self, br, mesh, sub_mesh_flags, flags):
    vs = self.vertices
    n = len(vs)
    nuv = len(vs[0].uv) if n else 0
    hi = mesh.prim_object.properties.isHighResolution()
    sc, bi = mesh.pos_scale, mesh.pos_bias
    for x in list(sc) + list(bi) + list(mesh.tex_scale_bias):
        if type(x) not in _OKT:
            return None
    chunks = []
    if hi:
        P = _arr([v.position[:3] for v in vs], 3)
        if P is None:
            return None
        q = np.stack([(P[:, i] - bi[i]) / sc[i] for i in range(3)], 1)
        if not np.isfinite(q).all() or (np.abs(q) > np.finfo(np.float32).max).any():
            return None
        chunks.append(q.astype("<f4").tobytes())
    else:
        P = _arr([v.position for v in vs], 4)
        if P is None:
            return None
        q = np.rint(((P - np.asarray(bi[:4], dtype=np.float64)) * 0x7FFF) / np.asarray(sc[:4], dtype=np.float64))
        if not np.isfinite(q).all():
            return None
        chunks.append(np.clip(q, -0x7FFF, 0x7FFF).astype("<i2").tobytes())
    if flags.isWeightedObject():
        W0 = _arr([v.weight[0][:4] for v in vs], 4)
        W1 = _arr([v.weight[1][:2] for v in vs], 2)
        J = [v.joint[0][:4] + v.joint[1][:2] for v in vs]
        if W0 is None or W1 is None or not _types_ok(J, {int}):
            return None
        J = np.array(J, dtype=np.int64).reshape(n, 6)

        def ioi(w):   # io_binary.IOI_round, vectorised (same float64 operations)
            c = 1 / 255
            b = np.trunc(w / c)
            return np.where(np.abs(w - (b * c)) > np.abs(w - ((b + 1) * c)), b, b + 1) - 1
        R0, R1 = ioi(W0), ioi(W1)
        if (R0 < 0).any() or (R0 > 255).any() or (R1 < 0).any() or (R1 > 255).any() or (J < 0).any() or (J > 255).any():
            return None
        wj = np.concatenate([R0, J[:, :4], R1, J[:, 4:]], 1).astype(np.uint8)
        chunks.append(wj.tobytes())
    NTB = _arr([v.normal + v.tangent + v.bitangent for v in vs], 12) \
        if all(len(v.normal) == 4 and len(v.tangent) == 4 for v in vs) else None
    if NTB is None:
        return None
    qn = np.rint(((NTB + 1) * 255) / 2)
    if (qn < 0).any() or (qn > 255).any():
        return None
    cols = [qn.astype(np.uint8)]
    tsb = mesh.tex_scale_bias
    for c in range(nuv):
        U = _arr([v.uv[c] for v in vs], 2)
        if U is None:
            return None
        cols.append(np.frombuffer(_q_short(U, tsb[0:2], tsb[2:4]).tobytes(), dtype=np.uint8).reshape(n, 4))
    chunks.append(np.concatenate(cols, 1).tobytes() if n else b"")
    if not mesh.prim_object.properties.useColor1() or flags.isWeightedObject():
        if not sub_mesh_flags.useColor1() or flags.isWeightedObject():
            C = [v.color for v in vs]
            if (C and set(map(len, C)) != {4}) or not _types_ok(C, {int}):
                return None
            C = np.array(C, dtype=np.int64).reshape(n, 4)
            if (C < 0).any() or (C > 255).any():
                return None
            chunks.append(C.astype(np.uint8).tobytes())
    return b"".join(chunks)


def _write_cols(c, mesh, sub_mesh_flags, flags):
    """_write_fast on the columns: the same arrays it builds from the objects, the same operations; None = the
    objects path must decide (it falls back to the original writer where _write_fast would)"""
    n = c.n
    if n == 0:
        return None
    hi = mesh.prim_object.properties.isHighResolution()
    if hi != c.hi or flags.isWeightedObject() != c.weighted:
        return None
    sc, bi = mesh.pos_scale, mesh.pos_bias
    for x in list(sc) + list(bi) + list(mesh.tex_scale_bias):
        if type(x) not in _OKT:
            return None
    chunks = []
    if hi:
        P = c.pos[:, :3]
        if not np.isfinite(P).all():
            return None
        q = np.stack([(P[:, i] - bi[i]) / sc[i] for i in range(3)], 1)
        if not np.isfinite(q).all() or (np.abs(q) > np.finfo(np.float32).max).any():
            return None
        chunks.append(q.astype("<f4").tobytes())
    else:
        P = c.pos
        if not np.isfinite(P).all():
            return None
        q = np.rint(((P - np.asarray(bi[:4], dtype=np.float64)) * 0x7FFF) / np.asarray(sc[:4], dtype=np.float64))
        if not np.isfinite(q).all():
            return None
        chunks.append(np.clip(q, -0x7FFF, 0x7FFF).astype("<i2").tobytes())
    if c.weighted:
        W0, W1 = c.w0, c.w1
        if not (np.isfinite(W0).all() and np.isfinite(W1).all()):
            return None
        J = np.concatenate([c.j0, c.j1], 1)

        def ioi(w):   # io_binary.IOI_round, vectorised (same float64 operations)
            k = 1 / 255
            b = np.trunc(w / k)
            return np.where(np.abs(w - (b * k)) > np.abs(w - ((b + 1) * k)), b, b + 1) - 1
        R0, R1 = ioi(W0), ioi(W1)
        if (R0 < 0).any() or (R0 > 255).any() or (R1 < 0).any() or (R1 > 255).any() or (J < 0).any() or (J > 255).any():
            return None
        chunks.append(np.concatenate([R0, J[:, :4], R1, J[:, 4:]], 1).astype(np.uint8).tobytes())
    NTB = c.ntb
    if not np.isfinite(NTB).all():
        return None
    qn = np.rint(((NTB + 1) * 255) / 2)
    if (qn < 0).any() or (qn > 255).any():
        return None
    out_cols = [qn.astype(np.uint8)]
    tsb = mesh.tex_scale_bias
    for k in range(c.nuv):
        U = c.uvs[k]
        if not np.isfinite(U).all():
            return None
        out_cols.append(np.frombuffer(_q_short(U, tsb[0:2], tsb[2:4]).tobytes(), dtype=np.uint8).reshape(n, 4))
    chunks.append(np.concatenate(out_cols, 1).tobytes())
    if not mesh.prim_object.properties.useColor1() or flags.isWeightedObject():
        if not sub_mesh_flags.useColor1() or flags.isWeightedObject():
            if c.colors is not None:
                C = c.colors
            elif c.color1 is not None:
                if not all(type(x) is int for x in c.color1):
                    return None
                C = np.tile(np.array(c.color1, dtype=np.int64), (n, 1))
            else:
                C = np.full((n, 4), 0xFF, dtype=np.int64)
            if (C < 0).any() or (C > 255).any():
                return None
            chunks.append(C.astype(np.uint8).tobytes())
    return b"".join(chunks)


def _write(self, br, mesh, sub_mesh_flags, flags):
    c = self.__dict__.get("_c")
    if c is not None:
        try:
            b = _write_cols(c, mesh, sub_mesh_flags, flags)
        except (TypeError, ValueError, IndexError, AttributeError):
            b = None
        if b is not None:
            br.file.write(b)
            _STATS["write"] += 1
            _STATS["lazy_write"] += 1
            return
    try:
        b = _write_fast(self, br, mesh, sub_mesh_flags, flags)
    except (TypeError, ValueError, IndexError, AttributeError):
        b = None
    if b is None:
        _STATS["write_fallback"] += 1
        return _ORIG["write"](self, br, mesh, sub_mesh_flags, flags)
    br.file.write(b)
    _STATS["write"] += 1


def _u16_bytes(vals):
    """the bytes of writeUShort over vals, or None when one isn't a Python int in 0..0xFFFF (the original then runs
    and raises where it did)"""
    if not _types_ok([vals], {int}):
        return None
    if not vals:
        return b""
    a = np.array(vals, dtype=np.int64)
    if (a < 0).any() or (a > 0xFFFF).any():
        return None
    return a.astype("<u2").tobytes()


def _sub_read(self, br, mesh, flags):
    """format.PrimSubMesh.read with the index loop read in one go (same list of ints)"""
    self.prim_object.read(br)
    num_vertices = br.readUInt()
    vertices_offset = br.readUInt()
    num_indices = br.readUInt()
    num_additional_indices = br.readUInt()
    indices_offset = br.readUInt()
    collision_offset = br.readUInt()
    cloth_offset = br.readUInt()
    num_uvchannels = br.readUInt()
    br.seek(vertices_offset)
    self.vertexBuffer.read(br, num_vertices, num_uvchannels, mesh, self.prim_object.color1,
                           self.prim_object.properties, flags)
    br.seek(indices_offset)
    n = num_indices + num_additional_indices
    raw = br.file.read(2 * n)
    if len(raw) != 2 * n:
        raise struct.error("unpack requires a buffer of 2 bytes")
    self.indices = np.frombuffer(raw, dtype="<u2").astype(np.int64).tolist()
    br.seek(collision_offset)
    self.collision.read(br)
    if cloth_offset != 0 and self.cloth != -1:
        br.seek(cloth_offset)
        self.cloth.read(br, mesh, self)
    else:
        self.cloth = -1


def _sub_write(self, br, mesh, flags):
    b = _u16_bytes(self.indices)
    if b is None:
        return _ORIG["sub_write"](self, br, mesh, flags)
    # the original, with its first loop (the indices) done as one write; the rest is the original code verbatim
    real = self.indices
    br.file.write(b)
    index_offset = br.tell() - len(b)
    self.indices = []
    try:
        return _ORIG["sub_write_tail"](self, br, mesh, flags, index_offset, len(real))
    finally:
        self.indices = real


def _bi_read(self, br):
    num_indices = br.readUInt()
    br.seek(br.tell() - 4)
    raw = br.file.read(2 * num_indices)
    if len(raw) != 2 * num_indices:
        raise struct.error("unpack requires a buffer of 2 bytes")
    self.bone_indices = np.frombuffer(raw, dtype="<u2").astype(np.int64).tolist()


def _bi_write(self, br):
    b = _u16_bytes(self.bone_indices)
    if b is None:
        return _ORIG["bi_write"](self, br)
    br.file.write(b)
    br.align(16)


def _bb(self):
    """PrimSubMesh.calc_bb: the same strict-comparison scan, over numpy columns when every coordinate is a float"""
    c = cols(self.vertexBuffer)
    if c is not None and c.n:
        P = c.pos[:, :3]
        if np.isfinite(P).all():   # (the first vertex among equals: numpy's argmin / argmax; values are floats)
            return [[float(P[int(np.argmin(P[:, a])), a]) for a in range(3)],
                    [float(P[int(np.argmax(P[:, a])), a]) for a in range(3)]]
    vs = self.vertexBuffer.vertices
    if not vs:
        return _ORIG["calc_bb"](self)
    P = _arr([v.position[:3] for v in vs], 3)
    if P is None:
        return _ORIG["calc_bb"](self)
    # the original keeps the FIRST vertex value among equals (strict <, >): same number, but its type (int vs float)
    # comes from that vertex; take the very element
    out_min, out_max = [], []
    for ax in range(3):
        i = int(np.argmin(P[:, ax]))
        j = int(np.argmax(P[:, ax]))
        out_min.append(vs[i].position[ax])
        out_max.append(vs[j].position[ax])
    return [out_min, out_max]


def _uvbb(self):
    """PrimSubMesh.calc_UVbb on the columns (layer 0, strict comparisons from the +-float max sentinels)"""
    c = cols(self.vertexBuffer)
    if c is not None and c.n and c.nuv:
        U = c.uvs[0]
        if np.isfinite(U).all():
            mx = sys.float_info.max
            return [[float(U[int(np.argmin(U[:, a])), a]) for a in range(2)] + [mx],
                    [float(U[int(np.argmax(U[:, a])), a]) for a in range(2)] + [-mx]]
    return _ORIG["calc_uvbb"](self)


# ---- v2 array readers for other tool modules (installed only over the exact source they replace)
def _src_sha(fn):
    import hashlib
    import inspect
    try:
        return hashlib.sha256(inspect.getsource(fn).encode()).hexdigest()[:16]
    except (OSError, TypeError):
        return None


def _pm_arrays(m):
    c = cols(m.sub_mesh.vertexBuffer)
    if c is None or c.n == 0:
        return _WRAPPED["primmerge.arrays"](m)
    P = c.pos[:, :3].copy()
    N, T, B = c.ntb[:, 0:3].copy(), c.ntb[:, 4:7].copy(), c.ntb[:, 8:11].copy()
    UV = c.uvs[0].copy() if c.nuv else np.zeros((c.n, 2))
    I = np.array(m.sub_mesh.indices, dtype=np.int64).reshape(-1, 3)
    return P, N, T, B, UV, I


def _pm_set_bbox(m):
    c = cols(m.sub_mesh.vertexBuffer)
    if c is None or c.n == 0:
        return _WRAPPED["primmerge.set_bbox"](m)
    P = c.pos[:, :3]
    m.prim_mesh.prim_object.min = P.min(0).tolist()
    m.prim_mesh.prim_object.max = P.max(0).tolist()


def _jw(c):
    """(n, 6) joints, (n, 6) weights of the columns as primweighted.vertex_arrays builds them before rounding"""
    if c.weighted:
        return np.concatenate([c.j0, c.j1], 1), np.concatenate([c.w0, c.w1], 1)
    return np.zeros((c.n, 6), dtype=np.int64), np.zeros((c.n, 6), dtype=np.int64)


def _pw_vertex_arrays(mesh):
    c = cols(mesh.sub_mesh.vertexBuffer)
    if c is None or c.n == 0:
        return _WRAPPED["primweighted.vertex_arrays"](mesh)
    j, w = _jw(c)
    return j, np.round(w * 255).astype(np.int64)


def _cl_max_joint(objs):
    if not all(cols(o.sub_mesh.vertexBuffer) is not None for o in objs):
        return _WRAPPED["class_looks._max_joint"](objs)
    m = 0
    for o in objs:
        c = cols(o.sub_mesh.vertexBuffer)
        if c.n == 0:
            continue
        j, w = _jw(c)
        j = j[:, :6]
        sel = j[w > 0]
        if sel.size:
            m = max(m, int(sel.max()))
    return m


# (module name, function, sha16 of the source the wrapper reproduces, replacement)
_WRAPS = [("primmerge", "arrays", "1117f0389540149c", _pm_arrays), ("primmerge", "set_bbox", "33065955272d9747", _pm_set_bbox),
          ("primweighted", "vertex_arrays", "72cbff4b1b65300e", _pw_vertex_arrays),
          ("class_looks", "_max_joint", "891efe205d279e6e", _cl_max_joint)]
_WRAPPED = {}


def _check_src(fn):
    """primmerge.check compiled with its vertex-object reads done on the columns (same values) - None when the source
    no longer has the expected lines"""
    import inspect
    import textwrap
    src = textwrap.dedent(inspect.getsource(fn))
    rep = [("        V = m.sub_mesh.vertexBuffer.vertices\n        nv = len(V)\n",
            "        nv = _vb_len(m.sub_mesh.vertexBuffer)\n"),
           ("        P = np.array([v.position[:3] for v in V])\n",
            "        P = _pos3(m)\n")]
    for a, b in rep:
        if src.count(a) != 1:
            return None
        src = src.replace(a, b)
    if "V" in [t for t in src.replace("(", " ").replace(")", " ").replace(",", " ").split()]:
        return None
    ns = dict(fn.__globals__)
    ns.update(_vb_len=_vb_len, _pos3=_pos3)
    exec(compile(src, fn.__code__.co_filename + " (primfast check)", "exec"), ns)
    return ns[fn.__name__]


def _pos3(m):
    c = cols(m.sub_mesh.vertexBuffer)
    if c is None:
        return np.array([v.position[:3] for v in m.sub_mesh.vertexBuffer.vertices])
    if c.n == 0:
        return np.array([])
    return c.pos[:, :3].copy()


def _install_wraps():
    for mod, name, sha, rep in _WRAPS:
        m = sys.modules.get(mod)
        fn = getattr(m, name, None) if m is not None else None
        if fn is None or getattr(fn, "_primfast", False):
            continue
        if sha and _src_sha(fn) != sha:
            print(f"primfast: {mod}.{name} changed (source sha {_src_sha(fn)}, expected {sha}): not wrapped", file=sys.stderr)
            continue
        _WRAPPED[f"{mod}.{name}"] = fn
        rep._primfast = True
        setattr(m, name, rep)
    m = sys.modules.get("primmerge")
    if m is not None and not getattr(m.check, "_primfast", False):
        new = _check_src(m.check)
        if new is None:
            print("primfast: primmerge.check changed: not wrapped", file=sys.stderr)
        else:
            _WRAPPED["primmerge.check"] = m.check
            new._primfast = True
            m.check = new


def _uninstall_wraps():
    for k, fn in list(_WRAPPED.items()):
        mod, name = k.split(".", 1)
        if sys.modules.get(mod) is not None:
            setattr(sys.modules[mod], name, fn)
    _WRAPPED.clear()


def install():
    if os.environ.get("PRIM_FAST", "1") == "0" or _ORIG:
        return False
    F = _F()
    _ORIG.update(read=F.VertexBuffer.read, write=F.VertexBuffer.write, sub_read=F.PrimSubMesh.read,
                 sub_write=F.PrimSubMesh.write, bi_read=F.BoneIndices.read, bi_write=F.BoneIndices.write,
                 calc_bb=F.PrimSubMesh.calc_bb, calc_uvbb=F.PrimSubMesh.calc_UVbb)
    _ORIG["sub_write_tail"] = _make_tail(F)
    F.VertexBuffer.read, F.VertexBuffer.write = _read, _write
    F.PrimSubMesh.read, F.PrimSubMesh.write = _sub_read, _sub_write
    F.BoneIndices.read, F.BoneIndices.write = _bi_read, _bi_write
    F.PrimSubMesh.calc_bb = _bb
    if LAZY:
        F.VertexBuffer.vertices = property(_vb_get, _vb_set)
        F.PrimSubMesh.calc_UVbb = _uvbb
        _install_wraps()
    return True


def install_wraps():
    """(v2) wrap the array readers of tool modules imported after install()"""
    if _ORIG and LAZY:
        _install_wraps()


def _make_tail(F):
    """PrimSubMesh.write after its index loop, compiled from the installed format.py source (so a change there is
    followed; refuses to install when the source no longer has the expected shape)"""
    import inspect
    import textwrap
    src = textwrap.dedent(inspect.getsource(_ORIG["sub_write"]))
    head = ("def write(self, br, mesh, flags: PrimObjectHeaderPropertyFlags):\n    index_offset = br.tell()\n"
            "    for index in self.indices:\n        br.writeUShort(index)\n")
    if not src.startswith(head):
        raise RuntimeError("primfast: format.PrimSubMesh.write changed; PRIM_FAST=0 or update primfast")
    body = src[len(head):].replace("len(self.indices)", "_n_indices")
    for a, b in (("len(self.vertexBuffer.vertices[0].uv)", "_vb_nuv(self.vertexBuffer)"),
                 ("len(self.vertexBuffer.vertices)", "_vb_len(self.vertexBuffer)")):
        if body.count(a) != 1:
            raise RuntimeError("primfast: format.PrimSubMesh.write changed; PRIM_FAST=0 or update primfast")
        body = body.replace(a, b)
    if "vertexBuffer.vertices" in body:
        raise RuntimeError("primfast: format.PrimSubMesh.write changed; PRIM_FAST=0 or update primfast")
    code = "def _tail(self, br, mesh, flags, index_offset, _n_indices):\n" + body
    ns = dict(vars(F))
    ns.update(_vb_len=_vb_len, _vb_nuv=_vb_nuv)
    exec(compile(code, F.__file__ + " (primfast tail)", "exec"), ns)
    return ns["_tail"]


def uninstall():
    if _ORIG:
        F = _F()
        F.VertexBuffer.read, F.VertexBuffer.write = _ORIG.pop("read"), _ORIG.pop("write")
        F.PrimSubMesh.read, F.PrimSubMesh.write = _ORIG.pop("sub_read"), _ORIG.pop("sub_write")
        F.BoneIndices.read, F.BoneIndices.write = _ORIG.pop("bi_read"), _ORIG.pop("bi_write")
        F.PrimSubMesh.calc_bb = _ORIG.pop("calc_bb")
        F.PrimSubMesh.calc_UVbb = _ORIG.pop("calc_uvbb")
        if isinstance(F.__dict__["VertexBuffer"].__dict__.get("vertices"), property):
            del F.VertexBuffer.vertices
        _uninstall_wraps()
        _ORIG.clear()


# ------------------------------------------------------------------------------------------------ verify
def _dump(p):
    """every vertex attribute of a loaded PRIM, for comparison"""
    out = []
    for m in p.header.object_table:
        sm = getattr(m, "sub_mesh", None)
        if sm is None:
            continue
        for v in sm.vertexBuffer.vertices:
            out.append((tuple(v.position), tuple(map(tuple, v.weight)), tuple(map(tuple, v.joint)), tuple(v.normal),
                        tuple(v.tangent), tuple(v.bitangent), tuple(map(tuple, v.uv)), tuple(v.color),
                        tuple(type(x).__name__ for x in v.position + v.weight[0] + v.weight[1] + v.joint[0]
                              + v.normal + v.color)))
    return out


def verify(paths):
    import time
    import primweighted as PW
    bad = 0
    ts = [0.0, 0.0, 0.0, 0.0]
    for p in paths:
        uninstall()
        t = time.time()
        a = PW.load(p)
        ts[0] += time.time() - t
        ba = io.BytesIO()
        t = time.time()
        a.write(PW.io_binary.BinaryReader(ba))
        ts[2] += time.time() - t
        install()
        t = time.time()
        b = PW.load(p)
        ts[1] += time.time() - t
        bb = io.BytesIO()
        t = time.time()
        b.write(PW.io_binary.BinaryReader(bb))
        ts[3] += time.time() - t
        same_obj = _dump(a) == _dump(b)
        same_bytes = ba.getvalue() == bb.getvalue()
        orig = open(p, "rb").read()
        print(f"{'OK ' if same_obj and same_bytes else 'BAD'} objects {'=' if same_obj else '!='} bytes "
              f"{'=' if same_bytes else '!='} (re-written {'=' if bb.getvalue() == orig else '!='} file) {p}")
        bad += not (same_obj and same_bytes)
    print(f"verify: {len(paths)} PRIMs, {bad} differ; read {ts[0]:.1f} s -> {ts[1]:.1f} s, write {ts[2]:.1f} s -> "
          f"{ts[3]:.1f} s; {_STATS}")
    return bad


def _probe(p, PW, PM, CL, orig):
    """everything the readers return for loaded PRIM p (after writing it): [(name, value)]"""
    out = []

    def rec(name, f):
        try:
            v = f()
        except Exception as e:   # noqa: BLE001 (both sides must fail the same way)
            v = ("EXC", type(e).__name__)
        out.append((name, v))
    pa, sb, va, mj, ck = orig
    for k, m in enumerate(p.header.object_table):
        rec(f"{k}.arrays", lambda: pa(m))
        rec(f"{k}.vertex_arrays", lambda: va(m))
        rec(f"{k}.calc_bb", lambda: m.sub_mesh.calc_bb())
        rec(f"{k}.calc_UVbb", lambda: m.sub_mesh.calc_UVbb())

        def bbox():
            sb(m)
            return (m.prim_mesh.prim_object.min, m.prim_mesh.prim_object.max)
        rec(f"{k}.set_bbox", bbox)
    if mj is not None:
        rec("max_joint", lambda: mj(p.header.object_table))
    return out


def _same(a, b):
    if isinstance(a, np.ndarray) or isinstance(b, np.ndarray):
        return (isinstance(a, np.ndarray) and isinstance(b, np.ndarray) and a.dtype == b.dtype and a.shape == b.shape
                and np.array_equal(a, b, equal_nan=a.dtype.kind == "f"))
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return type(a) is type(b) and len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and (a == b or (a != a and b != b))


def verify2(paths, sample=10):
    """v2 (lazy columns) == v1 (objects) for each PRIM: written bytes (v2 writing from the columns, no object built),
    every array reader (arrays / vertex_arrays / calc_bb / calc_UVbb / set_bbox / _max_joint / check) and, for every
    `sample`-th file, every Vertex object (v2 materialised)."""
    import time
    global LAZY
    import primweighted as PW
    import primmerge as PM
    CL = sys.modules.get("class_looks")
    install()
    W = _WRAPPED
    orig = (W.get("primmerge.arrays", PM.arrays), W.get("primmerge.set_bbox", PM.set_bbox),
            W.get("primweighted.vertex_arrays", PW.vertex_arrays), W.get("class_looks._max_joint"),
            W.get("primmerge.check", PM.check))
    new = (PM.arrays, PM.set_bbox, PW.vertex_arrays, getattr(CL, "_max_joint", None) if CL else None, PM.check)
    bad, n_obj, t = 0, 0, [0.0, 0.0]
    lazy0 = LAZY
    for i, p in enumerate(paths):
        try:
            LAZY = False
            t0 = time.time()
            a = PW.load(p)
            ba = io.BytesIO()
            a.write(PW.io_binary.BinaryReader(ba))
            t[0] += time.time() - t0
            ra = _probe(a, PW, PM, CL, orig)
            ca = orig[4](p)
            LAZY = True
            t0 = time.time()
            b = PW.load(p)
            m0 = _STATS["materialized"]
            bb = io.BytesIO()
            b.write(PW.io_binary.BinaryReader(bb))
            t[1] += time.time() - t0
            mat_w = _STATS["materialized"] - m0
            rb = _probe(b, PW, PM, CL, new)
            cb = new[4](p)
            mat_r = _STATS["materialized"] - m0 - mat_w
            probs = []
            if ba.getvalue() != bb.getvalue():
                probs.append("bytes")
            for (na, va), (nb, vb) in zip(ra, rb):
                if na != nb or not _same(va, vb):
                    probs.append(na)
            if len(ra) != len(rb):
                probs.append("probe count")
            if ca != cb:
                probs.append(f"check {ca} != {cb}")
            if mat_w or mat_r:
                probs.append(f"materialized (write {mat_w}, readers {mat_r})")
            if sample and i % sample == 0:
                n_obj += 1
                b2 = PW.load(p)   # (fresh: _probe's set_bbox changed b's headers)
                LAZY = False
                a2 = PW.load(p)
                if _dump(a2) != _dump(b2):
                    probs.append("objects")
        except Exception as e:   # noqa: BLE001
            probs = [f"EXC {type(e).__name__}: {str(e)[:120]}"]
        finally:
            LAZY = lazy0
        if probs:
            bad += 1
            print(f"BAD {p}: {probs[:6]}", flush=True)
    print(f"verify2: {len(paths)} PRIMs, {bad} differ, objects compared on {n_obj}; v1 load+write {t[0]:.1f} s, "
          f"v2 load+write {t[1]:.1f} s; {_STATS}", flush=True)
    return bad


if __name__ == "__main__":
    T = os.path.dirname(os.path.abspath(__file__))
    H = os.path.expanduser("~/project")
    sys.path[:0] = [T, f"{H}/work/outfits/tools"]
    if sys.argv[1:2] == ["verify"]:
        sys.exit(1 if verify(sys.argv[2:]) else 0)
    if sys.argv[1:2] == ["verify2"]:   # verify2 [--list FILE] [--sample N] [--class-looks] PRIM...
        a = sys.argv[2:]
        smp = int(a[a.index("--sample") + 1]) if "--sample" in a else 10
        ps = [x for x in a if x.endswith(".PRIM")]
        if "--list" in a:
            ps += [ln.strip() for ln in open(a[a.index("--list") + 1]) if ln.strip()]
        sys.path[:0] = [f"{H}/work/layers/tools"]
        import primmerge  # noqa: F401
        if "--class-looks" in a:
            import importlib.util
            sp = importlib.util.spec_from_file_location("class_looks", f"{T}/class_looks.py")
            cm = importlib.util.module_from_spec(sp)
            sys.modules["class_looks"] = cm
            sp.loader.exec_module(cm)
        sys.exit(1 if verify2(ps, smp) else 0)
    raise SystemExit(__doc__)
