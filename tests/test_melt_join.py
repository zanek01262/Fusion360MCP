"""melt_join: bodies melted into one mesh, compared with fillets worked out by hand,
and what both mesh tools send to Fusion and read back from it."""
import contextlib
import io
import math
import os
import re
import subprocess
import sys
from types import SimpleNamespace as NS

import numpy as np
import pytest

import fusion_mesh as fm
from shapes import ball, box, mesh, plate, prism, tilted, tube

ROUND = 1 - math.pi / 4         # of r*r: what a fillet fills in a right-angled crease


def melt(shapes, r, h, cutters=()):
    out = fm.melt([mesh(s) for s in shapes], r, [mesh(s) for s in cutters], h)
    m = fm.Mesh(out["p"], out["t"])
    assert (m.open_edges, m.busy_edges) == (0, 0)
    return m


# ---------------------------------------------------------------- against a hand calculation
def test_a_wall_on_a_plate():
    """flush at both ends: the fillet runs right up to them and they stay flat"""
    m = melt([box((0, 0, 0), (40, 16, 5)), box((14, 0, 3), (24, 16, 18))], 4, 1.0)
    added = m.volume() - 40 * 16 * 5 - 10 * 16 * 13
    assert added == pytest.approx(2 * ROUND * 16 * 16, rel=0.05)
    assert m.lo == pytest.approx([0, 0, 0], abs=1e-6) and m.hi == pytest.approx([40, 16, 18], abs=1e-6)
    # no point is further out than the fillet, and none has sunk into the parts
    d = np.minimum(*(fm.signed(b, m.p, fm.near(b, m.p))[0] for b in (
        mesh(box((0, 0, 0), (40, 16, 5))), mesh(box((14, 0, 3), (24, 16, 18))))))
    assert d.min() > -0.02
    assert d.max() == pytest.approx(4 * (math.sqrt(2) - 1) / math.sqrt(2), abs=0.03)


def test_a_flush_underside_stays_flat():
    """a tee: the bottoms of both bars lie in one plane, and the fillets end there"""
    m = melt([box((0, -4, 0), (40, 4, 8)), box((16, 0, 0), (24, 26, 8))], 4, 0.9)
    assert m.volume() - 40 * 8 * 8 - 8 * 22 * 8 == pytest.approx(2 * ROUND * 16 * 8, rel=0.08)
    down = m.fn[:, 2] < -0.9
    assert np.abs(m.p[m.t[down], 2]).max() < 1e-6
    assert m.area[down].sum() == pytest.approx(40 * 8 + 8 * 22 + 2 * ROUND * 16, rel=0.01)


def test_faces_that_coincide_add_nothing():
    m = melt([box((0, 0, 0), (12, 12, 6)), box((12, 0, 0), (24, 12, 6))], 3, 0.8)
    assert m.volume() == pytest.approx(24 * 12 * 6, rel=1e-4)


def test_a_cutter_keeps_its_hole_open_and_sharp():
    pin = tube((12, 12, 2), (12, 12, 16), 5)
    whole = melt([box((0, 0, 0), (24, 24, 4)), pin], 3, 0.9)
    m = melt([box((0, 0, 0), (24, 24, 4)), pin], 3, 0.9, [tube((12, 12, -1), (12, 12, 17), 2)])
    area = 48 / 2 * math.sin(2 * math.pi / 48) * 4
    assert whole.volume() - m.volume() == pytest.approx(area * 16, rel=0.04)
    r = np.hypot(m.p[:, 0] - 12, m.p[:, 1] - 12)
    assert r.min() > 2 * math.cos(math.pi / 48) - 0.1


FORK = [tube((0, 0, 0), (0, 0, 14), 4), tube((0, 0, 12), (-5.3, 0, 32), 3), tube((0, 0, 12), (5.3, 0, 32), 3)]


@pytest.fixture(scope="module")
def fork():
    """29 degrees between the branches: Fusion fails here, below about 35"""
    return melt(FORK, 3, 1.0)


def test_a_narrow_fork_melts_into_one_piece(fork):
    assert len(fork.shells()) == 1
    # the web between the branches is filled from below: solid higher up than their crotch
    inside = np.array([[0.0, 0.0, z] for z in (18.0, 24.0, 30.0)])
    assert (fm.signed(fork, inside, fm.near(fork, inside))[0] < 0).tolist() == [True, True, False]


