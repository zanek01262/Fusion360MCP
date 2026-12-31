"""print_check: the arithmetic in fusion_mesh.py, on shapes with known faults.

Every number is compared with what a formula gives. The tool itself (what it reads
from Fusion) is tested with the melting in test_melt_join.py."""
import json
import math

import numpy as np
import pytest

import fusion_mesh as fm
from shapes import ball, box, inside_out, mesh, prism, together, tube

BED = (220, 220, 250)


def report(*bodies, up="z", bed=BED, steep=45.0, wall=0.8, gap=0.2, kind="solid", pairs=()):
    head = {"bodies": [{"name": "P%d" % i, "kind": kind, "mesh": mesh(s)} for i, s in enumerate(bodies)],
            "pairs": list(pairs)}
    return fm.print_check(head, bed, up, steep, wall, gap)


# ---------------------------------------------------------------- the meshes
def test_volume_and_soundness():
    b = mesh(box((1, 2, 3), (11, 7, 5)))
    assert b.volume() == pytest.approx(100)
    assert (b.open_edges, b.busy_edges) == (0, 0)
    k = 48
    c = mesh(tube((0, 0, 0), (3, 4, 12), 2, k))
    assert c.volume() == pytest.approx(13 * 2 * 2 * k / 2 * math.sin(2 * math.pi / k))
    p, t, n = box((0, 0, 0), (1, 1, 1))
    assert fm.Mesh(p, t[1:], n).open_edges == 3
    e = mesh(prism([(0, 0), (10, 0), (10, 4), (3, 4), (3, 9), (0, 9)], 5))
    assert e.volume() == pytest.approx((40 + 15) * 5) and not e.open_edges


def test_distances_are_exact():
    """against the formula for a box, inside and outside, faces, edges and corners"""
    lo, hi = np.array((0, 0, 0.)), np.array((10, 6, 4.))
    m = mesh(box(lo, hi))
    p = np.random.default_rng(1).uniform((-5, -5, -5), (15, 11, 9), (4000, 3))
    d, g, q = fm.signed(m, p, fm.near(m, p))
    out = np.maximum(np.maximum(lo - p, p - hi), 0)
    true = np.where((out > 0).any(1), np.linalg.norm(out, axis=1),
                    -np.minimum(p - lo, hi - p).min(1))
    assert np.abs(d - true).max() < 1e-9
    assert np.abs(np.linalg.norm(p - q, axis=1) - np.abs(true)).max() < 1e-9
    # g points away from the body: along the way there, or up to 20 degrees off it, where
    # it follows the face so that the facets of round surfaces do not show
    away = (p - q) / d[:, None]
    assert (away * g).sum(1).min() > math.cos(math.radians(20.1))


def test_inside_and_outside_at_a_sharp_edge():
    """the nearest thing to a point is often an edge or a corner, and there the facet
    that happens to be found first can face the wrong way"""
    m = mesh(prism([(0, 0), (20, 0), (0, 6)], 10))          # 17 degrees at (20, 0)
    assert m.folded is None
    p = np.random.default_rng(3).uniform((-2, -2, -2), (24, 12, 8), (20000, 3))
    x, y, z = p.T
    inside = (x > 0) & (z > 0) & (y > 0) & (y < 10) & (z < 6 - 0.3 * x)
    assert ((fm.signed(m, p, fm.near(m, p))[0] < 0) == inside).all()


def test_inside_and_outside_where_the_surface_is_folded():
    """two points of an edge in the wrong order: closed, the right volume, and folded.
    Melting such a mesh went on for ever: "the surface has no end" """
    ring = [(0, 0), (10, 0), (10, 5), (4, 5), (6, 5), (0, 5)]
    n = len(ring)
    p = [(x, y, z) for z in (0, 8) for x, y in ring] + [(5, 2.5, 0), (5, 2.5, 8)]
    t = [q for i in range(n) for j in [(i + 1) % n] for q in (
        (i, j, j + n), (i, j + n, i + n), (j, i, 2 * n), (i + n, j + n, 2 * n + 1))]
    m = fm.Mesh(p, t)
    assert m.volume() == pytest.approx(400) and not m.open_edges and m.folded is not None
    q = np.random.default_rng(5).uniform((-2, -2, -2), (12, 7, 10), (20000, 3))
    inside = ((q > 0) & (q < (10, 5, 8))).all(1)
    assert ((fm.signed(m, q, fm.near(m, q))[0] < 0) == inside).all()


