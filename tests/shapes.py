"""Closed test shapes whose volume, distances and faults are known."""
import math

import numpy as np

import fusion_mesh as fm


def box(lo, hi):
    lo, hi = np.array(lo, float), np.array(hi, float)
    p, t, n = [], [], []
    for ax in range(3):
        u, v = (ax + 1) % 3, (ax + 2) % 3
        for side in (0, 1):
            at = len(p)
            for a, b in ((0, 0), (1, 0), (1, 1), (0, 1)):
                q = np.zeros(3)
                q[ax], q[u], q[v] = (lo, hi)[side][ax], (lo, hi)[a][u], (lo, hi)[b][v]
                p.append(q)
                n.append(np.eye(3)[ax] * (2 * side - 1))
            t += [(at, at + 1, at + 2), (at, at + 2, at + 3)] if side else [
                (at, at + 2, at + 1), (at, at + 3, at + 2)]
    return np.array(p), np.array(t), np.array(n)


def tube(a, b, r, k=48):
    """A cylinder from a to b with k sides."""
    a, b = np.array(a, float), np.array(b, float)
    w = (b - a) / np.linalg.norm(b - a)
    u = np.cross(w, [1, 0, 0] if abs(w[0]) < 0.8 else [0, 1, 0])
    u /= np.linalg.norm(u)
    v = np.cross(w, u)
    ring = [math.cos(q) * u + math.sin(q) * v for q in np.arange(k) * 2 * math.pi / k]
    p, n, t = [], [], []
    for d in ring:
        p += [a + r * d, b + r * d]
        n += [d, d]
    for i in range(k):
        j = (i + 1) % k
        t += [(2 * i, 2 * j, 2 * j + 1), (2 * i, 2 * j + 1, 2 * i + 1)]
    for c, s in ((a, -1), (b, 1)):
        o = len(p)
        p += [c] + [c + r * d for d in ring]
        n += [s * w] * (k + 1)
        for i in range(k):
            x, y = o + 1 + i, o + 1 + (i + 1) % k
            t.append((o, x, y) if s > 0 else (o, y, x))
    return np.array(p), np.array(t), np.array(n)


def ball(c, r, k=40):
    p, t = [], []
    for i in range(k // 2 + 1):
        th = math.pi * i / (k // 2)
        for q in np.arange(k) * 2 * math.pi / k:
            p.append((math.sin(th) * math.cos(q), math.sin(th) * math.sin(q), math.cos(th)))
    for i in range(k // 2):
        for j in range(k):
            a, b = i * k + j, (i + 1) * k + j
            c2, d = (i + 1) * k + (j + 1) % k, i * k + (j + 1) % k
            t += [(a, b, c2), (a, c2, d)]
    n = np.array(p)
    return np.array(c, float) + r * n, np.array(t), n


def prism(outline, deep):
    """An outline in x and z, counter-clockwise seen from the front (-y), extruded
    from y = 0 to `deep`: one body, whatever the outline."""
    left, caps = list(range(len(outline))), []

    def turn(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    while len(left) > 2:                        # cut off one ear after another
        for i in range(len(left)):
            tri = [left[i - 1], left[i], left[(i + 1) % len(left)]]
            a, b, c = (outline[j] for j in tri)
            if turn(a, b, c) > 0 and not any(
                    turn(a, b, q) >= 0 and turn(b, c, q) >= 0 and turn(c, a, q) >= 0
                    for q in (outline[j] for j in left if j not in tri)):
                caps.append(tri)
                left.pop(i)
                break
        else:
            raise ValueError("the outline is not counter-clockwise, or crosses itself")
    n = len(outline)
    p = [(x, y, z) for y in (0, deep) for x, z in outline]
    t = [tuple(q) for q in caps] + [(a + n, c + n, b + n) for a, b, c in caps]
    for i in range(n):
        j = (i + 1) % n
        t += [(i, j + n, j), (i, i + n, j + n)]
    return np.array(p, float), np.array(t), None


def plate(w, d, h, r, k=9):
    """A plate with rounded upright corners, and normals as Fusion gives them."""
    ring, out = [], []
    for cx, cy, start in ((w - r, d - r, 0), (r, d - r, 90), (r, r, 180), (w - r, r, 270)):
        for i in range(k + 1):
            a = math.radians(start + 90 * i / k)
            out.append((math.cos(a), math.sin(a), 0))
            ring.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    m = len(ring)
    p, n, t = [(x, y, z) for z in (0, h) for x, y in ring], out * 2, []
    for i in range(m):
        j = (i + 1) % m
        t += [(i, j, j + m), (i, j + m, i + m)]
    for z, s in ((0, -1), (h, 1)):
        o = len(p)
        p += [(x, y, z) for x, y in ring]
        n += [(0, 0, s)] * m
        t += [(o, o + i, o + i + 1) if s > 0 else (o, o + i + 1, o + i) for i in range(1, m - 1)]
    return np.array(p, float), np.array(t), np.array(n, float)


def tilted(shape, degrees):
    """Turned about y, so that no side lies along the grid."""
    p, t, n = shape
    c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    turn = np.array([[c, 0, -s], [0, 1, 0], [s, 0, c]])
    return p @ turn, t, n @ turn


def together(*shapes):
    """Several shapes as the triangles of one body."""
    p, t, n, at = [], [], [], 0
    for a, b, c in shapes:
        p.append(a)
        t.append(b + at)
        n.append(c)
        at += len(a)
    return (np.concatenate(p), np.concatenate(t),
            None if any(c is None for c in n) else np.concatenate(n))


def inside_out(shape):
    p, t, n = shape
    return p, t[:, ::-1], None if n is None else -n


def mesh(shape):
    return fm.Mesh(*shape)