def test_a_melted_fork_leaves_nothing_behind_in_the_web(fork):
    """crumbs and a ragged edge between the branches were found by print_check"""
    lay = fm.lying(fork, "z", 45)
    assert fm.mid_air(fork, lay) == [] and not fork.open_edges


def test_the_rims_of_slanted_ends_have_no_bites(fork):
    """an edge between grid lines was cut off by up to 0.3 mm"""
    for x in (-5.3, 5.3):
        way = np.array((x, 0, 20.0)) / math.hypot(x, 20)
        side = np.array((way[2], 0, -way[0]))
        q = np.linspace(0, 2 * math.pi, 400)[:, None]
        rim = np.array((x, 0, 32.0)) + 3 * (np.cos(q) * side + np.sin(q) * np.array((0, 1.0, 0)))
        d = np.abs(fm.signed(fork, rim, fm.near(fork, rim))[0])
        assert d.mean() < 0.03 and d.max() < 0.15


@pytest.fixture(scope="module")
def arm():
    return melt([plate(30, 30, 4, 3), tube((15, 15, 2), (15, 15, 27), 5), tube((15, 0, 22), (15, 40, 22), 3)],
                4, 0.8)


def test_nothing_sticks_out_where_a_flat_side_runs_into_a_rounded_one(arm):
    """the planes on both sides of a grid cell cross 0.08 mm outside of the plate there"""
    assert arm.lo == pytest.approx([0, 0, 0], abs=0.03)
    assert arm.hi == pytest.approx([30, 40, 27], abs=0.03)


def flaws(m):
    """How many triangles have no area to speak of, and how many are folded back."""
    c = m.p[m.t]
    longest = np.linalg.norm(c - np.roll(c, -1, 1), axis=2).max(1)
    sliver = 2 * m.area <= 0.01 * longest ** 2
    way = np.where(sliver[:, None], 0, m.fn)
    return sliver.sum(), (np.einsum("ik,ijk->ij", way, way[m.next_to]) < -0.5).any(1).sum()


def test_the_surface_is_not_folded(arm):
    """neighbouring points of a rim in the wrong order: harmless slivers in a print, but
    inside and outside could not be told apart next to them"""
    slivers, folds = flaws(arm)
    assert slivers <= 8 and folds <= 1                  # there were 137 folds


def test_a_tilted_part_has_clean_edges():
    """the cells along an edge that is no grid line left 175 triangles without an area,
    facing anywhere"""
    m = melt([tilted(box((0, 0, 0), (20, 20, 6)), 31), tilted(box((5, 5, 3), (12, 12, 20)), 31)], 2, 0.7)
    slivers, folds = flaws(m)
    assert slivers <= 15 and folds <= 20
    ring = 2 * ROUND * 4 * (7 + 7)                      # and a little more at the corners
    assert m.volume() == pytest.approx(20 * 20 * 6 + 7 * 7 * 14 + ring, rel=0.005)
    assert fm.thin(m, 0.8) == []


def test_a_melted_mesh_can_be_melted_again(arm):
    """went on for ever, and ended in "the surface has no end" """
    out = fm.melt([arm, mesh(tube((30, 15, 0), (30, 15, 4), 4))], 2, [], 1.0)
    m = fm.Mesh(out["p"], out["t"])
    assert not m.open_edges and len(m.shells()) == 1 and out["melted"]
    half = 48 / 4 * math.sin(2 * math.pi / 48) * 16 * 4
    assert m.volume() - arm.volume() == pytest.approx(half + 2 * ROUND * 4 * 4, abs=0.0025 * arm.volume())


def test_a_blade_keeps_its_edge():
    """two faces that meet at 23 degrees are no fold: only the tip that is thinner than
    a cell may be missing"""
    m = melt([prism([(0, 0), (12, 0), (0, 5)], 12)], 0, 0.7)
    assert m.volume() == pytest.approx(30 * 12, rel=0.02) and m.hi[0] > 12 - 0.7 * 12 / 5


def test_a_whole_number_as_radius_is_the_same_radius():
    """numpy made an array of whole numbers from it and cut off the decimals: a hub
    melted with 6 came out rough, and with 6.0 smooth"""
    hub = [ball((0, 0, 0), 5, 24), tube((0, 0, 0), (0, 0, 14), 3, 24), tube((0, 0, 0), (12, 0, 5), 3, 24)]
    a, b = melt(hub, 4, 1.5), melt(hub, 4.0, 1.5)
    assert a.p.shape == b.p.shape and np.abs(a.p - b.p).max() < 1e-12