def test_inside_and_outside_next_to_a_thin_sliver():
    """a triangle 0.0035 mm high on an edge, folded back by 160 degrees and not by 180: a
    wedge of the space beyond it counted as inside, and a melt left specks there"""
    p = [(x, y, z) for z in (0, 8) for x, y in ((0, 0), (10, 0), (10, 5), (0, 5))] + [(5, 4.9965, 8.0012)]
    t = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5),
         (3, 0, 4), (3, 4, 7), (6, 8, 7), (2, 3, 8), (2, 8, 6), (3, 7, 8)]
    m = fm.Mesh(p, t)
    turn = np.einsum("ik,ijk->ij", m.fn, m.fn[m.next_to]).min()
    assert not m.open_edges and m.volume() == pytest.approx(400, rel=1e-3) and -0.98 < turn < -0.9
    q = np.random.default_rng(5).uniform((-3, -3, -3), (13, 15, 18), (40000, 3))
    d = fm.signed(m, q, fm.near(m, q))[0]
    inside = ((q > 0) & (q < (10, 5, 8))).all(1)
    assert ((d < 0) == inside)[np.abs(d) > 0.01].all()


def test_remembered_triangles_give_the_same_distances():
    m = mesh(tube((0, 0, 0), (5, 3, 20), 4))
    p = np.random.default_rng(2).uniform((-9, -9, -9), (14, 12, 29), (3000, 3))
    index = fm.Index(m, 0.7)
    for part in np.array_split(p, 6):           # as the melting asks: in groups, near each other
        a, b = fm.signed(m, part, index.of(part)), fm.signed(m, part, fm.near(m, part))
        assert np.abs(a[0] - b[0]).max() < 1e-12


def test_a_dump_is_read_back(tmp_path):
    """points in cm from Fusion, mm here; mesh bodies come without normals"""
    a, b = box((0, 0, 0), (1, 2, 3)), box((5, 5, 5), (6, 6, 6))
    heads = [{"name": n, "kind": k, "normals": k == "solid", "nodes": len(s[0]), "tris": len(s[1])}
             for n, k, s in (("A", "solid", a), ("B", "mesh", b))]
    data = (a[0].astype("<f8").tobytes() + a[2].astype("<f8").tobytes() + a[1].astype("<i4").tobytes()
            + b[0].astype("<f8").tobytes() + b[1].astype("<i4").tobytes())
    f = tmp_path / "d.bin"
    f.write_bytes(json.dumps({"bodies": heads, "pairs": []}).encode() + b"\n" + data)
    head = fm.read_dump(str(f))
    assert [round(q["mesh"].volume()) for q in head["bodies"]] == [6000, 1000]
    f.write_bytes(f.read_bytes()[:-8])
    with pytest.raises(ValueError, match="cut short"):
        fm.read_dump(str(f))


# ---------------------------------------------------------------- the findings
def test_a_sound_part_takes_one_line():
    text = report(box((0, 0, 0), (20, 20, 20)))
    assert text.splitlines() == [
        "nothing found that would stop it printing",
        "solid 'P0': 20.0 x 20.0 mm on the bed, 20.0 mm tall, 8.00 cm3 - nothing found"]


@pytest.mark.parametrize("thick, found", [(0.5, True), (0.79, True), (0.9, False)])
def test_thin_walls(thick, found):
    text = report(prism([(0, 0), (30, 0), (30, 3), (thick, 3), (thick, 20), (0, 20)], 30))
    assert ("wall of %.2f mm" % thick in text) == found


def test_a_sharp_edge_is_not_a_thin_wall():
    """a wedge is thin near its edge, and prints"""
    assert "wall of" not in report(prism([(0, 0), (20, 0), (0, 10)], 30))


def test_a_fold_the_size_of_a_grain_is_not_a_wall():
    """one measuring point on it was enough for "wall of 0.00 mm (about 0 mm2)" """
    p, t, n = box((0, 0, 0), (60, 60, 60))
    # a spike without thickness on the top, 0.6 mm long: up one side and down the other
    top = [i for i in range(len(t)) if n[t[i][0]][2] > 0]
    a, b, c = t[top[0]]
    p = np.concatenate([p, [[30, 20, 60], [30.6, 20, 60], [30.3, 20, 60.6]]])
    x, y, z = len(p) - 3, len(p) - 2, len(p) - 1
    t = [tuple(q) for i, q in enumerate(t) if i != top[0]] + [
        (a, b, y), (b, c, y), (c, a, x), (a, y, x), (y, c, x), (x, y, z), (y, x, z)]
    flawed = fm.Mesh(p, t)
    assert all(s[1] >= 1 for s in fm.thin(flawed, 0.8, n=200000)) and not fm.thin(flawed, 0.8, n=20000)


@pytest.mark.parametrize("wide, found", [(0.15, True), (0.5, False)])
def test_slots_that_print_shut(wide, found):
    text = report(prism([(0, 0), (12, 0), (12, 15), (5 + wide, 15), (5 + wide, 5), (5, 5),
                         (5, 15), (0, 15)], 30))
    assert ("slot of %.2f mm" % wide in text) == found


