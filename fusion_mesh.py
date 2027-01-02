"""Mesh arithmetic for print_check, export_plate and melt_join in fusion_mcp_server.py.

Plain numpy; it knows nothing about Fusion. Everything is in mm, and every mesh is
a set of triangles whose corners run counter-clockwise seen from outside. Keep this
file next to fusion_mcp_server.py.
"""
import json
import math
import os
import struct
import zipfile
from concurrent.futures import ThreadPoolExecutor
from xml.sax.saxutils import quoteattr

import numpy as np
import numpy.random            # else loaded on first use, which must not be in a tool call

PAIRS = 30_000              # point-triangle pairs worked on at once: what the cache holds
THREADS = max(1, min(4, (os.cpu_count() or 1) // 2))


# ==========================================================================
# Meshes
# ==========================================================================
def read_dump(path):
    """The file the server's generated code writes: a line of JSON, then for each
    body its points, its corner normals (solids only) and its triangles."""
    with open(path, "rb") as f:
        head = json.loads(f.readline().decode("utf-8"))

        def rows(kind, n):
            v = np.fromfile(f, kind, n * 3)
            if len(v) != n * 3:
                raise ValueError("the mesh file from Fusion is cut short")
            return v.reshape(-1, 3)
        for b in head["bodies"]:
            xyz = rows("<f8", b["nodes"]) * 10.0
            nrm = rows("<f8", b["nodes"]) if b["normals"] else None
            b["mesh"] = Mesh(xyz, rows("<i4", b["tris"]), nrm)
    return head


def _unit(v):
    n = np.sqrt(np.einsum("ij,ij->i", v, v))
    return v / np.where(n > 1e-300, n, 1.0)[:, None]


def _last(a, b):
    return np.einsum("...j,...j", a, b)


def _dot(a, b):
    return np.einsum("ij,ij->i", a, b)


def components(n, i, j):
    """Number the connected groups of n things, joined pairwise by i[k]-j[k]."""
    at = np.arange(n)
    i, j = np.asarray(i), np.asarray(j)
    while len(i):
        a, b = at[i], at[j]
        lo, hi = np.minimum(a, b), np.maximum(a, b)
        go = lo != hi
        if not go.any():
            break
        np.minimum.at(at, hi[go], lo[go])
        while True:                     # everyone points straight at the root
            up = at[at]
            if (up == at).all():
                break
            at = up
        i, j = i[go], j[go]
    return np.unique(at, return_inverse=True)[1].reshape(-1)


class Mesh:
    """p points (each once), t triangles, n[t, corner] normals for shading,
    fn facet normals, area, next_to[t, edge] the triangle across that edge or -1."""

    def __init__(self, xyz, tri, normals=None):
        xyz, tri = np.asarray(xyz, float), np.asarray(tri, np.int64)
        # the faces of a solid each bring their own copy of the points they share
        self.p, same = np.unique(np.round(xyz, 5) + 0.0, axis=0, return_inverse=True)
        t = same.reshape(-1)[tri]
        ok = (t[:, 0] != t[:, 1]) & (t[:, 1] != t[:, 2]) & (t[:, 2] != t[:, 0])
        self.t = t = t[ok]
        if not len(t):
            raise ValueError("a mesh without triangles")
        self.a = self.p[t[:, 0]]
        self.ab, self.ac = self.p[t[:, 1]] - self.a, self.p[t[:, 2]] - self.a
        cross = np.cross(self.ab, self.ac)
        size = np.sqrt(_dot(cross, cross))
        self.area, self.fn = size / 2.0, _unit(cross)
        self.abab, self.abac, self.acac = (_dot(self.ab, self.ab), _dot(self.ab, self.ac),
                                           _dot(self.ac, self.ac))
        n = len(self.p)
        frm, to = t.reshape(-1), t[:, [1, 2, 0]].reshape(-1)    # edges ab, bc, ca
        key, back = frm * n + to, to * n + frm
        order = np.argsort(key, kind="stable")
        at = np.searchsorted(key[order], back)
        hit = (at < len(key)) & (key[order][np.minimum(at, len(key) - 1)] == back)
        across = np.where(hit, order[np.minimum(at, len(key) - 1)] // 3, -1)
        self.next_to = across.reshape(-1, 3)
        # an edge is closed when as many triangles run along it one way as the other
        u, c = np.unique(key, return_counts=True)
        r = np.searchsorted(u, back)
        r = np.minimum(r, len(u) - 1)
        there = np.where(u[r] == back, c[r], 0)
        mine = c[np.searchsorted(u, key)]
        self.open_edges = int((there != mine).sum())
        self.busy_edges = int((c > 1).sum())        # more than two triangles meet
        # which side of the surface a point is on is decided by these normals, as the
        # nearest thing to it can be an edge or a corner
        en = self.fn[:, None, :] + np.where(self.next_to[..., None] >= 0,
                                            self.fn[self.next_to], 0.0)
        e = [self.ab, self.ac - self.ab, -self.ac]
        e = [_unit(v) for v in e]
        angle = np.stack([np.arccos(np.clip(-_dot(e[k - 1], e[k]), -1, 1)) for k in range(3)], 1)
        vn = np.stack([np.bincount(t.reshape(-1), (angle[..., None] * self.fn[:, None, :])
                                   [..., k].reshape(-1), n) for k in range(3)], 1)
        # by nearest feature: 0 the face, 1-3 edges ab bc ca, 4-6 corners a b c
        self.side = np.concatenate([self.fn[:, None, :], en, vn[t]], 1)
        # they mislead where the surface is folded onto itself, as meshes from elsewhere
        # often are in places: see _side(). The thinner a triangle, the less the way it
        # faces means, and the smaller an angle to its neighbour is a fold.
        high = size / np.sqrt(np.maximum(np.maximum(self.abab, self.acac),
                                         self.abab + self.acac - 2 * self.abac))
        high = np.minimum(high[:, None], high[self.next_to])
        turn = np.einsum("ik,ijk->ij", self.fn, self.fn[self.next_to])
        fold = (turn < np.where(high < 0.01, -0.1, np.where(high < 0.1, -0.5, -0.98))) & (
            self.next_to >= 0)
        there = np.zeros(n, bool)
        there[t[fold.any(1)]] = True
        self.folded = there[t].any(1) if there.any() else None
        if normals is not None:
            self.n = np.asarray(normals, float)[tri][ok]
        else:
            # smooth across shallow edges, faceted across sharp ones
            v = _unit(vn)[t]
            flat = np.einsum("ijk,ik->ij", v, self.fn) < math.cos(math.radians(30))
            self.n = np.where(flat[..., None], self.fn[:, None, :], v)

    @property
    def lo(self):
        return self.p.min(0)

    @property
    def hi(self):
        return self.p.max(0)

    def volume(self):
        return float(np.einsum("ij,ij->", self.a, np.cross(self.a + self.ab, self.a + self.ac))) / 6.0

    def shells(self):
        """[(volume, triangles)] of the separate closed surfaces; a hollow inside the
        material has a negative volume."""
        lab = components(len(self.p), np.repeat(self.t[:, 0], 2), self.t[:, 1:].reshape(-1))
        lab = lab[self.t[:, 0]]
        v = _dot(self.a, np.cross(self.a + self.ab, self.a + self.ac)) / 6.0
        lab = np.unique(lab, return_inverse=True)[1].reshape(-1)
        return list(zip(np.bincount(lab, v).tolist(), np.bincount(lab).tolist()))

    def closest(self, p, k):
        """From points p to triangles k, pairwise: squared distance, the nearest
        point as a + v*ab + w*ac, and the feature it is on (see `side`)."""
        ap = p - self.a[k]
        d1, d2 = _dot(self.ab[k], ap), _dot(self.ac[k], ap)
        bb, bc, cc = self.abab[k], self.abac[k], self.acac[k]
        d3, d4, d5, d6 = d1 - bb, d2 - bc, d1 - bc, d2 - cc
        vc, vb, va = d1 * d4 - d3 * d2, d5 * d2 - d1 * d6, d3 * d6 - d5 * d4
        with np.errstate(divide="ignore", invalid="ignore"):
            whole = va + vb + vc
            v, w = vb / whole, vc / whole
            at = np.zeros(len(k), np.int8)
            # last one wins, so the checks run in reverse order of importance
            for mask, code, vv, ww in (
                    ((va <= 0) & (d4 >= d3) & (d5 >= d6), 2, None, (d4 - d3) / ((d4 - d3) + (d5 - d6))),
                    ((vb <= 0) & (d2 >= 0) & (d6 <= 0), 3, 0.0, d2 / (d2 - d6)),
                    ((d6 >= 0) & (d5 <= d6), 6, 0.0, 1.0),
                    ((vc <= 0) & (d1 >= 0) & (d3 <= 0), 1, d1 / (d1 - d3), 0.0),
                    ((d3 >= 0) & (d4 <= d3), 5, 1.0, 0.0),
                    ((d1 <= 0) & (d2 <= 0), 4, 0.0, 0.0)):
                w = np.where(mask, ww, w)
                v = np.where(mask, 1.0 - w if vv is None else vv, v)
                at[mask] = code
        dd = _dot(ap, ap) - 2 * (v * d1 + w * d2) + v * v * bb + 2 * v * w * bc + w * w * cc
        return np.where(np.isfinite(dd), np.maximum(dd, 0.0), np.inf), v, w, at


def save_stl(path, p, t):
    v = np.asarray(p, "<f4")[t]
    rec = np.zeros(len(t), np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]))
    rec["n"], rec["v"] = _unit(np.cross(v[:, 1] - v[:, 0], v[:, 2] - v[:, 0]).astype(float)), v
    with open(path, "wb") as f:
        f.write(b"fusion-mcp".ljust(80, b" ") + struct.pack("<I", len(t)))
        rec.tofile(f)


# ==========================================================================
# Looking up nearby triangles
# ==========================================================================
class Lists:
    """For each of n places, the triangles worth looking at: idx[start:start+count]."""

    def __init__(self, start, count, idx):
        self.start, self.count, self.idx = start, count, idx

    def of(self, k):
        return Lists(self.start[k], self.count[k], self.idx)

    def plus(self, other):
        return Lists(np.concatenate([self.start, other.start + len(self.idx)]),
                     np.concatenate([self.count, other.count]),
                     np.concatenate([self.idx, other.idx]))


def _runs(count):
    """Cut the places into runs of at most about PAIRS pairs."""
    total = np.cumsum(count)
    a = 0
    while a < len(count):
        done = total[a - 1] if a else 0
        b = max(a + 1, int(np.searchsorted(total, done + PAIRS, "right")))
        yield a, b
        a = b


def _each_run(work, count):
    """work(a, b) for every run, on a few threads when there is enough to do: numpy
    lets go of Python's lock while it computes."""
    runs = list(_runs(count))
    if len(runs) < 4 or THREADS < 2:
        return [work(a, b) for a, b in runs]
    global _pool
    if _pool is None:
        _pool = ThreadPoolExecutor(THREADS, "fusion_mesh")
    return list(_pool.map(lambda r: work(*r), runs))


_pool = None


def _pairs(ls, a, b):
    c = ls.count[a:b]
    first = np.concatenate([[0], np.cumsum(c)[:-1]]).astype(np.int64)
    k = ls.idx[np.repeat(ls.start[a:b] - first, c) + np.arange(int(c.sum()))]
    return c, first, k


def nearest(mesh, p, ls, keep=None):
    """The nearest point of the mesh to each p, among its list. Returns signed
    distance, triangle, v, w, feature (inf where the list is empty). With keep =
    (how much further than the nearest, or than nothing) it also returns the lists
    cut down to the triangles that close: keep = (extra, from_nearest)."""
    n = len(p)
    d, tri = np.full(n, np.inf), np.zeros(n, np.int64)
    v, w, at = np.zeros(n), np.zeros(n), np.zeros(n, np.int8)
    counts = np.zeros(n, np.int64)
    some = np.flatnonzero(ls.count)
    s = ls.of(some)

    def work(a, b):
        c, first, k = _pairs(s, a, b)
        own = np.repeat(np.arange(b - a), c)
        g = some[a:b]
        dd, vv, ww, code = mesh.closest(p[g][own], k)
        best = np.minimum.reduceat(dd, first)
        hit = np.flatnonzero(dd == best[own])
        hit = hit[np.concatenate([[True], own[hit][1:] != own[hit][:-1]])]
        d[g], tri[g], v[g], w[g], at[g] = np.sqrt(best), k[hit], vv[hit], ww[hit], code[hit]
        if keep:
            extra, relative = keep
            far = extra + (np.sqrt(best) if relative else np.zeros(b - a))
            ok = dd <= (far * far)[own]
            counts[g] = np.bincount(own[ok], minlength=b - a)
            return k[ok]
    left = _each_run(work, s.count)
    if keep:
        idx = np.concatenate(left) if left else np.zeros(0, np.int64)
        start = np.concatenate([[0], np.cumsum(counts)[:-1]]).astype(np.int64)
        return d, tri, v, w, at, Lists(start, counts, idx)
    return d, tri, v, w, at


def near(mesh, p, reach=None, pad=0.0):
    """For each p: the triangles within `reach` of it - or, without a reach, all those
    that could be the nearest one to it, or to a point up to pad away. The points are split into ever smaller
    boxes, and each box only looks at what was close to the box around it."""
    lo = p.min(0)
    size = max(float((p.max(0) - lo).max()), 1e-6)
    levels = max(1, min(16, int(math.ceil(math.log2(max(len(p), 2)) / 2)) + 1))
    q = np.minimum((p - lo) / (size * 1.0000001) * 2 ** levels, 2 ** levels - 1).astype(np.int64)
    where = np.zeros(len(p), np.int64)
    ls = Lists(np.zeros(1, np.int64), np.array([len(mesh.t)]), np.arange(len(mesh.t)))
    for lev in range(levels, -1, -1):
        b = q >> lev
        key = (b[:, 0] << 40) | (b[:, 1] << 20) | b[:, 2]
        u, one, new = np.unique(key, return_index=True, return_inverse=True)
        new = new.reshape(-1)
        side = size * 2.0 ** lev / 2 ** levels
        r = side * math.sqrt(3) / 2 * 1.001
        ls = nearest(mesh, lo + (b[one] + 0.5) * side, ls.of(where[one]),
                     (r + reach, False) if reach is not None else (2 * (r + pad), True))[5]
        where = new
    return ls.of(where)


class Index:
    """near() with a memory, for points that keep coming back to the same region: the
    triangles worth looking at are kept for every cell of `size` a point has been in.
    A cell's list is picked from that of the cell four times its size around it."""

    def __init__(self, mesh, size):
        self.mesh, self.size, self.lo = mesh, size, mesh.lo - 4096 * size
        self.known = [(np.zeros(0, np.int64), Lists(*np.zeros((3, 0), np.int64))) for _ in range(4)]

    def of(self, p, lev=0):
        side = self.size * 4 ** lev
        q = np.floor((p - self.lo) / side).astype(np.int64)
        key = (q[:, 0] << 42) | (q[:, 1] << 21) | q[:, 2]
        keys, ls = self.known[lev]
        u, one = np.unique(key, return_index=True)
        fresh = one if not len(keys) else one[
            keys[np.minimum(np.searchsorted(keys, u), len(keys) - 1)] != u]
        if len(fresh):
            mid = self.lo + (q[fresh] + 0.5) * side
            n = len(self.mesh.t)
            wide = (self.of(mid, lev + 1) if lev + 1 < len(self.known) else
                    Lists(np.zeros(len(mid), np.int64), np.full(len(mid), n), np.arange(n)))
            new = nearest(self.mesh, mid, wide, (side * math.sqrt(3) * 1.001, True))[5]
            keys = np.concatenate([keys, key[fresh]])
            order = np.argsort(keys)
            keys, ls = keys[order], ls.plus(new).of(order)
            self.known[lev] = keys, ls
        return ls.of(np.searchsorted(keys, key))


def _inside(mesh, p):
    """Whether each p is inside, from how much of the view all around it the mesh fills:
    slow, and right for any closed mesh."""
    out = np.zeros(len(p), bool)
    step = max(1, 400_000 // len(mesh.t))
    b, c = mesh.a + mesh.ab, mesh.a + mesh.ac
    for i in range(0, len(p), step):
        q = p[i:i + step, None]
        u, v, w = mesh.a - q, b - q, c - q
        lu, lv, lw = (np.sqrt(_last(x, x)) for x in (u, v, w))
        full = _last(u, np.cross(v, w))
        part = lu * lv * lw + _last(u, v) * lw + _last(v, w) * lu + _last(w, u) * lv
        out[i:i + step] = np.arctan2(full, part).sum(1) > math.pi
    return out


def _side(mesh, p, d, k, v, w, at):
    """The nearest points themselves, and -1 for each p inside the mesh, else 1."""
    q = mesh.a[k] + v[:, None] * mesh.ab[k] + w[:, None] * mesh.ac[k]
    # an empty list is a mesh too far away to matter, never one we are inside of
    inside = (_dot(p - q, mesh.side[k, at]) < 0) & np.isfinite(d)
    if mesh.folded is not None:
        odd = np.flatnonzero(mesh.folded[k] & np.isfinite(d))
        if len(odd):
            inside[odd] = _inside(mesh, p[odd])
    return q, np.where(inside, -1.0, 1.0)


def signed(mesh, p, ls, keep=None):
    """Signed distance (outside is positive), outward direction and nearest point; with
    keep, also the lists cut down as nearest() does."""
    d, k, v, w, at, *less = nearest(mesh, p, ls, keep)
    q, s = _side(mesh, p, d, k, v, w, at)
    way = p - q
    # The shading normal, so that the facets of a round surface do not show in what
    # is built on it. Around a sharp edge the direction to the point takes over.
    m = _unit(mesh.n[k, 0] * (1 - v - w)[:, None] + mesh.n[k, 1] * v[:, None]
              + mesh.n[k, 2] * w[:, None])
    way = way * (s / np.where((d > 1e-4) & np.isfinite(d), d, 1.0))[:, None]
    a, b = math.cos(math.radians(8)), math.cos(math.radians(20))
    t = np.clip((a - _dot(way, m)) / (a - b), 0.0, 1.0)
    t = np.where(d > 1e-4, t * t * (3 - 2 * t), 0.0)[:, None]
    return (d * s, _unit(m * (1 - t) + way * t), q, *less)


def first_hit(mesh, p, way, reach, ls):
    """How far a ray runs from each p until it meets the mesh (inf: further than
    reach), and the triangle it meets."""
    far, tri = np.full(len(p), np.inf), np.full(len(p), -1)
    some = np.flatnonzero(ls.count)
    s = ls.of(some)

    def work(a, b):
        c, first, k = _pairs(s, a, b)
        own = np.repeat(np.arange(b - a), c)
        o, d = p[some[a:b]][own], way[some[a:b]][own]
        h = np.cross(d, mesh.ac[k])
        det = _dot(mesh.ab[k], h)
        with np.errstate(divide="ignore", invalid="ignore"):
            f = 1.0 / det
            g = o - mesh.a[k]
            u = f * _dot(g, h)
            r = np.cross(g, mesh.ab[k])
            v = f * _dot(d, r)
            x = f * _dot(mesh.ac[k], r)
            ok = (np.abs(det) > 1e-14) & (u >= -1e-9) & (v >= -1e-9) & (u + v <= 1 + 1e-9) & (
                x > 1e-3) & (x <= reach)
        x = np.where(ok, x, np.inf)
        best = np.minimum.reduceat(x, first)
        hit = np.flatnonzero((x == best[own]) & ok)
        if len(hit):
            hit = hit[np.concatenate([[True], own[hit][1:] != own[hit][:-1]])]
            g = some[a:b][own[hit]]
            far[g], tri[g] = x[hit], k[hit]
    _each_run(work, s.count)
    return far, tri


# ==========================================================================
# Print check
# ==========================================================================
WAYS_UP = {"z": (0, 0, 1), "-z": (0, 0, -1), "x": (1, 0, 0), "-x": (-1, 0, 0),
           "y": (0, 1, 0), "-y": (0, -1, 0)}
NEAR_BED = 0.5              # mm: lower than this the bed carries it, or as good as
LAYER = 0.2                 # mm: a dip shallower than one layer is printed along with the rest
REACH = 2.5                 # mm: a printer carries on this far over nothing
BRIDGE = 10.0               # mm: and this far from one side to the other
STANDS = 20.0               # mm2 on the bed that hold a part


def _frame(up):
    """Two directions across `up`, and up."""
    u = np.array(WAYS_UP[up], float)
    a = np.array((1.0, 0, 0)) if abs(u[0]) < 0.5 else np.array((0, 1.0, 0))
    return np.stack([a, np.cross(u, a), u])


def hull(q):
    """The convex outline of 2-D points, counter-clockwise."""
    q = np.unique(np.round(q, 6), axis=0)
    if len(q) < 3:
        return q
    out = []
    for run in (q, q[::-1]):
        part = []
        for c in run:
            while len(part) > 1 and ((part[-1][0] - part[-2][0]) * (c[1] - part[-2][1])
                                     - (part[-1][1] - part[-2][1]) * (c[0] - part[-2][0])) <= 0:
                part.pop()
            part.append(c)
        out += part[:-1]
    return np.array(out)


def fit(flat, bed):
    """The turn in degrees at which an outline fits the bed, or None."""
    h = hull(flat)
    for deg in np.arange(0.0, 180.0, 0.5):
        c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
        w, d = np.ptp(h @ np.array([[c, s], [-s, c]]), axis=0)
        if w <= bed[0] + 1e-6 and d <= bed[1] + 1e-6:
            return float(deg)
    return None


def samples(mesh, faces, n):
    """About n points spread evenly over some of the triangles, always the same ones:
    points, triangle of each, and the area each stands for."""
    area = mesh.area[faces]
    total = float(area.sum())
    if total <= 0:
        return np.zeros((0, 3)), np.zeros(0, np.int64), 0.0
    rng = np.random.default_rng(0)
    at = np.searchsorted(np.cumsum(area), (np.arange(n) + 0.5) / n * total)
    k = faces[np.minimum(at, len(faces) - 1)]
    r = np.sqrt(rng.random(n))
    v, w = r * (1 - (s := rng.random(n))), r * s
    return mesh.a[k] + v[:, None] * mesh.ab[k] + w[:, None] * mesh.ac[k], k, total / n


def _segments(p, a, b):
    """Distance from each p to the nearest of the segments a-b (both 2-D)."""
    out = np.full(len(p), np.inf)
    ab = b - a
    ll = np.maximum((ab * ab).sum(1), 1e-18)
    for i in range(0, len(p), 500):
        ap = p[i:i + 500, None, :] - a[None]
        t = np.clip((ap * ab[None]).sum(2) / ll, 0, 1)
        e = ap - t[..., None] * ab[None]
        out[i:i + 500] = np.sqrt((e * e).sum(2).min(1))
    return out


def _across(p, a, b, za, zb):
    """The shortest way across p from carrier to carrier, for 2-D points between the
    segments a-b at heights za-zb: what a printer has to bridge there. inf: no two
    carriers of the same height lie on opposite sides."""
    out = np.full(len(p), np.inf)
    ab = b - a
    for deg in np.arange(0.0, 180.0, 15.0):
        d = np.array((math.cos(math.radians(deg)), math.sin(math.radians(deg))))
        det = d[0] * ab[:, 1] - d[1] * ab[:, 0]
        ok = np.flatnonzero(np.abs(det) > 1e-9)
        if not len(ok):
            continue
        g = a[ok][None] - p[:, None]
        with np.errstate(over="ignore"):
            t = (g[..., 0] * ab[ok, 1] - g[..., 1] * ab[ok, 0]) / det[ok]       # along d
            s = (g[..., 0] * d[1] - g[..., 1] * d[0]) / det[ok]                 # along a-b
        on = (s >= -1e-6) & (s <= 1 + 1e-6)
        z = za[ok] + np.clip(s, 0, 1) * (zb - za)[ok]
        ahead, behind = np.where(on & (t >= 0), t, np.inf), np.where(on & (t < 0), -t, np.inf)
        i, j, every = ahead.argmin(1), behind.argmin(1), np.arange(len(p))
        level = np.abs(z[every, i] - z[every, j]) < 1.0
        out = np.minimum(out, np.where(level, ahead[every, i] + behind[every, j], np.inf))
    return out


def lying(mesh, up, steep):
    """How the body prints this way up. steep: how far a surface may lean out from
    upright, in degrees."""
    fr = _frame(up)
    q = mesh.p @ fr.T
    z = q[:, 2] - q[:, 2].min()
    top = z[mesh.t].max(1)
    down = -(mesh.fn @ fr[2])
    bed = (top < 0.05) & (down > 0.99)
    over = (down > math.sin(math.radians(min(steep + 1.0, 89.0)))) & (top > NEAR_BED)
    return dict(up=up, frame=fr, q=q, z=z, height=float(z.max()), bed=bed, over=over, down=down,
                contact=float(mesh.area[bed].sum()), hanging=float(mesh.area[over].sum()))


def raised(mesh, lay):
    """(area, height, place) of a flat underside that hangs just above the bed because
    something sticks out below it, or None when the body stands, or has no such face."""
    if lay["contact"] >= STANDS:
        return None
    f = np.flatnonzero(lay["down"] > 0.999)
    high = lay["z"][mesh.t[f]].mean(1)
    near_bed = (high >= 0.05) & (high <= 2.0)       # closer than that it prints as if it lay there
    f, high = f[near_bed], high[near_bed]
    if not len(f):
        return None
    level, which = np.unique(np.round(high, 1), return_inverse=True)
    area = np.bincount(which.reshape(-1), mesh.area[f])
    k = int(area.argmax())
    if area[k] < max(STANDS, 5 * lay["contact"]):
        return None
    return float(area[k]), float(high[which.reshape(-1) == k].mean()), mesh.p[int(lay["z"].argmin())]


def overhangs(mesh, lay):
    """The patches that lean out too far: area, middle, lean in degrees, how far their
    furthest point is, sideways, from anything that carries it, and the widest gap to be
    bridged if all of the patch is carried on two sides (else inf)."""
    f = np.flatnonzero(lay["over"])
    if not len(f):
        return []
    number = np.full(len(mesh.t), -1)
    number[f] = np.arange(len(f))
    nb = mesh.next_to[f]
    other = np.where(nb >= 0, number[nb], -1)
    i, e = np.nonzero(other >= 0)
    lab = components(len(f), i, other[i, e])
    # an edge carries the patch when the surface beyond it goes on downwards
    i, e = np.nonzero((other < 0) & (nb >= 0))
    corner = mesh.t[nb[i, e]]
    a, b = mesh.t[f[i], e], mesh.t[f[i], (e + 1) % 3]
    third = np.where((corner != a[:, None]) & (corner != b[:, None]), corner, -1).max(1)
    held = lay["z"][third] < np.minimum(lay["z"][a], lay["z"][b]) - 1e-6
    q = lay["q"][:, :2]
    out = []
    for c in range(int(lab.max()) + 1):
        mine = f[lab == c]
        area = float(mesh.area[mine].sum())
        s = held & (lab[i] == c)
        pa, pb = q[a[s]], q[b[s]]
        low = np.unique(mesh.t[mine])
        low = low[lay["z"][low] <= NEAR_BED]            # lies on the bed there
        pa, pb = np.concatenate([pa, q[low]]), np.concatenate([pb, q[low]])
        pts, k, _each = samples(mesh, mine, int(min(1500, max(60, area * 4))))
        pts = pts @ lay["frame"][:2].T
        reach = float(_segments(pts, pa, pb).max()) if len(pa) else math.inf
        span = math.inf
        if REACH < reach <= BRIDGE / 2:
            span = float(_across(pts[::max(1, len(pts) // 300)], q[a[s]], q[b[s]],
                                 lay["z"][a[s]], lay["z"][b[s]]).max())
        mid = (mesh.a[mine] + (mesh.ab[mine] + mesh.ac[mine]) / 3 * 1.0)
        mid = (mid * mesh.area[mine][:, None]).sum(0) / area
        near_mid = mine[np.argmin(((mesh.a[mine] + (mesh.ab[mine] + mesh.ac[mine]) / 3 - mid) ** 2).sum(1))]
        out.append(dict(area=area, reach=reach, span=span, at=mesh.a[near_mid] + (mesh.ab[near_mid] + mesh.ac[near_mid]) / 3,
                        lean=math.degrees(math.asin(min(1.0, float(lay["down"][mine].max()))))))
    return sorted(out, key=lambda o: -min(o["reach"], 1e6) * 1e6 - o["area"])


def mid_air(mesh, lay):
    """Places where the print would start with nothing under it: low points of the
    material, above the bed."""
    z, t = lay["z"], mesh.t
    i, j = np.concatenate([t[:, 0], t[:, 1], t[:, 2]]), np.concatenate([t[:, 1], t[:, 2], t[:, 0]])
    level = np.abs(z[i] - z[j]) < 1e-4
    lab = components(len(z), i[level], j[level])
    lower = np.zeros(int(lab.max()) + 1, bool)
    lower[lab[i[z[i] > z[j] + 1e-4]]] = True            # something of it is lower down
    lower[lab[j[z[j] > z[i] + 1e-4]]] = True
    floor = np.full(len(lower), np.inf)
    np.minimum.at(floor, lab, z)
    # the bottom of a hollow is a low point too, but there the material is below
    face = np.zeros(len(lower))
    for c in range(3):
        np.add.at(face, lab[t[:, c]], mesh.area * -lay["down"])
    bad = np.flatnonzero(~lower & (floor > NEAR_BED) & (face < 0))
    if not len(bad):
        return []
    a, b = np.concatenate([i, j]), np.concatenate([j, i])
    order = np.argsort(a, kind="stable")
    first = np.searchsorted(a[order], np.arange(len(z) + 1)).tolist()
    b, height = b[order].tolist(), z.tolist()

    def carried(seeds, low):
        """Does the surface get lower than this without first rising by a layer?"""
        seen, todo = set(seeds), list(seeds)
        while todo:
            v = todo.pop()
            for w in b[first[v]:first[v + 1]]:
                if height[w] < low - 1e-4:
                    return True
                if height[w] < low + LAYER and w not in seen:
                    seen.add(w)
                    todo.append(w)
        return False
    out = []
    for c in bad:
        here = np.flatnonzero(lab == c)
        if not carried(here.tolist(), float(floor[c])):
            out.append(mesh.p[here].mean(0))
    return out


def _clusters(p, size):
    """Group points that lie within about `size` of each other."""
    q = np.floor((p - p.min(0)) / size).astype(np.int64) + 1
    key = (q[:, 0] << 40) | (q[:, 1] << 20) | q[:, 2]
    u, inv = np.unique(key, return_inverse=True)
    i, j = [], []
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for dz in (-1, 0, 1):
                w = u + (dx << 40) + (dy << 20) + dz
                at = np.minimum(np.searchsorted(u, w), len(u) - 1)
                ok = np.flatnonzero(u[at] == w)
                i.append(ok)
                j.append(at[ok])
    return components(len(u), np.concatenate(i), np.concatenate(j))[inv.reshape(-1)]


def thin(mesh, limit, outside=False, n=None):
    """Where the material (or, outside, the gap between two walls) is thinner than
    limit: [(thinnest, area, place)]. Measured straight through from many points; two
    surfaces that meet in an edge do not count."""
    n = n or int(min(40000, max(4000, mesh.area.sum() * 2)))
    p, k, each = samples(mesh, np.arange(len(mesh.t)), n)
    way = mesh.fn[k] * (1.0 if outside else -1.0)
    far, hit = first_hit(mesh, p, way, limit, near(mesh, p, limit))
    ok = np.flatnonzero(np.isfinite(far))
    ok = ok[_dot(mesh.fn[k[ok]], mesh.fn[hit[ok]]) < -0.94]     # facing away from each other
    if not len(ok):
        return []
    lab = _clusters(p[ok], max(3.0, 2.5 * math.sqrt(each)))
    out = []
    for c in range(int(lab.max()) + 1):
        m = ok[lab == c]
        if len(m) < 3:
            continue                    # one or two points: a flaw of the mesh, not a wall
        b = m[np.argmin(far[m])]
        out.append((float(far[b]), len(m) * each / 2, p[b]))
    return sorted(out, key=lambda o: -o[1])


def gap(a, b):
    """The smallest distance between two meshes (negative: how deep one is in the
    other, as far as the sampled points show) and where."""
    best = (math.inf, None)
    for m, o in ((a, b), (b, a)):
        p = np.concatenate([m.p, samples(m, np.arange(len(m.t)), 6000)[0]])
        d, _g, q = signed(o, p, near(o, p))
        i = int(np.argmin(d))
        if d[i] < best[0]:
            best = (float(d[i]), (p[i] + q[i]) / 2)
    return best


def meeting(a, b, limit=1.0):
    """How two bodies that touch meet, from rays between their surfaces: (whether one can
    simply be lifted off the other, place of the contact, direction from a to b there) and
    (smallest clearance beside that, place) or None. Either is None if there is nothing."""
    gaps, places, ways = [], [], []
    for m, o, s in ((a, b, 1.0), (b, a, -1.0)):
        lo, hi = m.p[m.t].min(1), m.p[m.t].max(1)
        f = np.flatnonzero(((lo <= o.hi + limit) & (hi >= o.lo - limit)).all(1))
        if not len(f):
            continue
        p, k, _each = samples(m, f, int(min(30000, max(3000, m.area[f].sum() * 4))))
        n = m.fn[k]
        start = p - 0.05 * n            # from just inside, or contact would not be met
        far, hit = first_hit(o, start, n, limit + 0.05, near(o, start, limit + 0.05))
        ok = np.flatnonzero(np.isfinite(far))
        ok = ok[_dot(n[ok], o.fn[hit[ok]]) < -0.94]
        gaps.append(far[ok] - 0.05)
        places.append(p[ok])
        ways.append(s * n[ok])
    if not gaps or not sum(len(g) for g in gaps):
        return None, None
    g, p, w = np.concatenate(gaps), np.concatenate(places), np.concatenate(ways)
    on, beside = g < 0.03, g >= 0.03
    touch = clear = None
    if on.any():
        # is there a direction that leads away from every face in contact?
        tries = np.array([(x, y, z) for x in (-1, 0, 1) for y in (-1, 0, 1) for z in (-1, 0, 1)
                          if x or y or z] + [w[on].mean(0)], float)
        free = np.sort(_unit(tries) @ w[on].T, axis=1)[:, int(0.01 * on.sum())]
        mean = w[on].mean(0)
        touch = (bool(free.max() > 0.05), p[on][np.argmin(((p[on] - p[on].mean(0)) ** 2).sum(1))], mean)
    if beside.sum() >= 5:
        order = np.flatnonzero(beside)[np.argsort(g[beside])]
        k = order[int(0.02 * len(order))]       # facets of round faces stand out a little
        clear = (float(g[k]), p[k])
    return touch, clear


def best_side(mesh, lay, bed, steep):
    """(how the body prints on its best side if that is clearly better than `lay`, else
    None; whether any side fits the bed)"""
    def rank(q):
        q["fits"] = q["height"] <= bed[2] + 1e-6 and fit(q["q"][:, :2], bed) is not None
        q["stuck"] = raised(mesh, q) is not None
        return not q["fits"], q["contact"] < STANDS and not q["stuck"]
    ways = sorted((lying(mesh, w, steep) for w in WAYS_UP),
                  key=lambda q: rank(q) + (round(q["hanging"]), q["stuck"], q["height"]))
    best, now = ways[0], rank(lay)
    better = rank(best) < now or (rank(best) == now and (
        best["hanging"] < 0.7 * lay["hanging"] - 1
        or (lay["stuck"] and not best["stuck"] and best["hanging"] <= lay["hanging"] + 1)))
    return best if better else None, any(q["fits"] for q in ways)


def _place(p):
    return "(%.1f, %.1f, %.1f)" % tuple(np.asarray(p) + 0.0)


def check_body(name, kind, mesh, bed, up, steep, wall, slot):
    """-> (lines about it, warnings)"""
    say, warn = [], []
    lay = lying(mesh, up, steep)
    size = np.ptp(lay["q"], axis=0)
    v = mesh.volume()
    say.append("%s %r: %.1f x %.1f mm on the bed, %.1f mm tall, %.2f cm3" % (
        kind, name, size[0], size[1], size[2], v / 1000))
    # a sound solid
    if mesh.open_edges:
        warn.append("is not watertight: %d open edge(s)" % mesh.open_edges)
    shells = mesh.shells()
    solid = [s for s in shells if s[0] > 1e-6]
    hollow = [s for s in shells if s[0] < -1e-6]
    if len(solid) > 1:
        warn.append("is %d separate pieces (%s cm3)" % (len(solid), ", ".join(
            "%.3f" % (s[0] / 1000) for s in sorted(solid, reverse=True)[:5])))
    if hollow:
        say.append("  %d closed hollow(s) inside, %.2f cm3" % (
            len(hollow), -sum(s[0] for s in hollow) / 1000))
    # the bed
    turn = fit(lay["q"][:, :2], bed)
    bed_txt = "%g x %g x %g mm bed" % tuple(bed)
    if size[2] > bed[2] + 1e-6:
        warn.append("is %.1f mm tall, more than the %s allows" % (size[2], bed_txt))
    if turn is None:
        warn.append("does not fit the %s at any angle" % bed_txt)
    elif turn:
        warn.append("only fits the %s when turned by %g degrees" % (bed_txt, turn))
    elif size[2] <= bed[2] + 1e-6:
        say.append("  fits the " + bed_txt)
    # standing on it
    foot = hull(lay["q"][np.unique(mesh.t[lay["bed"]]), :2]) if lay["bed"].any() else np.zeros((0, 2))
    low = raised(mesh, lay)
    if low:
        warn.append("does not lie flat: a flat face of %.0f mm2 is %.2f mm above the bed, because "
                    "something sticks out below it at %s" % (low[0], low[1], _place(low[2])))
    elif lay["contact"] < 1.0:
        warn.append("touches the bed only in a point or along a line")
    else:
        say.append("  stands on %.0f mm2" % lay["contact"])
        c = ((3 * mesh.a + mesh.ab + mesh.ac) * _dot(mesh.a, np.cross(
            mesh.a + mesh.ab, mesh.a + mesh.ac))[:, None]).sum(0) / 24.0 / v if v > 0 else None
        if c is not None and len(foot) > 2:
            c = (lay["frame"] @ c)[:2]
            nxt = np.roll(foot, -1, 0) - foot
            if ((nxt[:, 0] * (c[1] - foot[:, 1]) - nxt[:, 1] * (c[0] - foot[:, 0])) < 0).any():
                warn.append("tips over: its weight is not above what stands on the bed")
    # overhangs
    patches = [o for o in overhangs(mesh, lay) if o["area"] >= 0.5]
    bridges = [o for o in patches if o["reach"] > REACH and o["span"] <= BRIDGE]
    big = [o for o in patches if o["reach"] > REACH and o["span"] > BRIDGE]
    for o in big[:4]:
        warn.append("overhang of %.0f mm2 at %s, leaning up to %.0f degrees from upright, %s" % (
            o["area"], _place(o["at"]), o["lean"],
            "with nothing beside it to carry it" if math.isinf(o["reach"]) else
            "up to %.1f mm out from what carries it" % o["reach"]))
    if len(big) > 4:
        warn.append("%d more overhangs, %.0f mm2 together" % (
            len(big) - 4, sum(o["area"] for o in big[4:])))
    small = len(patches) - len(big) - len(bridges)
    if small:
        say.append("  %d small overhang(s) beyond %g degrees, none more than %g mm from what "
                   "carries it" % (small, steep, REACH))
    if bridges:
        say.append("  %d bridge(s) carried on both sides, the widest %.1f mm: most printers manage "
                   "that" % (len(bridges), max(o["span"] for o in bridges)))
    if not patches:
        say.append("  no overhangs beyond %g degrees" % steep)
    air = mid_air(mesh, lay)
    if air:
        warn.append("%d place(s) start in mid-air, e.g. %s - they need support" % (
            len(air), ", ".join(_place(p) for p in air[:3])))
    # walls and slots
    for outside, limit, what, ends in (
            (False, wall, "wall", "thinner than %g mm" % wall),
            (True, slot, "slot", "narrower than %g mm: it will print shut" % slot)):
        spots = [s for s in thin(mesh, limit, outside) if s[1] >= 0.25] if limit > 0 else []
        for t, area, p in spots[:4]:
            warn.append("%s of %.2f mm at %s, %s (about %.0f mm2)" % (what, t, _place(p), ends, area))
        if len(spots) > 4:
            warn.append("%d more such %ss" % (len(spots) - 4, what))
        if not spots and limit > 0 and not outside:
            say.append("  no walls thinner than %g mm" % wall)
    # another way up?
    if big or air or low or lay["contact"] < 1.0 or turn is None or size[2] > bed[2] + 1e-6:
        q, fits = best_side(mesh, lay, bed, steep)
        if q:
            stuck = raised(mesh, q)
            say.append("  better with %s up: %.0f mm2 of overhang instead of %.0f, standing on "
                       "%.0f mm2, %.1f mm tall%s" % (
                           q["up"], q["hanging"], lay["hanging"], stuck[0] if stuck else q["contact"],
                           q["height"], " - once what sticks out below that face, at %s, is gone"
                           % _place(stuck[2]) if stuck else ""))
        if not fits:
            say.append("  no side up fits that bed: split it, or make it smaller")
    return say, warn


def print_check(head, bed, up, steep, wall, clearance):
    """The report. head: read_dump()'s, with exact gaps between solids in `pairs`."""
    lines, count = [], 0
    for b in head["bodies"]:
        say, warn = check_body(b["name"], b["kind"], b["mesh"], bed, up, steep, wall,
                               min(clearance, 0.2))
        # a sound body in one line, so that the others stand out
        lines += ([say[0] + " - nothing found"] + [s for s in say[1:] if "hollow" in s or "small" in s or "bridge" in s]
                  if not warn else say) + ["  WARNING: it " + w if w.split()[0] in ("is", "does", "only", "touches", "tips")
                        else "  WARNING: " + w for w in warn]
        count += len(warn)
    pairs = [(p["a"], p["b"], p["gap"], p["at"], p["overlap"]) for p in head["pairs"]]
    by = {b["name"]: b["mesh"] for b in head["bodies"]}
    solid = {b["name"] for b in head["bodies"] if b["kind"] == "solid"}
    names = [b["name"] for b in head["bodies"]]
    for i, a in enumerate(names):
        for c in names[i + 1:]:
            if a in solid and c in solid:
                continue                                # measured exactly in Fusion
            m, o = by[a], by[c]
            if (np.maximum(m.lo, o.lo) - np.minimum(m.hi, o.hi)).max() < clearance:
                g, at = gap(m, o)
                pairs.append((a, c, max(g, 0.0), at, None if g > -0.01 else -1.0))
    tight = 0
    fuse = "WARNING: %r and %r %s at %s: printed together they fuse, and printed apart they %s"
    for a, c, g, at, over in pairs:
        touch = clear = None
        if over:
            lines.append(fuse % (a, c, "overlap" + (" by %.1f mm3" % over if over > 0 else ""),
                                 _place(at), "do not fit"))
        elif g < 0.005:
            touch, clear = meeting(by[a], by[c])
            if touch and touch[0]:
                above = float(_unit(touch[2][None])[0] @ WAYS_UP[head.get("up") or up])
                lines.append("WARNING: %s at %s: fine once assembled, but print them apart or they "
                             "fuse (export_plate lays them out)" % (
                                 "%r rests on %r" % ((c, a) if above > 0 else (a, c)) if abs(above) > 0.5
                                 else "%r and %r touch" % (a, c), _place(touch[1])))
            else:
                lines.append(fuse % (a, c, "touch", _place(at), "fit tightly or not at all"))
        elif g < clearance - 1e-6:
            lines.append(fuse % (a, c, "are only %.2f mm apart" % g, _place(at),
                                 "fit tightly or not at all"))
        else:
            continue
        tight += 1
        if clear:
            short = clear[0] < clearance - 0.02         # as exact as the facets are
            tight += short
            lines.append("%sbeside that they are %.2f mm apart at the closest, at %s%s" % (
                "WARNING: " if short else "  ", clear[0], _place(clear[1]),
                ": less than %g mm, a tight fit" % clearance if short else ""))
    if len(names) > 1 and not tight:
        lines.append("gaps between the bodies: none smaller than %g mm" % clearance)
    count += tight
    lines.insert(0, "%d thing(s) to look at" % count if count else
                 "nothing found that would stop %s printing" % ("it" if len(names) == 1 else "these"))
    return "\n".join(lines)


# ==========================================================================
# Laying parts out for printing
# ==========================================================================
def pack(sizes, bed, gap):
    """Place rectangles on as few plates as a simple rule manages: the big ones first,
    each as far to the front, then to the left, as it goes. sizes: for each one the ways
    it may lie, [(width, depth), ...]. -> for each one (plate, which way, x, y)."""
    out, plates = [None] * len(sizes), []
    for i in sorted(range(len(sizes)), key=lambda i: (-max(sizes[i][0]), -min(sizes[i][0]))):
        for n in range(len(plates) + 1):
            if n == len(plates):
                plates.append(np.zeros((0, 4)))
            r, best = plates[n], None               # x, y and the far corner, with the gap
            xs, ys = np.unique(np.append(r[:, 2], 0.0)), np.unique(np.append(r[:, 3], 0.0))
            x, y = (v.reshape(-1) for v in np.meshgrid(xs, ys))
            for k, (w, d) in enumerate(sizes[i]):
                ok = (x + w <= bed[0] + 1e-6) & (y + d <= bed[1] + 1e-6)
                a, b = x[ok], y[ok]
                free = ~((a[:, None] < r[:, 2] - 1e-9) & (a[:, None] + w + gap > r[:, 0] + 1e-9) & (
                    b[:, None] < r[:, 3] - 1e-9) & (b[:, None] + d + gap > r[:, 1] + 1e-9)).any(1)
                for q in zip((b + d)[free].tolist(), a[free].tolist(), b[free].tolist()):
                    if best is None or q < best[0]:
                        best = q, k, w, d
            if best:
                (_far, a, b), k, w, d = best
                plates[n] = np.vstack([r, (a, b, a + w + gap, b + d + gap)])
                out[i] = n, k, a, b
                break
    # the middle of the bed is where it is warmest, and where nobody has to look for them
    for n, r in enumerate(plates):
        dx, dy = ((bed[c] - (r[:, 2 + c].max() - gap)) / 2 for c in (0, 1))
        out = [(m, k, a + dx, b + dy) if m == n else (m, k, a, b) for m, k, a, b in out]
    return out


def _turned(q, deg):
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    if deg % 90 == 0:
        c, s = float(round(c)), float(round(s))
    return q @ np.array([[c, s, 0], [-s, c, 0], [0, 0, 1.0]])


def save_3mf(path, objects, items):
    """objects: [(name, points, triangles)], items: [(number of the object, x, y)]."""
    xml, ms = '<?xml version="1.0" encoding="UTF-8"?>\n', "http://schemas.microsoft.com/3dmanufacturing/"
    ox = "http://schemas.openxmlformats.org/package/2006/"
    part = [xml, '<model unit="millimeter" xml:lang="en-US" xmlns="%score/2015/02"><resources>\n' % ms]
    for i, (name, p, t) in enumerate(objects, 1):
        part += ['<object id="%d" type="model" name=%s><mesh><vertices>\n' % (i, quoteattr(name)),
                 "".join('<vertex x="%.5f" y="%.5f" z="%.5f"/>\n' % q for q in map(tuple, (p + 0.0).tolist())),
                 "</vertices><triangles>\n",
                 "".join('<triangle v1="%d" v2="%d" v3="%d"/>\n' % q for q in map(tuple, t.tolist())),
                 "</triangles></mesh></object>\n"]
    part += ["</resources><build>\n"] + [
        '<item objectid="%d" transform="1 0 0 0 1 0 0 0 1 %.4f %.4f 0"/>\n' % (i + 1, x, y)
        for i, x, y in items] + ["</build></model>"]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", xml + (
            '<Types xmlns="%scontent-types"><Default Extension="rels" ContentType="application/vnd.'
            'openxmlformats-package.relationships+xml"/><Default Extension="model" ContentType='
            '"application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>' % ox))
        z.writestr("_rels/.rels", xml + (
            '<Relationships xmlns="%srelationships"><Relationship Target="/3D/3dmodel.model" Id="rel0" '
            'Type="%s2013/01/3dmodel"/></Relationships>' % (ox, ms)))
        z.writestr("3D/3dmodel.model", "".join(part).encode("utf-8"))


def export_plates(head, path, bed, steep, gap, parts):
    """Turn every body onto the side it prints best on, lay them out and write one 3MF
    for each plate. parts: {name: {"up": side, "copies": n}}. -> the report."""
    lines, lays, unknown = [], [], dict(parts)
    bed_txt = "%g x %g x %g mm bed" % tuple(bed)
    for b in head["bodies"]:
        own = parts.get(b["name"], parts.get(b.get("body"), {}))
        unknown.pop(b["name"], None)
        unknown.pop(b.get("body"), None)
        lay = lying(b["mesh"], own.get("up") or head["up"], steep)
        if not own.get("up"):
            lay = best_side(b["mesh"], lay, bed, steep)[0] or lay
        flat = lay["q"][:, :2]
        ways = []
        if lay["height"] <= bed[2] + 1e-6:
            w, d = np.ptp(flat, axis=0)
            ways = [t for t, x, y in ((0.0, w, d), (90.0, d, w)) if x <= bed[0] + 1e-6 and y <= bed[1] + 1e-6]
            turn = None if ways else fit(flat, bed)
            ways = ways or ([turn] if turn is not None else [])
        if not ways:
            raise ValueError("%r does not fit the %s%s: %.1f x %.1f mm and %.1f mm tall with %s up. Nothing "
                             "was written" % (b["name"], bed_txt, "" if own.get("up") else " on any side",
                                              *np.ptp(lay["q"], axis=0), lay["up"]))
        lays.append((b, lay, ways, int(own.get("copies", 1))))
    if unknown:
        raise ValueError("parts_json names %s, which is not among the bodies: %s" % (
            ", ".join(map(repr, unknown)), ", ".join(b["name"] for b in head["bodies"])))
    each = [i for i, q in enumerate(lays) for _ in range(q[3])]
    if len(each) > 150:
        raise ValueError("%d parts are too many to lay out (150 at most)" % len(each))
    sizes = [[tuple(np.ptp(_turned(lays[i][1]["q"], t), axis=0)[:2]) for t in lays[i][2]] for i in each]
    spots = pack(sizes, bed, gap)
    count = max(s[0] for s in spots) + 1
    for (b, lay, ways, copies) in lays:
        stuck = raised(b["mesh"], lay)
        lines.append("%s%r: %s, %.1f x %.1f mm, %.1f mm tall, standing on %.0f mm2" % (
            "%d x " % copies if copies > 1 else "", b["name"],
            "as it stands in the design" if lay["up"] == head["up"] else "turned, %s up" % lay["up"],
            *np.ptp(lay["q"], axis=0), lay["contact"]))
        if stuck:
            lines.append("*** WARNING: %r does not lie flat: something sticks out below its flat face at %s ***"
                         % (b["name"], _place(stuck[2])))
        elif lay["contact"] < STANDS:
            lines.append("*** WARNING: %r has hardly anything to stand on ***" % b["name"])
        if b["mesh"].open_edges:
            lines.append("*** WARNING: %r is not watertight - %d open edge(s). A slicer may repair or "
                         "misread it. ***" % (b["name"], b["mesh"].open_edges))
    stem, ext = os.path.splitext(path)
    for n in range(count):
        objects, number, items, names = [], {}, [], []
        for i, (m, k, x, y) in zip(each, spots):
            if m != n:
                continue
            b, lay, ways, _copies = lays[i]
            if (i, k) not in number:
                q = _turned(lay["q"], ways[k])
                number[i, k] = len(objects), q.min(0)
                objects.append((b["name"], q - q.min(0), b["mesh"].t))
            items.append((number[i, k][0], x, y))
            names.append(b["name"])
        out = path if count == 1 else "%s_%d%s" % (stem, n + 1, ext)
        save_3mf(out, objects, items)
        with zipfile.ZipFile(out) as z:
            found = z.read("3D/3dmodel.model").count(b"<triangle ")
        if found != sum(len(t) for _n, _p, t in objects):
            raise RuntimeError("%s came out incomplete" % out)
        lines.append("CONFIRMED: %s%s (%d bytes): %s" % (
            "plate %d of %d: " % (n + 1, count) if count > 1 else "", out, os.path.getsize(out), ", ".join(
                "%d x %s" % (names.count(q), q) if names.count(q) > 1 else q for q in dict.fromkeys(names))))
    return "\n".join(lines)


# ==========================================================================
# Melting bodies together
# ==========================================================================
def _corner_tables():
    """For each of the 256 ways the 8 corners of a cube can be inside or outside: to
    which sheet of the surface each of the 12 edges belongs (-1: not crossed), and how
    many sheets there are. Edge 4*axis + k; two sheets keep two vertices, so surfaces
    that merely pass close to each other do not get glued together."""
    edges, number = [], {}
    for ax in range(3):
        u, v = 1 << (ax + 1) % 3, 1 << (ax + 2) % 3
        for low in (0, u, u + v, v):
            number[(low, low + (1 << ax))] = len(edges)
            edges.append((low, low + (1 << ax)))
    faces = []
    for ax in range(3):
        u, v = 1 << (ax + 1) % 3, 1 << (ax + 2) % 3
        for base in (0, 1 << ax):
            faces.append([base, base + u, base + u + v, base + v])
    sheet, sheets = np.full((256, 12), -1, np.int8), np.zeros(256, np.int8)
    for case in range(256):
        inside = [case >> c & 1 for c in range(8)]
        group = {i: i for i, (a, b) in enumerate(edges) if inside[a] != inside[b]}

        def root(i):
            while group[i] != i:
                i = group[i]
            return i
        for f in faces:
            ring = [number[tuple(sorted((f[i], f[(i + 1) % 4])))] for i in range(4)]
            cut = [e for e in ring if e in group]
            if len(cut) == 2:
                group[root(cut[0])] = root(cut[1])
            elif len(cut) == 4:
                for i in range(4):                      # each inside corner by itself
                    if inside[f[i]]:
                        group[root(ring[i - 1])] = root(ring[i])
        roots = sorted({root(i) for i in group})
        for i in group:
            sheet[case, i] = roots.index(root(i))
        sheets[case] = len(roots)
    return np.array(edges), sheet, sheets


def _closest_free(g, b):
    """The shortest step x with g[i].x >= b[i] for up to four directions g[n, i]: x, and
    how many of them it rests on. b = -inf: no such condition. This is where a ball that
    touches those surfaces has its middle, seen from the point it should cover."""
    n = len(g)
    best, x, rests = np.full(n, np.inf), np.zeros((n, 3)), np.zeros(n, np.int64)

    def offer(v, ok, count):
        room = np.einsum("nij,nj->ni", g, v) - b
        size = _dot(v, v)
        ok = ok & (room >= -1e-7).all(1) & (size < best - 1e-12)
        best[ok], x[ok], rests[ok] = size[ok], v[ok], count
    offer(np.zeros((n, 3)), np.ones(n, bool), 0)
    real = np.isfinite(b)
    h = np.where(real, b, 0.0)
    m = g.shape[1]
    for i in range(m):
        offer(g[:, i] * h[:, i, None], real[:, i], 1)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        for i in range(m):
            for j in range(i + 1, m):
                c = _dot(g[:, i], g[:, j])
                s = 1 - c * c
                v = (((h[:, i] - c * h[:, j]) / s)[:, None] * g[:, i]
                     + ((h[:, j] - c * h[:, i]) / s)[:, None] * g[:, j])
                offer(np.nan_to_num(v), real[:, i] & real[:, j] & (s > 1e-10), 2)
                for k in range(j + 1, m):
                    jk, ki, ij = (np.cross(g[:, r], g[:, q]) for r, q in ((j, k), (k, i), (i, j)))
                    det = _dot(g[:, i], jk)
                    v = (h[:, i, None] * jk + h[:, j, None] * ki + h[:, k, None] * ij) / det[:, None]
                    offer(np.nan_to_num(v), real[:, i] & real[:, j] & real[:, k]
                          & (np.abs(det) > 1e-6), 3)
    # no room anywhere: the ball does not get in between them
    rests[~np.isfinite(best)] = -1
    return x, rests


class Melt:
    """The surface of several bodies run together with a rolling-ball fillet of radius R
    where they meet, as one closed mesh. Everywhere else it is the bodies' own surface."""

    def __init__(self, bodies, R, cutters, h):
        # float: numpy makes whole-number arrays from a whole number, and rounds in them
        R = float(R)
        self.bodies, self.R, self.cutters, self.h = bodies, R, cutters, float(h)
        self.all = bodies + cutters
        self.flush = self._flush_faces() if R > 0 else []
        self.index = [Index(m, R / 12 if R else h) for m in self.all]

    def to(self, i, p):
        """Signed distance to, direction from and nearest point of mesh i."""
        return signed(self.all[i], p, self.index[i].of(p))

    def _flush_faces(self):
        """The planes in which two or more bodies have a flat face, both facing the same
        way: undersides on the bed, ends cut off together. (direction, height)"""
        seen = []
        for m in self.bodies:
            off = _dot(m.fn, m.a)
            key = np.round(np.concatenate([m.fn * 1000, off[:, None] * 100], 1))
            _u, one, inv = np.unique(key, axis=0, return_index=True, return_inverse=True)
            size = np.bincount(inv.reshape(-1), m.area)
            seen.append([(m.fn[i], off[i]) for i in one[np.argsort(-size)[:300]]])
        out = []
        for i, mine in enumerate(seen):
            other = [q for s in seen[i + 1:] for q in s]
            if not other:
                break
            n, d = np.array([q[0] for q in other]), np.array([q[1] for q in other])
            for m, far in mine:
                if ((n @ m > 1 - 1e-6) & (np.abs(d - far) < 0.01)).any() and not any(
                        m @ q[0] > 1 - 1e-6 and abs(far - q[1]) < 0.01 for q in out):
                    out.append((m, far))
        return out

    def fill(self, p, d, g, enough):
        """roll(), but a fillet between faces that end flush ends flush as well. A ball
        would dip into its end, or bulge out of it."""
        inside, height, way = p.copy(), np.full(len(p), -np.inf), np.zeros((len(p), 3))
        ends = np.zeros((len(self.flush), len(p)), bool)
        for j, (m, far) in enumerate(self.flush):
            up = p @ m - far
            k = np.flatnonzero(np.abs(up) < 2 * self.R)
            if not len(k):
                continue
            q = p[k] + (0.01 - up[k])[:, None] * m          # just outside that plane
            on, close = np.zeros(len(k), int), np.zeros(len(k), int)
            for i in range(len(self.bodies)):
                e, _g, at = self.to(i, q)
                close += e < 2 * self.R
                on += (e < 2 * self.R) & (np.abs(at @ m - far) < 0.005)
            k = k[(on > 1) & (on == close)]
            ends[j, k] = True
            inside[k] -= (np.maximum(up[k], 0) + 0.01 * (up[k] > -0.01))[:, None] * m
            more = k[up[k] > height[k]]
            height[more], way[more] = up[more], m
        k = np.flatnonzero((inside != p).any(1))
        if len(k):
            d, g = d.copy(), g.copy()
            for i in range(len(self.bodies)):
                d[i, k], g[i, k] = self.to(i, inside[k])[:2]
        f, w = d.min(0), g[np.argmin(d, 0), np.arange(len(p))].copy()
        k = np.flatnonzero((f > 0) & (f < self.R))
        if len(k):
            f[k], w[k] = self.roll(inside[k], d[:, k], g[:, k], enough, ends[:, k])
        over = height > f
        return np.where(over, height, f), np.where(over[:, None], way, w)

    def roll(self, p, d, g, enough, ends):
        """Can a ball of radius R that touches none of the bodies cover the points p,
        which are outside them all? d[i], g[i]: distance to and direction from body i.
        -> signed distance to the filled shape and its direction. Below -enough it is
        only a bound."""
        R, h = self.R, self.h
        low, who = d.min(0), np.argmin(d, 0)
        f, way = low.copy(), g[who, np.arange(len(p))]
        close = d < 2 * R
        # most points are in no hollow: a full-size ball fits next to the nearest body
        full = p + (R - low)[:, None] * way
        free = np.ones(len(p), bool)
        for i in range(len(self.bodies)):
            k = np.flatnonzero(close[i] & (who != i) & free)
            if len(k):
                free[k] = self.to(i, full[k])[0] >= R - 1e-6
        go = np.flatnonzero(~free)
        if not len(go):
            return f, way
        edge = min(max(R / 4, 1.5 * h), R / 2)
        enough = max(enough, 1.2 * edge)
        new, w, across, _ok = self._settle(p[go], close[:, go], enough, d[:, go], g[:, go])
        # A web between two branches can be reached from the front, the back and above:
        # the ball that comes closest decides. Where two of them leave only a thin edge
        # standing, it is rounded: as a knife edge it could be neither meshed nor printed.
        k = np.flatnonzero(new < h)
        if len(k):
            q, first, side = p[go[k]], w[k], across[k]
            above = _unit(np.cross(first, side))
            for start in (-first, above, -above):
                f1, g1 = new[k], w[k]
                f2, g2, _a, ok = self._settle(q, close[:, go[k]], enough, start=q + R * start,
                                              ends=ends[:, go[k]])
                f2 = np.where(ok, f2, -np.inf)
                best, to = np.maximum(f1, f2), np.where((f2 > f1)[:, None], g2, g1)
                m = np.flatnonzero(ok)
                x, y, c = f1[m] + edge, f2[m] + edge, np.clip(_dot(g1[m], g2[m]), -0.9999, 1.0)
                on = (x > c * y) & (y > c * x) & (1 - c * c > 1e-6)
                m, x, y, c = m[on], x[on], y[on], c[on]
                s = 1 - c * c
                r = np.sqrt((x * x + y * y - 2 * c * x * y) / s)
                best[m] = np.minimum(r, 2 * edge) - edge
                to[m] = _unit(((x - c * y) / s)[:, None] * g1[m] + ((y - c * x) / s)[:, None] * g2[m])
                new[k], w[k] = best, to
        less = new < low[go]
        f[go[less]], way[go[less]] = new[less], w[less]
        return f, way

    def _settle(self, p, close, enough, d=None, g=None, start=None, ends=None):
        """Bring a ball that must cover p as close to p as the bodies let it. Without a
        start it grows from nothing at p to radius R, pushed away by what it touches, so
        it slides around edges instead of taking them for endless walls; with one it
        comes from there at full size, and must end where it is really free: clear of
        every body, and not beyond a flush end (ends: which of self.flush hold where).
        -> R less its distance, the direction towards it, the direction from one body it
        rests on to the other, and whether it came to rest."""
        R, n = self.R, len(p)
        c, grow = (p.copy(), 5) if start is None else (start.copy(), 0)
        at, dirs = (d.copy(), g.copy()) if start is None else (
            np.full(close.shape, np.inf), np.zeros(close.shape + (3,)))
        low = at.min(0) if start is None else np.full(n, R)
        f, way, across = np.full(n, -R), np.zeros((n, 3)), np.zeros((n, 3))
        rest, go = np.zeros(n, bool), np.arange(n)

        def look(moved, step):
            for i in range(len(self.bodies)):
                k = np.flatnonzero(close[i, go])
                if not len(k):
                    continue
                every = go[k]
                a, e, _q = self.to(i, c[every])
                if start is not None:
                    at[i, every], dirs[i, every] = a, e
                    continue
                # A body whose nearest side jumps elsewhere (an inside corner of its own)
                # goes on as the flat face it was: its own corners are not to be filled.
                was = dirs[i, every]
                turned = np.sqrt(_dot(e - was, e - was))
                same = turned * np.maximum(np.minimum(np.abs(a), at[i, every]), 0.02 * R) <= (
                    3 * step[k] + 0.1 * R)
                at[i, every] = np.where(same, a, at[i, every] + _dot(was, moved[k]))
                dirs[i, every] = np.where(same[:, None], e, was)
        if start is not None:
            look(None, None)            # from the side only what is really there counts
        for turn in range(grow + 40):
            r = low[go] + (R - low[go]) * (min(1.0, (turn + 1) / grow) if grow else 1.0)
            need = np.where(close[:, go], r - at[:, go] + np.einsum(
                "inj,nj->in", dirs[:, go], c[go] - p[go]), -np.inf)
            pick = np.argsort(-need, 0, kind="stable")[:4]
            x, rests = _closest_free(np.moveaxis(dirs[pick, go[None]], 0, 1),
                                     np.take_along_axis(need, pick, 0).T)
            size = np.sqrt(_dot(x, x))
            new = np.where(rests < 0, -R, np.maximum(r - size, -R))
            f[go], way[go] = new, x / np.maximum(size, 1e-9)[:, None]
            across[go] = dirs[pick[0], go] - dirs[pick[1], go]
            moved = p[go] + x - c[go]
            step = np.sqrt(_dot(moved, moved))
            still = (rests >= 0) & (turn >= grow) & (step < 5e-4 * R)
            deep = (rests > 1) & (new < -enough) & (turn >= (0 if grow else 2))
            rest[go] = still | deep
            on = ~(still | deep | (rests < 0))
            go, moved, step = go[on], moved[on], step[on]
            if not len(go):
                break
            c[go] += moved
            look(moved, step)
        else:
            rest[go] = step < 0.01 * R          # as good as at rest
        if start is not None:
            k = np.flatnonzero(rest)
            for i in range(len(self.bodies)):
                rest[k] &= self.to(i, c[k])[0] > 0.99 * R
            for (m, far), here in zip(self.flush, ends if ends is not None else ()):
                rest &= ~(here & (c @ m > far))
        return f, way, across, rest

    def at(self, p):
        """field() anywhere."""
        return self.field(p, [ix.of(p) for ix in self.index])

    def field(self, p, lists):
        """Signed distance to the melted shape, its direction, and where it is melted.
        lists: one Lists per mesh, for these points."""
        return self.combine(p, [signed(m, p, ls)[:2] for m, ls in zip(self.all, lists)],
                            3 * self.h)

    def combine(self, p, near_by, enough):
        """field(), given the distance to and direction from every mesh."""
        n = len(self.bodies)
        d, g = np.array([a for a, _g in near_by[:n]]), np.array([e for _a, e in near_by[:n]])
        who = np.argmin(d, 0)
        f, way = d[who, np.arange(len(p))], g[who, np.arange(len(p))]
        soft = np.zeros(len(p), bool)
        if self.R > 0 and n > 1:
            k = np.flatnonzero((f > 0) & (f < self.R) & ((d < 2 * self.R).sum(0) > 1))
            if len(k):
                a, e = self.fill(p[k], d[:, k], g[:, k], enough)
                less = a < f[k] - 1e-9
                f[k[less]], way[k[less]], soft[k[less]] = a[less], e[less], True
        for b, e in near_by[n:]:
            cut = -b > f
            f, way = np.where(cut, -b, f), np.where(cut[:, None], -e, way)
        return f, way, soft

    def nodes(self, origin, dims):
        """The grid points near the surface, found by halving boxes: numbers along the
        axes, distances, and for each mesh the triangles to look at."""
        h, n, R = self.h, len(self.bodies), self.R
        lev = int(math.ceil(math.log2(max(dims))))
        box = np.zeros((1, 3), np.int64)
        lists = [Lists(np.zeros(1, np.int64), np.array([len(m.t)]), np.arange(len(m.t)))
                 for m in self.all]
        octant = np.array([[i & 1, i >> 1 & 1, i >> 2 & 1] for i in range(8)])
        while True:
            side = 2 ** lev
            r = (side - 1) * h * math.sqrt(3) / 2
            mid = origin + (box * side + (side - 1) / 2.0) * h
            reach = r + 1.8 * h             # lists stay good for a cell beyond the box
            seen = []
            for i, m in enumerate(self.all):
                d, g, _q, lists[i] = signed(m, mid, lists[i], (2 * reach, True))
                seen.append((d, g))
            d = np.array([s[0] for s in seen])
            low, cut = d[:n].min(0), d[n:].min(0) if len(d) > n else np.full(len(mid), np.inf)
            edge = r + 2 * h                # further than this the box holds no surface
            if r > 2 * R and lev:
                keep = (low <= edge + R) & ((low >= -edge) | (cut <= edge)) & (cut >= -edge)
            else:
                f = self.combine(mid, seen, edge)[0]
                keep = np.abs(f) <= edge
            for i in range(len(d)):         # too far away to matter in this box
                far = np.maximum(2 * R + reach, low + 2 * reach) if i < n else edge + 2 * reach
                lists[i].count[d[i] > far] = 0
            at = np.flatnonzero(keep)
            if lev == 0:
                return box[at], f[at], [ls.of(at) for ls in lists]
            box = (box[at][:, None, :] * 2 + octant[None]).reshape(-1, 3)
            up = np.repeat(at, 8)
            ok = (box * 2 ** (lev - 1) < np.array(dims)).all(1)
            box, up = box[ok], up[ok]
            lists = [ls.of(up) for ls in lists]
            lev -= 1

    def _start(self, attempt):
        """Where the grid begins: with no grid plane close to a flat face, as a surface
        that runs exactly along one is a toss-up. Each attempt takes the next best."""
        lo, h = np.min([m.lo for m in self.bodies], 0), self.h
        for ax in range(3):
            at = np.concatenate([m.a[np.abs(m.fn[:, ax]) > 0.9999, ax] for m in self.all] + [lo[ax:ax + 1]])
            at = np.unique(np.round(at, 4))
            tries = np.arange(0.013, 1.0, 0.037)
            off = np.abs(((at[None] - lo[ax]) / h + tries[:, None] + 0.5) % 1.0 - 0.5).min(1)
            lo[ax] -= (2.0 + tries[np.argsort(-off, kind="stable")[attempt * 3]]) * h
        return lo

    def surface(self, attempt=0):
        """-> points, triangles, and how the result was reached."""
        h = self.h
        lo = self._start(attempt)
        hi = np.max([m.hi for m in self.bodies], 0) + 3.5 * h
        dims = [int(math.ceil(v)) + 1 for v in (hi - lo) / h]
        ijk, f, lists = self.nodes(lo, dims)
        code = np.array([1, dims[0] + 2, (dims[0] + 2) * (dims[1] + 2)], np.int64)
        ids = ijk @ code
        order = np.argsort(ids)
        ids, ijk, f, lists = ids[order], ijk[order], f[order], [ls.of(order) for ls in lists]
        pos = lo + ijk * h

        def find(want):
            at = np.minimum(np.searchsorted(ids, want), len(ids) - 1)
            return np.where(ids[at] == want, at, -1)
        # where the grid lines cross the surface, and the cells around each crossing
        around = np.array([code[0] * (c & 1) + code[1] * (c >> 1 & 1) + code[2] * (c >> 2 & 1)
                           for c in range(8)])
        for _turn in range(200):
            inside = f < 0
            cross = []
            for ax in range(3):
                up = find(ids + code[ax])
                k = np.flatnonzero((up >= 0) & (inside != inside[up]))
                cross.append((k, up[k], np.full(len(k), ax)))
            k, up, ax = (np.concatenate(c) for c in zip(*cross))
            if not len(k):
                raise ValueError("nothing is left of the shape")
            u, v = code[(ax + 1) % 3], code[(ax + 2) % 3]
            cells = np.stack([ids[k], ids[k] - u, ids[k] - u - v, ids[k] - v], 1)
            cell, which = np.unique(cells, return_inverse=True)
            which = which.reshape(-1, 4)
            want = cell[:, None] + around[None]
            new = np.unique(want[find(want) < 0])
            if not len(new):
                break
            # a box was dropped too early (the end of a fillet is a jump): follow the
            # surface into it
            at = np.stack([new % code[1], new % code[2] // code[1], new // code[2]], 1)
            more = lo + at * h
            ls = [near(m, more, None, 1.8 * h) for m in self.all]
            order = np.argsort(np.concatenate([ids, new]))
            ids = np.concatenate([ids, new])[order]
            pos = np.concatenate([pos, more])[order]
            f = np.concatenate([f, self.field(more, ls)[0]])[order]
            lists = [a.plus(b).of(order) for a, b in zip(lists, ls)]
        else:
            raise ArithmeticError("the surface has no end")
        t0, t1, f0, f1 = np.zeros(len(k)), np.ones(len(k)), f[k], f[up]
        t = f0 / (f0 - f1)
        step = np.eye(3)[ax] * h
        way = np.zeros((len(k), 3))
        todo = np.arange(len(k))
        soft = np.zeros(len(k), bool)
        for turn in range(9):
            fp, d, s = self.field(pos[k[todo]] + t[todo, None] * step[todo],
                                  [ls.of(k[todo]) for ls in lists])
            way[todo], soft[todo] = d, s
            same = (fp < 0) == (f0[todo] < 0)
            t0[todo], f0[todo] = np.where(same, t[todo], t0[todo]), np.where(same, fp, f0[todo])
            t1[todo], f1[todo] = np.where(same, t1[todo], t[todo]), np.where(same, f1[todo], fp)
            todo = todo[np.abs(fp) > 0.004 * h]
            if not len(todo) or turn == 8:
                break
            g = f0[todo] / (f0[todo] - f1[todo])
            if turn % 2:
                g = 0.5 * g + 0.25                      # one-sided progress otherwise
            t[todo] = t0[todo] + g * (t1[todo] - t0[todo])
        hit = pos[k] + t[:, None] * step
        _corners, sheet, sheets = TABLES
        case = np.zeros(len(cell), np.int64)
        for c in range(8):
            case |= inside[find(cell + around[c])].astype(np.int64) << c
        first = np.concatenate([[0], np.cumsum(sheets[case])])
        # seen from the cell, the crossed edge is at the far side of where the cell lies
        local = 4 * ax[:, None] + np.array([0, 1, 2, 3])[None]
        quad = first[which] + sheet[case[which], local]
        nv = int(first[-1])
        own = np.repeat(np.arange(len(cell)), sheets[case])
        # each vertex goes where the planes through its crossings meet
        flat, who = quad.reshape(-1), np.repeat(np.arange(len(k)), 4)
        def total(x):
            return np.bincount(flat, x[who], nv)
        cnt = np.maximum(np.bincount(flat, minlength=nv), 1)
        mean = np.stack([total(hit[:, i]) for i in range(3)], 1) / cnt[:, None]
        off = _dot(way[who], hit[who] - mean[flat])
        ata = np.zeros((nv, 3, 3))
        atb = np.zeros((nv, 3))
        for i in range(3):
            atb[:, i] = np.bincount(flat, way[who, i] * off, nv)
            for j in range(i, 3):
                ata[:, i, j] = ata[:, j, i] = total(way[:, i] * way[:, j])
        val, vec = np.linalg.eigh(ata)
        ok = val > 0.08 * val[:, 2:3]                   # directions that are well decided
        inv = np.where(ok, 1.0 / np.where(ok, val, 1.0), 0.0)
        x = mean + np.einsum("nij,nj,nkj,nk->ni", vec, inv, vec, atb)
        corner = lo + np.stack([cell % code[1], cell % code[2] // code[1], cell // code[2]], 1)[own] * h
        # an edge may pass just outside its cell; pushed back in, it would get a nick
        out = np.where(ok.sum(1) > 1, 0.5, -0.01)[:, None] * h
        x = np.clip(x, corner - out, corner + h + out)
        # On smooth stretches slide it onto the surface itself, and along it to the middle
        # of its neighbours: the grid leaves them bunched up, which shows as roughness.
        smooth = ok.sum(1) == 1
        i, j = quad.reshape(-1), np.roll(quad, -1, 1).reshape(-1)
        self._mend_edges(x, smooth, i, j, ata, atb + np.einsum("nij,nj->ni", ata, mean), corner)
        fx, d, _s = self.at(x)
        # (also off an edge that is not one: where a flat side runs into a rounded one, the
        # planes meet a little outside of both)
        loose = smooth | (np.abs(fx) > 0.05 * h)
        x = x - np.where(loose & (np.abs(fx) < 0.3 * h), fx, 0.0)[:, None] * d
        links = np.maximum(np.bincount(i, minlength=nv) + np.bincount(j, minlength=nv), 1)
        at_first = x.copy()
        for _turn in range(4):
            pull = np.stack([np.bincount(i, x[j, a], nv) + np.bincount(j, x[i, a], nv)
                             for a in range(3)], 1) / links[:, None] - x
            pull -= _dot(pull, d)[:, None] * d
            new = x + 0.6 * pull
            far = np.sqrt(_dot(new - at_first, new - at_first))
            x = np.where((smooth & (far < 0.45 * h))[:, None], new, x)
        fx, d, _s = self.at(x)
        loose = smooth | (np.abs(fx) > 0.05 * h)
        x = x - np.where(loose & (np.abs(fx) < 0.3 * h), fx, 0.0)[:, None] * d
        off = np.abs(fx)
        quad = np.where(inside[k][:, None], quad, quad[:, ::-1])
        tri, clash = self._triangles(x, quad, ~smooth)
        return x, tri, dict(clash=clash, off=float(np.quantile(off, 0.995)),
                            melted=int(soft.sum()), crossed=len(k))

    def _mend_edges(self, x, smooth, i, j, ata, atb, corner):
        """An edge can run through a cell without any grid line showing it, which leaves a
        bite in it. Where it goes on in two neighbours, their planes (ata, atb: in the
        world) place the vertex on it. Changes x and smooth; i-j: the mesh's lines."""
        h, nv = self.h, len(x)
        k = np.flatnonzero(smooth & (np.bincount(i, ~smooth[j], nv)
                                     + np.bincount(j, ~smooth[i], nv) >= 3))
        if not len(k):
            return

        def around(v):                      # its own and half of each neighbour's
            return v[k] + (np.bincount(i, v[j], nv) + np.bincount(j, v[i], nv))[k] / 2
        m = np.stack([around(ata[:, a // 3, a % 3]) for a in range(9)], 1).reshape(-1, 3, 3)
        b = np.stack([around(atb[:, a]) for a in range(3)], 1) - np.einsum("nij,nj->ni", m, x[k])
        val, vec = np.linalg.eigh(m)
        big = val > 0.08 * val[:, 2:3]
        inv = np.where(big, 1.0 / np.where(big, val, 1.0), 0.0)
        step = np.einsum("nij,nj,nkj,nk->ni", vec, inv, vec, b)
        room = (np.abs(x[k] + step - corner[k] - 0.5 * h) < h).all(1)
        hit = room & (big.sum(1) > 1)
        x[k[hit]] += step[hit]
        smooth[k[hit]] = False

    @staticmethod
    def _agree(x, quad):
        """How well the two triangles of each cell face the same way, cut from its first
        to its third point, and from its second to its fourth."""
        a, b, c, d = (x[quad[:, i]] for i in range(4))

        def agree(p, q, r, s):              # the two triangles either side of p-r
            return _dot(_unit(np.cross(q - p, r - p)), _unit(np.cross(r - p, s - p)))
        return agree(a, b, c, d), agree(b, c, d, a), _dot(a - c, a - c), _dot(b - d, b - d)

    def _triangles(self, x, quad, sharp):
        """Cut each four-sided cell the way that follows the shape best. Returns the
        triangles and how many edges have more than two of them."""
        ac, bd, one, two = self._agree(x, quad)
        pick = np.where(np.abs(ac - bd) < 1e-3, one <= two, ac > bd)
        # along an edge of the shape, never across it (unless that folds the cell)
        on = sharp[quad]
        first, second = on[:, 0] & on[:, 2] & (ac > -0.5), on[:, 1] & on[:, 3] & (bd > -0.5)
        pick = np.where(first != second, first, pick)
        for _turn in range(4):
            t = np.concatenate([np.where(pick[:, None], quad[:, [0, 1, 2]], quad[:, [1, 2, 3]]),
                                np.where(pick[:, None], quad[:, [0, 2, 3]], quad[:, [1, 3, 0]])])
            t = t[(t[:, 0] != t[:, 1]) & (t[:, 1] != t[:, 2]) & (t[:, 2] != t[:, 0])]
            e = np.sort(np.concatenate([t[:, [0, 1]], t[:, [1, 2]], t[:, [2, 0]]]), 1)
            key = e[:, 0] * (len(x) + 1) + e[:, 1]
            u, n = np.unique(key, return_counts=True)
            busy = u[n != 2]
            if not len(busy):
                break
            diag = np.sort(np.where(pick[:, None], quad[:, [0, 2]], quad[:, [1, 3]]), 1)
            flip = np.isin(diag[:, 0] * (len(x) + 1) + diag[:, 1], busy)
            if not flip.any():
                break
            pick = pick ^ flip
        return t, len(busy)


TABLES = _corner_tables()


def _weld(p, t):
    """Neighbouring cells can put their points on one and the same spot of an edge or a
    corner. Make them one point, and drop the triangles this leaves without an area."""
    i, j = t.reshape(-1), t[:, [1, 2, 0]].reshape(-1)
    same = _dot(p[i] - p[j], p[i] - p[j]) < 1e-6
    _u, first, lab = np.unique(components(len(p), i[same], j[same]), return_index=True,
                               return_inverse=True)
    t = lab.reshape(-1)[t]
    t = t[(t[:, 0] != t[:, 1]) & (t[:, 1] != t[:, 2]) & (t[:, 2] != t[:, 0])]
    # two triangles back to back are all that is left of a flattened cell
    _u, which = np.unique(np.sort(t, 1), axis=0, return_inverse=True)
    which = which.reshape(-1)
    turned = np.where(t[:, 0] < t[:, 1], 1, -1) * np.where(t[:, 1] < t[:, 2], 1, -1) * np.where(
        t[:, 2] < t[:, 0], 1, -1)
    t = t[~((np.bincount(which)[which] == 2) & (np.bincount(which, turned)[which] == 0))]
    used, t = np.unique(t, return_inverse=True)
    return p[first][used], t.reshape(-1, 3)


def _unfold(m):
    """Where the cells of two sides meet on one edge, slivers are left between them: with
    all three points on the edge they have no area and face anywhere, or they lie folded
    back onto their neighbour. Give their longest side to the triangle across it, where
    that leaves fewer: a blade, which is meant to be sharp, stays as it is.
    m: a closed Mesh; returns one."""
    p = m.p

    def facing(q):
        """Which way a triangle faces: nowhere if it is a sliver."""
        c = p[q]
        n = np.cross(c[..., 1, :] - c[..., 0, :], c[..., 2, :] - c[..., 0, :])
        side = np.roll(c, -1, -2) - c
        size = np.sqrt(_last(n, n))
        flat = size <= 0.01 * _last(side, side).max(-1)
        return np.where(flat[..., None], 0.0, n / np.maximum(size, 1e-12)[..., None]), flat
    for _turn in range(12):
        t = m.t.copy()
        fn, flat = facing(t)
        todo = np.flatnonzero(flat | (np.einsum("ik,ijk->ij", fn, fn[m.next_to]) < -0.5).any(1))
        busy, changed = set(), False
        for k in todo[np.argsort(m.area[todo])].tolist():
            c = p[t[k]]
            side = int(np.argmax([np.linalg.norm(c[(i + 1) % 3] - c[i]) for i in range(3)]))
            o = int(m.next_to[k, side])
            back = int(np.flatnonzero(m.next_to[o] == k)[0])
            round_ = [int(m.next_to[k, (side + i) % 3]) for i in (1, 2)] + [
                int(m.next_to[o, (back + i) % 3]) for i in (1, 2)]
            if busy & {k, o, *round_}:
                continue
            a, b, top = (int(t[k, (side + i) % 3]) for i in range(3))
            low = int(t[o, (back + 2) % 3])
            if top == low or ((t == top).any(1) & (t == low).any(1)).any():
                continue                                # they are neighbours already
            pair = np.array([(a, low, top), (low, b, top)])
            (f, g), thin_ = facing(pair)
            # around the two: b-top, top-a of the first, a-low, low-b of the second
            was = [fn[k] @ fn[o]] + [fn[q] @ fn[r] for q, r in zip((k, k, o, o), round_)]
            now = [f @ g] + [q @ fn[r] for q, r in zip((g, f, f, g), round_)]
            folds = sum(v < -0.5 for v in now) - sum(v < -0.5 for v in was)
            slivers = int(thin_.sum()) - int(flat[k]) - int(flat[o])
            if folds + slivers < 0:
                t[k], t[o] = pair
                busy |= {k, o, *round_}
                changed = True
        if not changed:
            break
        m = Mesh(p, t)
        p = m.p
    return m


def melt(bodies, R, cutters, h):
    """Melt meshes into one: points p, triangles t and how it went. Tries a slightly
    shifted grid when the first one catches a spot where three sheets meet in one line."""
    job = Melt(bodies, R, cutters, h)
    for attempt in range(5):
        x, t, info = job.surface(attempt)
        if info["clash"]:
            continue
        info["p"], info["t"] = _weld(x, t)
        whole = Mesh(info["p"].astype(np.float32), info["t"])       # as the file will hold it
        if not whole.open_edges and not whole.busy_edges:
            whole = _unfold(whole)
            info["p"], info["t"] = whole.p, whole.t
            return info
    raise ArithmeticError("the surface touches itself along a line; try another detail_mm")


def melt_report(head, cutters, R, h, path):
    """Melt what read_dump() brought (the last `cutters` bodies are cut out) and write
    it to an STL file: (what came out, True), or (what is wrong, False)."""
    mesh = [b["mesh"] for b in head["bodies"]]
    name = [b["name"] for b in head["bodies"]]
    n = len(mesh) - cutters
    for b, m in zip(name, mesh):
        if m.open_edges:
            return "%r is not a closed body: %d open edge(s)" % (b, m.open_edges), False
    skin = sum(float(m.area.sum()) for m in mesh[:n])
    if not h:
        # five cells across the fillet, unless that makes a mesh too big to handle
        h = max(min(R / 5.0 if R else 1.0, 1.0), math.sqrt(skin * 2 / 200000.0), 0.25)
        h = round(h, 2)
    elif skin * 2 / h ** 2 > 900000:
        return "detail_mm %g would take about %d triangles; use %.2f or more" % (
            h, skin * 2 / h ** 2, math.sqrt(skin * 2 / 900000.0)), False
    out = melt(mesh[:n], R, mesh[n:], h)
    p, t = np.asarray(out["p"], np.float32), out["t"]
    whole = Mesh(p, t)
    if whole.open_edges or whole.busy_edges:
        raise ArithmeticError("the melted surface is not closed (%d open, %d shared edges); try "
                              "another detail_mm" % (whole.open_edges, whole.busy_edges))
    shells = whole.shells()
    solid = sorted((s[0] for s in shells if s[0] > 1e-3), reverse=True)
    said = ["melted %d bodies with a %g mm blend: %d triangles, watertight, %.2f cm3, cells of %g mm"
            % (n, R, len(whole.t), whole.volume() / 1000, h)]
    if len(solid) != 1:
        text = "%d separate pieces (%s cm3)" % (len(solid), ", ".join("%.3f" % (v / 1000) for v in solid[:6]))
        if not cutters:
            return "the bodies do not all touch, the result would be " + text + ". Nothing was imported", False
        said.append("*** WARNING: after cutting, the result is " + text + " ***")
    hollow = [s[0] for s in shells if s[0] < -1e-3]
    if hollow:
        said.append("NOTE: %d closed hollow(s) inside, %.2f cm3" % (len(hollow), -sum(hollow) / 1000))
    if not out["melted"] and R:
        said.append("*** WARNING: no joint was rounded - do the bodies touch each other? ***")
    # what is thinner than the cells can slip between them: look for every corner
    for b, m in zip(name[:n], mesh[:n]):
        q = m.p
        for c in mesh[n:]:
            q = q[signed(c, q, near(c, q))[0] > h] if len(q) else q
        if len(q):
            gone = signed(whole, q, near(whole, q))[0]
            i = int(np.argmax(gone))
            if gone[i] > 0.5 * h:
                said.append("*** WARNING: up to %.1f mm of %r is missing at %s, where it is thinner than "
                            "the cells: use a smaller detail_mm than %g ***" % (gone[i], b, _place(q[i]), h))
    save_stl(path, p, t)
    return "\n".join(said), True