def test_the_rolling_ball_against_a_search():
    """the melted surface is where a ball of radius R, kept out of every body, comes
    closest - found here by trying a fine grid of ball positions"""
    bodies, r = [mesh(s) for s in FORK], 3.0
    job = fm.Melt(bodies, r, [], 1.0)
    rng = np.random.default_rng(4)
    p = rng.uniform((-3, -2, 14), (3, 2, 27), (400, 3))
    d = np.min([job.to(i, p)[0] for i in range(3)], 0)
    p = p[(d > 0.1) & (d < 1.5)][:40]
    f = job.at(p)[0]
    g = np.arange(-4.5, 4.51, 0.3)
    way = np.stack(np.meshgrid(g, g, g), -1).reshape(-1, 3)
    way = way[np.linalg.norm(way, axis=1) < 4.5]
    for q, mine in zip(p, f):
        c = q + way
        free = np.min([job.to(i, c)[0] for i in range(3)], 0) >= r
        best = r - np.linalg.norm(way[free], axis=1).min() if free.any() else -1.5
        # the grid can only miss the closest place, by up to half its diagonal
        if abs(best) < 1.4:
            assert best - 0.05 < mine < best + 0.35


# ---------------------------------------------------------------- the report
def dump(*bodies, kind="solid"):
    return {"bodies": [{"name": n, "kind": kind, "mesh": mesh(s)} for n, s in bodies], "pairs": []}


def test_the_file_holds_the_mesh_that_was_reported(tmp_path):
    f = str(tmp_path / "m.stl")
    said, ok = fm.melt_report(dump(("A", box((0, 0, 0), (20, 12, 4))), ("B", box((8, 0, 2), (13, 12, 12)))),
                              0, 2.0, 1.0, f)
    assert ok and "melted 2 bodies with a 2 mm blend" in said and "watertight" in said
    raw = np.fromfile(f, np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]), offset=84)
    assert "%d triangles" % len(raw) in said
    p = raw["v"].astype(float).reshape(-1, 3)
    m = fm.Mesh(p, np.arange(len(p)).reshape(-1, 3))
    assert not m.open_edges
    assert m.volume() == pytest.approx(20 * 12 * 4 + 5 * 12 * 8 + 2 * ROUND * 4 * 12, rel=0.01)


def test_what_cannot_be_melted_is_refused(tmp_path):
    f = str(tmp_path / "m.stl")
    a, far = ("A", box((0, 0, 0), (10, 10, 10))), ("B", box((30, 0, 0), (40, 10, 10)))
    said, ok = fm.melt_report(dump(a, far), 0, 2.0, 2.0, f)
    assert not ok and "do not all touch" in said and "2 separate pieces" in said
    p, t, n = far[1]
    said, ok = fm.melt_report(dump(a, ("B", (p, t[1:], n))), 0, 2.0, 2.0, f)
    assert not ok and "'B' is not a closed body: 3 open edge(s)" in said
    said, ok = fm.melt_report(dump(("A", box((0, 0, 0), (200, 200, 100))), far), 0, 2.0, 0.1, f)
    assert not ok and "would take about" in said
    assert not os.path.exists(f)


def test_what_is_too_thin_for_the_cells_is_reported(tmp_path):
    """the tip of a blade, 2.4 mm of it, was gone without a word"""
    blade = dump(("Blade", prism([(0, 0), (20, 0), (0, 4)], 12)), ("Foot", box((-6, 0, 0), (2, 12, 4))))
    said, ok = fm.melt_report(blade, 0, 1.0, 1.0, str(tmp_path / "m.stl"))
    at = re.search(r"up to ([\d.]+) mm of 'Blade' is missing at \((20\.0), .* use a smaller detail_mm than 1 ", said)
    assert ok and at and 1 < float(at.group(1)) < 5 and "'Foot' is" not in said
    # nothing is missing where a cutter took it away
    said, ok = fm.melt_report(dump(("A", box((0, 0, 0), (20, 8, 8))), ("B", box((6, 0, 6), (12, 8, 14))),
                                   ("Cut", box((15, -1, -1), (25, 9, 9)))), 1, 1.0, 1.0, str(tmp_path / "n.stl"))
    assert ok and "WARNING" not in said


def test_a_cut_that_severs_the_result_is_a_warning(tmp_path):
    said, ok = fm.melt_report(dump(
        ("A", box((0, 0, 0), (24, 8, 8))), ("B", box((8, 0, 6), (16, 8, 14))),
        ("C", box((18, -1, -1), (20, 9, 9)))), 1, 1.0, 1.0, str(tmp_path / "m.stl"))
    assert ok and "*** WARNING: after cutting, the result is 2 separate pieces" in said