TABLE = [(-5, 0), (5, 0), (5, 20), (20, 20), (20, 25), (-20, 25), (-20, 20), (-5, 20)]


def test_an_overhang_and_the_better_way_up():
    text = report(prism(TABLE, 40))
    # two undersides, 15 mm out from the post on both sides
    assert text.count("WARNING: overhang of 600 mm2") == 2 and "up to 15.0 mm out" in text
    assert "better with -z up: 0 mm2 of overhang instead of 1200, standing on 1600 mm2" in text
    assert "nothing found" in report(prism(TABLE, 40), up="-z")


@pytest.mark.parametrize("lean, found", [(40, False), (50, True)])
def test_the_angle_of_an_overhang(lean, found):
    out = 20 * math.tan(math.radians(lean))
    text = report(prism([(0, 0), (20, 0), (20 + out, 20), (0, 20)], 20), wall=0)
    assert ("overhang of" in text) == found
    if found:
        assert "leaning up to 50 degrees" in text


def test_a_part_that_starts_in_mid_air():
    text = report(together(box((-20, -20, 0), (20, 20, 3)), ball((0, 0, 20), 7)))
    assert "is 2 separate pieces" in text
    assert "1 place(s) start in mid-air, e.g. (0.0, 0.0, 13.0)" in text


@pytest.mark.parametrize("deep, found", [(0.1, False), (0.5, True)])
def test_a_dip_less_than_a_layer_deep_is_no_start_in_mid_air(deep, found):
    """a melted branch end had a nick 0.1 mm deep in its rim: "needs support" """
    bridge = [(0, 0), (4, 0), (4, 8), (10, 8 - deep), (16, 8), (16, 0), (20, 0), (20, 12), (0, 12)]
    assert ("start in mid-air" in report(prism(bridge, 10))) == found


def test_the_bed():
    assert "nothing found" in report(box((0, 0, 0), (200, 30, 10)))
    assert "only fits the 220 x 220 x 250 mm bed when turned by" in report(box((0, 0, 0), (230, 20, 10)))
    assert "does not fit the 220 x 220 x 250 mm bed at any angle" in report(box((0, 0, 0), (300, 20, 10)))
    assert "is 260.0 mm tall, more than" in report(box((0, 0, 0), (60, 60, 260)))


@pytest.mark.parametrize("long, turned", [(230, True), (290, True), (300, False)])
def test_how_far_turning_helps(long, turned):
    """a bar w wide fits a square bed s across its corners up to s * sqrt(2) - w"""
    assert 290 < 220 * math.sqrt(2) - 20 < 300
    flat = np.array([(0, 0), (long, 0), (long, 20), (0, 20)], float)
    assert (fm.fit(flat, BED) is not None) == turned


def test_a_part_that_tips_over():
    gallows = [(0, 0), (5, 0), (5, 25), (60, 25), (60, 30), (0, 30)]
    assert "tips over" in report(prism(gallows, 20))
    assert "tips over" not in report(prism(gallows, 20), up="-z")


def test_an_open_mesh_and_a_hollow():
    p, t, n = box((0, 0, 0), (10, 10, 10))
    assert "is not watertight: 3 open edge(s)" in report((p, t[1:], n), kind="mesh")
    text = report(together(box((0, 0, 0), (10, 10, 10)), inside_out(box((3, 3, 3), (7, 7, 7)))))
    assert "1 closed hollow(s) inside, 0.06 cm3" in text
    assert "separate pieces" not in text and "0.94 cm3" in text


@pytest.mark.parametrize("apart, says", [(0.1, "are only 0.10 mm apart"), (0.0, "touch"),
                                         (0.5, "none smaller than 0.2 mm"), (-2, "overlap")])
def test_gaps_between_meshes(apart, says):
    a, b = box((0, 0, 0), (10, 10, 10)), box((10 + apart, 2, 0), (20, 8, 10))
    assert says in report(a, b, kind="mesh", wall=0)


def test_solids_use_the_gap_fusion_measured():
    pair = {"a": "P0", "b": "P1", "gap": 0.15, "at": [1, 2, 3], "overlap": 0.0}
    text = report(box((0, 0, 0), (10, 10, 10)), box((10, 0, 0), (20, 10, 10)), pairs=[pair])
    assert "'P0' and 'P1' are only 0.15 mm apart at (1.0, 2.0, 3.0)" in text
    assert text.startswith("1 thing(s) to look at")
    text = report(box((0, 0, 0), (10, 10, 10)), pairs=[dict(pair, gap=0.0, overlap=12.5)])
    assert "overlap by 12.5 mm3" in text