# ---------------------------------------------------------------- what runs in Fusion
class Items(list):
    @property
    def count(self):
        return len(self)

    def item(self, i):
        return self[i]


class Solid:
    def __init__(self, name, shape, visible=True):
        self.name, self.shape, self.isVisible, self.isLightBulbOn = name, shape, visible, True
        p, t, n = shape
        n = np.zeros_like(p) if n is None else n
        self.asked = {}
        calc = NS(calculate=lambda: NS(
            nodeCoordinatesAsDouble=tuple((p / 10).ravel().tolist()),
            normalVectorsAsDouble=tuple(n.ravel().tolist()), nodeIndices=tuple(t.ravel().tolist())))
        self.calc = calc
        self.meshManager = NS(createMeshCalculator=lambda: calc)
        lo, hi = p.min(0) / 10, p.max(0) / 10
        self.boundingBox = NS(minPoint=NS(asArray=lambda: tuple(lo.tolist())),
                              maxPoint=NS(asArray=lambda: tuple(hi.tolist())))


class MeshBody(Solid):
    """a box as Fusion may hold it: some faces as triangles, some as quads, one polygon"""

    def __init__(self, name, lo, hi):
        Solid.__init__(self, name, box(lo, hi))
        p, _t, _n = self.shape
        quads = [[4 * i, 4 * i + 1, 4 * i + 2, 4 * i + 3][::1 if i % 2 else -1] for i in range(6)]
        tri = [q for a, b, c, d in quads[:2] for q in (a, b, c, a, c, d)]
        self.mesh = NS(nodeCoordinatesAsDouble=tuple((p / 10).ravel().tolist()),
                       triangleNodeIndices=tuple(tri), quadCount=3,
                       quadNodeIndices=tuple(q for f in quads[2:5] for q in f), polygonCount=1,
                       nodeCountPerPolygon=(4,), polygonNodeIndices=tuple(quads[5]))

    @staticmethod
    def cast(b):
        return b if isinstance(b, MeshBody) else None


@pytest.fixture
def fusion(srv, monkeypatch, tmp_path):
    """Runs the generated code on fake bodies. fusion.sent: every program."""
    root = NS(name="Root", bRepBodies=Items(), meshBodies=Items(), allOccurrences=[])
    gaps, sent = {}, []

    def between(a, b):
        value, overlap = gaps.get(frozenset((a.name, b.name)), (0.05, 0.0))
        between.overlap = overlap
        at = NS(asArray=lambda: (1.0, 2.0, 3.0))
        return NS(value=value, positionOne=at, positionTwo=at)

    def boolean(a, b, _how):
        a.faces = Items([1] if between.overlap else [])
        a.volume = between.overlap
    temp = NS(copy=lambda b: NS(boundingBox=b.boundingBox, faces=Items(), volume=0.0), booleanOperation=boolean)
    adsk = NS(fusion=NS(MeshBody=MeshBody, TemporaryBRepManager=NS(get=lambda: temp),
                        BooleanTypes=NS(IntersectionBooleanType=1)))
    design = NS(rootComponent=root)
    app = NS(measureManager=NS(measureMinimumDistance=between))

    def send(code, compact=True):
        sent.append(code)
        if "importManager" in code or "meshBodies.add" in code:
            path = re.search(r"'([^']*\.stl)'", code).group(1).replace("\\\\", "\\")
            send.imported = os.path.getsize(path)
            return "STATUS: OK\nimported"
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                exec(compile(code, "<job>", "exec"), {
                    "adsk": adsk, "app": app,
                    "_require_design": lambda: design, "find_component": lambda n: root,
                    "volume_of": lambda b: b.volume})
        except RuntimeError as e:
            return "STATUS: ERROR\nRuntimeError: %s" % e
        return "STATUS: OK\n" + out.getvalue()
    monkeypatch.setattr(srv, "_send", send)
    monkeypatch.setattr(srv.tempfile, "tempdir", str(tmp_path))
    yield NS(root=root, gaps=gaps, sent=sent, send=send, app=app)
    assert not os.listdir(tmp_path), "left behind: %s" % os.listdir(tmp_path)


def test_a_print_is_judged_standing_as_in_the_design(srv, fusion):
    """20 x 20 on the bed and 60 tall where Y is up; lying down if told Z"""
    fusion.root.bRepBodies.append(Solid("Post", box((0, 0, 0), (20, 60, 20))))
    assert "20.0 x 60.0 mm on the bed, 20.0 mm tall" in srv.print_check()
    fusion.app.activeViewport = NS(frontEyeDirection=NS(asArray=lambda: (0.0, 0.0, -1.0)),
                                   frontUpDirection=NS(asArray=lambda: (0.0, 1.0, 0.0)))
    assert "20.0 x 20.0 mm on the bed, 60.0 mm tall" in srv.print_check()
    assert "20.0 x 60.0 mm on the bed, 20.0 mm tall" in srv.print_check(up="z")


def test_solids_and_meshes_are_read_from_fusion(srv, fusion):
    fusion.root.bRepBodies.append(Solid("Cube", box((0, 0, 0), (20, 20, 20))))
    fusion.root.meshBodies.append(MeshBody("Block", (40, 0, 0), (70, 20, 10)))
    text = srv.print_check()
    assert text.startswith("STATUS: OK\nnothing found")
    # every triangle, quad and polygon counts, or the volumes were wrong and edges open
    assert "solid 'Cube': 20.0 x 20.0 mm on the bed, 20.0 mm tall, 8.00 cm3" in text
    assert "mesh 'Block': 30.0 x 20.0 mm on the bed, 10.0 mm tall, 6.00 cm3" in text
    calc = fusion.root.bRepBodies[0].calc
    assert calc.surfaceTolerance == 0.002 and calc.maxNormalDeviation == 10     # cm, degrees


def test_which_bodies_are_checked(srv, fusion):
    b = fusion.root.bRepBodies
    b += [Solid("A", box((0, 0, 0), (9, 9, 9))), Solid("B", box((20, 0, 0), (29, 9, 9)), visible=False),
          Solid("C", box((40, 0, 0), (49, 9, 9))), Solid("C", box((60, 0, 0), (69, 9, 9)))]
    text = srv.print_check()
    assert "'A'" in text and "'B'" not in text and "'C #2'" in text and "'C #3'" in text
    assert "'B'" in srv.print_check("B")                    # asked for by name, though hidden
    assert "no body is named 'D'. Bodies: A, B, C, C" in srv.print_check("A, D")
    assert "more than one body is named 'C'" in srv.print_check("C")


def test_only_neighbours_are_measured(srv, fusion):
    b = fusion.root.bRepBodies
    b += [Solid("A", box((0, 0, 0), (10, 10, 10))), Solid("B", box((10.1, 0, 0), (20, 10, 10))),
          Solid("C", box((50, 0, 0), (60, 10, 10)))]
    fusion.gaps[frozenset("AB")] = (0.01, 0.0)              # cm
    assert "'A' and 'B' are only 0.10 mm apart at (10.0, 20.0, 30.0)" in srv.print_check()
    fusion.gaps[frozenset("AB")] = (0.0, 0.0031)            # cm3
    text = srv.print_check()
    assert "'A' and 'B' overlap by 3.1 mm3 at (" in text and "'C'" in text and "and 'C'" not in text


@pytest.mark.parametrize("kw, says", [
    (dict(bed_mm="220x220"), "bed_mm must be"), (dict(bed_mm="a x b x c"), "bed_mm must be"),
    (dict(bed_mm="220x0x250"), "bed_mm must be"), (dict(bed_mm="nanx1x1"), "bed_mm must be"),
    (dict(up="up"), "up must be"), (dict(max_overhang_deg=90), "max_overhang_deg"),
    (dict(min_wall_mm=-1), "min_wall_mm")])
def test_bad_print_check_arguments_never_reach_fusion(srv, fusion, kw, says):
    text = srv.print_check(**kw)
    assert text.startswith("ERROR") and says in text and not fusion.sent


def melted(srv, fusion, *a, **kw):
    fusion.root.bRepBodies[:] = [
        Solid("Plate", box((0, 0, 0), (20, 12, 4))), Solid("Wall", box((8, 0, 2), (13, 12, 12))),
        Solid("Pin", tube((4, 6, -1), (4, 6, 5), 1.5, 16)), Solid("Other", box((90, 0, 0), (99, 9, 9)))]
    return srv.melt_join(*a, **kw)


def test_melting_imports_the_mesh_and_hides_the_originals(srv, fusion):
    text = melted(srv, fusion, "Plate", "Wall", 2, cut_bodies="Pin", detail_mm=1)
    assert text.startswith("STATUS: OK\nmelted 2 bodies with a 2 mm blend") and "imported" in text
    assert fusion.send.imported > 84
    assert "the originals are hidden, not deleted" in text
    assert [b.isLightBulbOn for b in fusion.root.bRepBodies] == [False, False, False, True]
    melted(srv, fusion, "Plate", "Wall", 2, detail_mm=1, hide_originals=False)
    assert all(b.isLightBulbOn for b in fusion.root.bRepBodies)


def test_a_melt_that_is_refused_changes_nothing(srv, fusion):
    text = melted(srv, fusion, "Plate", "Wall, Other", 2, detail_mm=1)
    assert text.startswith("ERROR: the bodies do not all touch") and len(fusion.sent) == 1
    assert "no body is named 'Wal' in Root. Bodies: Other, Pin, Plate, Wall" in melted(
        srv, fusion, "Plate", "Wal", 2)
    assert all(b.isLightBulbOn for b in fusion.root.bRepBodies)


@pytest.mark.parametrize("a, kw, says", [
    (("Plate", "", 2), {}, "at least one"), (("Plate", "Plate", 2), {}, "only once"),
    (("Plate", "Wall", 2), {"cut_bodies": "Wall"}, "only once"),
    (("Plate", "Wall", 2), {"name": "Wall"}, "differently"), (("Plate", "Wall", -1), {}, "blend_mm"),
    (("Plate", "Wall", 2), {"detail_mm": 0.01}, "detail_mm"),
    (("Plate", "Wall", float("nan")), {}, "blend_mm")])
def test_bad_melt_arguments_never_reach_fusion(srv, fusion, a, kw, says):
    text = srv.melt_join(*a, **kw)
    assert text.startswith("ERROR") and says in text and not fusion.sent


def test_without_numpy_only_these_tools_are_missing(srv, fusion, monkeypatch):
    for why, says in (("No module named 'numpy'", "python -m pip install numpy - then restart"),
                      ("No module named 'fusion_mesh'", "fusion_mesh.py is missing - it belongs next to")):
        monkeypatch.setattr(srv, "fusion_mesh", None)
        monkeypatch.setattr(srv, "_MESH_ERROR", ImportError(why))
        for text in (srv.print_check(), srv.melt_join("A", "B", 2)):
            assert text.startswith("ERROR: ") and says in text and not fusion.sent


def test_the_libraries_are_loaded_before_the_first_call():
    """On Windows a tool call that loads numpy never answers: another thread is waiting
    on stdin, and the library's start-up waits for that. Seen live with a real MCP
    client, while every direct call worked."""
    code = """if 1:
        import sys
        import fusion_mcp_server as srv
        import fusion_mesh as fm
        def binary():
            return {n for n, m in list(sys.modules.items())
                    if str(getattr(m, '__file__', '')).endswith(('.pyd', '.so', '.dylib'))}
        before = binary()
        sys.path.insert(0, 'tests')
        from shapes import box, mesh, tube
        bodies = [{'name': n, 'kind': k, 'mesh': mesh(s)} for n, k, s in (
            ('A', 'solid', box((0, 0, 0), (20, 12, 4))), ('B', 'mesh', tube((10, 6, 2), (10, 6, 12), 3, 16)))]
        head = {'bodies': bodies, 'pairs': []}
        fm.print_check(head, (220, 220, 250), 'z', 45.0, 0.8, 0.2)
        print(fm.melt_report(head, 0, 2.0, 1.0, sys.argv[1])[1], sorted(binary() - before))
    """
    out = subprocess.run([sys.executable, "-c", code, os.devnull], capture_output=True, text=True, timeout=60,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert out.stdout.strip() == "True []", out.stdout + out.stderr


def test_dumped_numbers_survive_json(srv, tmp_path):
    """names can hold quotes, umlauts and line breaks"""
    ns = {"adsk": NS(fusion=NS(MeshBody=MeshBody))}
    exec(srv._DUMP_MESHES, ns)
    f = str(tmp_path / "dump.bin")
    name = 'Gr\u00f6\u00dfe "1"\n{x}'
    ns["_mcp_dump"](f, [(name, Solid(name, prism([(0, 0), (5, 0), (0, 5)], 2)))], {"pairs": []})
    head = fm.read_dump(f)
    assert head["bodies"][0]["name"] == name and head["bodies"][0]["mesh"].volume() == pytest.approx(25)
    assert head["pairs"] == []
