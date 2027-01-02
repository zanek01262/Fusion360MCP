"""extrude_profile and picking edges by description, executed against small fakes.

The fakes do what Fusion did when it was measured (build 2707.1.38, 2026-12): the
xz sketch has its second axis along -z and the yz sketch its first; a join that does
not touch is healthy and leaves a loose body; a cut that misses is only a warning;
convexEdges counts smooth edges as convex, so the angle is measured."""
import contextlib
import io
import json
import math
from types import SimpleNamespace as NS

import pytest

from test_organic_tools import Collection, Named, Pt, Timeline, gen


# ---------------------------------------------------------------- outlines
def through(a, m, b, n=200):
    """Points of the arc from a over m to b."""
    d = 2 * (a[0] * (m[1] - b[1]) + m[0] * (b[1] - a[1]) + b[0] * (a[1] - m[1]))
    s = [p[0] ** 2 + p[1] ** 2 for p in (a, m, b)]
    c = ((s[0] * (m[1] - b[1]) + s[1] * (b[1] - a[1]) + s[2] * (a[1] - m[1])) / d,
         (s[0] * (b[0] - m[0]) + s[1] * (a[0] - b[0]) + s[2] * (m[0] - a[0])) / d)
    w = [math.atan2(p[1] - c[1], p[0] - c[0]) for p in (a, m, b)]
    turn = (w[2] - w[0]) % (2 * math.pi)
    if (w[1] - w[0]) % (2 * math.pi) > turn:
        turn -= 2 * math.pi
    r = math.dist(a, c)
    return [(c[0] + r * math.cos(w[0] + turn * i / n), c[1] + r * math.sin(w[0] + turn * i / n))
            for i in range(n + 1)]


def area(points):
    return abs(sum(a[0] * b[1] - a[1] * b[0] for a, b in zip(points, points[1:] + points[:1]))) / 2


def size(out):
    pts = []
    for i, s in enumerate(out["s"]):
        a, b = out["v"][i], out["v"][(i + 1) % len(out["v"])]
        pts += [a] if s[0] == "line" else through(a, s[1], b)[:-1] if s[0] == "arc" else [a] + s[1]
    return area(pts)


@pytest.mark.parametrize("spec, true", [
    ([[0, 0], [30, 0], [30, 10], [0, 10]], 300),
    ([[0, 0], [30, 0], [30, 10], [0, 10], [0, 0]], 300),                     # closed by the caller
    ({"rect": [0, 0, 30, 10]}, 300),
    ({"rect": [0, 0, 30, 10], "corner": 3}, 300 - (4 - math.pi) * 9),
    ({"rect": [30, 10, 0, 0], "corner": 5}, 300 - (4 - math.pi) * 25),       # two sides used up
    ([[0, 0], [30, 0, 4], [30, 10], [0, 10]], 300 - (1 - math.pi / 4) * 16),
    # an inside corner gains what an outside one loses
    ([[0, 0], [20, 0], [20, 5], [5, 5, 3], [5, 20], [0, 20]], 175 + (1 - math.pi / 4) * 9),
    ([[0, 0], [10, 0, 2], [5, 10]], 50 - 4 * (1 / math.tan(math.atan(2) / 2) - (math.pi - math.atan(2)) / 2)),
    ([[0, 0], [10, 0], {"arc": [[15, 5], [10, 10]]}, [0, 10]], 100 + math.pi * 12.5),
    ([[0, 0], {"arc": [[5, -5], [10, 0]]}, {"arc": [[5, 5], [0, 0]]}], math.pi * 25),
    ({"slot": [0, 0, 20, 0], "width": 6}, 120 + math.pi * 9),
    ({"slot": [1, 2, 13, 18], "width": 6}, 120 + math.pi * 9)])
def test_outlines_enclose_the_right_area(srv, spec, true):
    assert size(srv._outline(spec)) == pytest.approx(true, rel=2e-4)
    assert size(srv._outline(spec, 25.4)) == pytest.approx(true * 25.4 ** 2, rel=2e-4)


def test_a_rounded_corner_touches_both_sides(srv):
    out = srv._outline([[0, 0], [30, 0, 4], [30, 20], [0, 20]])
    assert out["v"] == [pytest.approx(p) for p in ((0, 0), (26, 0), (30, 4), (30, 20), (0, 20))]
    k = 4 * math.sqrt(0.5)
    assert out["s"][1] == ("arc", pytest.approx((26 + k, 4 - k)))
    # nothing to round where the line runs straight on
    assert len(srv._outline([[0, 0], [15, 0, 4], [30, 0], [30, 20]])["v"]) == 4


@pytest.mark.parametrize("spec, says", [
    ([[0, 0], [1, 0]], "encloses nothing"), ([[0, 0]], "2 to 2000"), ({"ring": 1}, "whole shape is one of"),
    ({"circle": [0, 0, 0]}, "at least 0.01"), ({"circle": [0, 0, 3], "corner": 1}, "whole shape is one of"),
    ([[0, 0], [5, 0], [5, 0], [0, 5]], "same point"), ([[0, 0], [5, 0, -1], [0, 5]], "must be positive"),
    ([{"arc": [[1, 1], [2, 0]]}, [0, 5]], "first one is a corner"), ([[0, 0], {"arc": [[1, 1]]}, [3, 3]], "arc is"),
    ([[0, 0], {"curve": [[1, 1]]}, [3, 3]], "2 or more points"),
    ([[0, 0], {"curve": [[1, 1], [2, 0]], "tangent": "yes"}, [3, 3]], "tangent is"),
    ([[0, 0], [10, 0, 6], [10, 10, 6], [0, 10]], "need 2.00 mm more"),
    ([[0, 0], [10, 0, 1], {"arc": [[15, 5], [10, 10]]}, [0, 10]], "between two straight lines"),
    ([[0, 0], [10, 0], [10, float("nan")]], "not a usable number"), ([[0, 0], [10, 0], [True, 5]], "not a usable number"),
    ({"smooth": [[0, 0], [5, 0]]}, "at least 3"), ({"slot": [0, 0, 0, 0], "width": 3}, "two different ends"),
    ([[0, 0], [10, 0, 1], [5, 0], [5, 5]], "folds back")])
def test_impossible_outlines_are_refused(srv, spec, says):
    with pytest.raises((ValueError, TypeError), match=says):
        srv._outline(spec)


# ---------------------------------------------------------------- the extrusion
class Body(Named):
    def __init__(self, name, size, faces=6):
        Named.__init__(self, name=name, size=size, faces=NS(count=faces), lumps=NS(count=1))
        self.boundingBox = NS(minPoint=Pt(0, 0, 0), maxPoint=Pt(1, 1, 1))


class Fusion:
    """works(input, area) may change bodies; it returns the feature's warning or None"""
    FLAT = {"xY": lambda p: (p.x, p.y, p.z), "xZ": lambda p: (p.x, -p.z, p.y), "yZ": lambda p: (-p.z, p.y, p.x)}

    def __init__(self, bodies=(), works=None, areas=None, copies=1, beside=False):
        self.copies, self.beside = copies, beside      # beside: the hole lies outside of the outline
        self.tl, self.drawn, self.sketch, self.ein = Timeline(), [], None, None
        self.bodies = Collection(Body(n, v) for n, v in bodies)
        self.works, self.areas, self.tangent = works, areas, []
        self.design = NS(designType="param", timeline=self.tl, userParameters=[NS(name="wall")], unitsManager=NS(
            isValidExpression=lambda e, u: "wall" in e, evaluateExpression=lambda e, u: 1.2))
        self.host = NS(name="Root", bRepBodies=self.bodies, sketches=NS(add=self.new_sketch),
                       features=NS(extrudeFeatures=NS(createInput=self.new_input, add=self.extrude)),
                       **{k + "ConstructionPlane": k for k in self.FLAT})

    def new_sketch(self, plane):
        def curve(kind):
            def add(*a):
                pts = [getattr(p, "geometry", p) for p in (a[0] if kind == "spline" else a)]
                c = Named(kind=kind, pts=pts, raw=a, isClosed=False, fitPoints=[NS() for _p in pts])
                self.drawn.append(c)
                return c
            return add

        def outline():
            pts = [p for c in self.drawn if c.kind != "circle" for p in (
                through(*[(q.x, q.y) for q in c.pts])[:-1] if c.kind == "arc" else
                [(q.x, q.y) for q in (c.pts if c.isClosed else c.pts[:-1])])]
            round_ = [math.pi * c.pts[1] ** 2 for c in self.drawn if c.kind == "circle"]
            if self.copies > 1:     # only whole shapes of one circle each, or of one in another
                each = len(round_) // self.copies
                whole = [2 * max(round_[i:i + each]) - sum(round_[i:i + each]) for i in range(0, len(round_), each)]
                n = self.areas or len(round_)
                return Collection([NS(profileLoops=NS(count=each if i < len(whole) else 1), areaProperties=lambda i=i: NS(
                    area=whole[i])) for i in range(n)])
            whole = area(pts) - sum(round_) if pts else 2 * max(round_) - sum(round_)
            n = self.areas or 1 + len(round_) - (not pts)
            return Collection([NS(profileLoops=NS(count=n if i == 0 and not self.beside else 1),
                                  areaProperties=lambda: NS(area=whole)) for i in range(n)])

        class Sketch(Named):
            profiles = property(lambda s: outline())
        self.sketch = Sketch(
            plane=plane, modelToSketchSpace=lambda p: Pt(*self.FLAT[plane](p)),
            sketchPoints=NS(add=lambda p: Named(geometry=p, isFixed=False)),
            geometricConstraints=NS(addTangent=lambda a, b: self.tangent.append((a.kind, b.kind))),
            sketchCurves=NS(sketchLines=NS(addByTwoPoints=curve("line")),
                            sketchArcs=NS(addByThreePoints=curve("arc")),
                            sketchFittedSplines=NS(add=curve("spline")),
                            sketchCircles=NS(addByCenterRadius=curve("circle"))))
        return self.tl.put(self.sketch)

    def new_input(self, prof, op):
        e = self.ein = NS(op=op, prof=prof, participantBodies=None, startExtent=None)
        e.setDistanceExtent = lambda sym, v: setattr(e, "extent", ("one", v))
        e.setSymmetricExtent = lambda v, full: setattr(e, "extent", ("both", v, full))
        e.setTwoSidesExtent = lambda a, b: setattr(e, "extent", ("two", a, b))
        e.setAllExtent = lambda d: setattr(e, "extent", ("all", d))
        return e

    def extrude(self, ein):
        before = [(b, b.size) for b in self.bodies]
        made = Collection()
        tall = ein.extent[1]
        tall = 1.2 if isinstance(tall, str) and tall != "through" else tall
        profs = ein.prof if isinstance(ein.prof, list) else [ein.prof]
        area_ = sum(p.areaProperties().area for p in profs)
        said = None
        if self.works:
            said = self.works(self, ein, area_)
        elif ein.op == "new":
            made += [Body("Body%d" % (9 + i), p.areaProperties().area * abs(tall)) for i, p in enumerate(profs)]
            self.bodies += made
        else:
            self.bodies[0].size += area_ * abs(tall) * (1 if ein.op == "join" else -1)

        def undo():
            self.bodies[:] = [b for b, _v in before]
            for b, v in before:
                b.size = v
        return self.tl.put(Named(bodies=made, healthState=1 if said else 0, errorOrWarningMessage=said or ""), undo)

    def run(self, code, **more):
        adsk = NS(core=NS(Point3D=NS(create=Pt), ObjectCollection=NS(create=Collection),
                          ValueInput=NS(createByReal=lambda v: v, createByString=lambda s: s)),
                  fusion=NS(DesignTypes=NS(ParametricDesignType="param"),
                            FeatureOperations=NS(NewBodyFeatureOperation="new", JoinFeatureOperation="join",
                                                 CutFeatureOperation="cut", IntersectFeatureOperation="intersect"),
                            OffsetStartDefinition=NS(create=lambda v: v),
                            ThroughAllExtentDefinition=NS(create=lambda: "through")))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            exec(compile(code, "<gen>", "exec"), dict(
                more, adsk=adsk, _require_design=lambda: self.design,
                find_component=lambda n: self.host, volume_of=lambda b: b.size))
        return out.getvalue()


L_SHAPE = [[0, 0], [30, 0], [30, 6], [6, 6, 3], [6, 20], [0, 20]]


def extrude(srv, captured, f, *a, **kw):
    return f.run(gen(srv, captured, "extrude_profile", *a, **kw))


def test_a_new_body(srv, captured):
    f = Fusion()
    text = extrude(srv, captured, f, json.dumps(L_SHAPE), 10, name="Bracket")
    true = (30 * 6 + 14 * 6 + (1 - math.pi / 4) * 9) * 10
    assert "new body 'Bracket': %.1f mm^3" % true in text and "ERROR" not in text
    assert f.ein.op == "new" and f.ein.extent == ("one", pytest.approx(1.0)) and f.ein.startExtent is None
    assert f.sketch.name == "Outline_Bracket" and f.sketch.isVisible is False


def test_curves_share_their_corner_points(srv, captured):
    """ends that only lie on each other can leave the outline open"""
    f = Fusion()
    extrude(srv, captured, f, json.dumps(L_SHAPE), 10)
    ends = [(c.raw[0], c.raw[-1]) for c in f.drawn]
    assert len(ends) == 7 and all(a[1] is b[0] for a, b in zip(ends, ends[1:] + ends[:1]))


@pytest.mark.parametrize("plane, first", [("xy", (3, 1)), ("xz", (3, -1)), ("yz", (-1, 3))])
def test_the_plane_s_own_axes(srv, captured, plane, first):
    f = Fusion()
    extrude(srv, captured, f, "[[30, 10], [60, 10], [60, 40]]", 5, plane=plane)
    assert f.sketch.plane == {"xy": "xY", "xz": "xZ", "yz": "yZ"}[plane]
    p = f.drawn[0].pts[0]
    assert (p.x, p.y) == pytest.approx(first)


def test_smooth_joins_are_held_in_place(srv, captured):
    f = Fusion()
    extrude(srv, captured, f, json.dumps([[0, 0], [30, 0], {"curve": [[35, 8], [28, 16], [20, 20]], "tangent": "both"},
                                          [0, 20]]), 5)
    assert f.tangent == [("spline", "line"), ("spline", "line")]
    spline = [c for c in f.drawn if c.kind == "spline"][0]
    assert len(spline.pts) == 4 and all(p.isFixed for p in spline.fitPoints)
    f = Fusion()
    extrude(srv, captured, f, '{"smooth": [[0,0],[30,0],[30,20],[0,20]]}', 5)
    assert f.drawn[0].isClosed is True


def test_holes_units_offset_and_symmetry(srv, captured):
    f = Fusion()
    text = extrude(srv, captured, f, '{"rect": [0,0,2,1]}', 0.5, holes_json='[{"circle": [0.5,0.5,0.25]}]',
                   units="in", offset=-1, symmetric=True)
    assert "%.1f mm^3" % ((2 - math.pi / 16) * 0.5 * 25.4 ** 3) in text
    assert f.ein.startExtent == pytest.approx(-2.54) and f.ein.extent == ("both", pytest.approx(1.27), True)


def test_an_expression_stays_linked(srv, captured):
    f = Fusion()
    assert "new body" in extrude(srv, captured, f, '{"rect": [0,0,20,10]}', "wall * 2")
    assert f.ein.extent == ("one", "wall * 2")
    f = Fusion()
    with pytest.raises(RuntimeError, match="'wal' is neither a number nor.*Parameters: wall"):
        extrude(srv, captured, f, '{"rect": [0,0,20,10]}', "wal")
    assert not f.tl
    f = Fusion()
    extrude(srv, captured, f, '{"rect": [0,0,20,10]}', "12.5")
    assert f.ein.extent == ("one", pytest.approx(1.25))


def test_an_offset_follows_a_parameter_too(srv, captured):
    """a lid started at 32 mm, and the box grew into it when its height was changed"""
    f = Fusion()
    extrude(srv, captured, f, '{"rect": [0,0,20,10]}', 3, offset="wall * 4")
    assert f.ein.startExtent == "wall * 4" and f.ein.extent == ("one", pytest.approx(0.3))
    f = Fusion()
    with pytest.raises(RuntimeError, match="offset 'hight' is neither a number nor"):
        extrude(srv, captured, f, '{"rect": [0,0,20,10]}', 3, offset="hight")
    assert not f.tl
    for zero in (0, "0", 0.0):
        f = Fusion()
        extrude(srv, captured, f, '{"rect": [0,0,20,10]}', 3, offset=zero)
        assert f.ein.startExtent is None


def test_copies_in_one_feature(srv, captured):
    f = Fusion([("Box", 50.0)], copies=3)
    text = extrude(srv, captured, f, '{"circle": [7,7,4]}', 10, holes_json='[{"circle": [7,7,1]}]',
                   repeat_json="[[76,0],[0,46]]", operation="join", target_body="Box")
    assert [(round(c.pts[0].x, 6), round(c.pts[0].y, 6)) for c in f.drawn] == [
        (0.7, 0.7), (0.7, 0.7), (8.3, 0.7), (8.3, 0.7), (0.7, 5.3), (0.7, 5.3)]
    assert len(f.ein.prof) == 3 and "'Box' changed by %+.1f mm^3" % (3 * 15 * math.pi * 10) in text
    assert "join 'Join_Box' x 3" in text and f.sketch.name == "Outline_Join_Box"


def test_copies_that_are_bodies_of_their_own(srv, captured):
    f = Fusion(copies=3)
    text = extrude(srv, captured, f, '{"circle": [0,0,0.1]}', 1, name="Peg", units="in", repeat_json="[[1,0],[2,0]]")
    assert [b.name for b in f.bodies] == ["Peg", "Peg 2", "Peg 3"]
    assert "3 new bodies, 'Peg', 'Peg 2', 'Peg 3': %.1f mm^3 each" % (math.pi * 2.54 ** 2 * 25.4) in text
    assert [round(c.pts[0].x, 6) for c in f.drawn] == [0, 2.54, 5.08]
    f = Fusion(copies=2, areas=3)
    text = extrude(srv, captured, f, '{"circle": [0,0,3]}', 4, repeat_json="[[5,0]]")
    assert "encloses 3 areas instead of 2 - does it cross itself, or do two copies overlap?" in text and not f.tl


def test_a_cut_without_a_name_is_named_after_its_body(srv, captured):
    for op in ("cut", "join"):
        f = Fusion([("Plate", 10.0)])
        text = extrude(srv, captured, f, '{"rect": [0,0,20,10]}', 5, operation=op, target_body="Plate")
        assert "%s '%s_Plate': 'Plate' changed" % (op, op.capitalize()) in text and f.tl[-1].name == op.capitalize() + "_Plate"
    f = Fusion()
    extrude(srv, captured, f, '{"rect": [0,0,20,10]}', 5)
    assert f.bodies[0].name == "Part"


def test_a_cut_right_through_goes_both_ways(srv, captured):
    """setAllExtent cut only one side of the sketch plane and called itself healthy"""
    f = Fusion([("Plate", 10.0), ("Lid", 5.0)], lambda f, e, a: setattr(f.bodies[0], "size", 9.0))
    text = extrude(srv, captured, f, '{"circle": [5,5,2]}', "all", operation="cut", target_body="Plate")
    assert f.ein.extent == ("two", "through", "through")
    assert f.ein.participantBodies == [f.bodies[0]]
    assert "'Plate' changed by -1000.0 mm^3, now 9000.0 mm^3" in text


def split(f, _ein, _area):
    f.bodies[0].size = 6.0
    f.bodies.append(Body("Plate (1)", 3.0))


def test_a_cut_that_splits_the_body(srv, captured):
    f = Fusion([("Plate", 10.0)], split)
    text = extrude(srv, captured, f, '{"rect": [0,0,2,90]}', "all", operation="cut", target_body="Plate")
    assert "changed by -1000.0 mm^3" in text
    assert "NOTE: this split 'Plate' into 2 bodies: 'Plate' 6000.0 mm^3, 'Plate (1)' 3000.0 mm^3" in text


@pytest.mark.parametrize("op, works, says", [
    ("join", lambda f, e, a: f.bodies.append(Body("Body2", 1.0)), "does not touch 'Plate'"),
    ("cut", lambda f, e, a: "No target body found to cut", "does not reach into 'Plate'"),
    ("intersect", lambda f, e, a: None, "does not reach into 'Plate'"),
    ("cut", lambda f, e, a: setattr(f.bodies[0], "size", 9.0) or "Some faces failed", "Some faces failed")])
def test_what_goes_wrong_is_undone(srv, captured, op, works, says):
    f = Fusion([("Plate", 10.0)], works)
    text = extrude(srv, captured, f, '{"rect": [0,0,20,10]}', 5, operation=op, target_body="Plate")
    assert text.startswith("ERROR") and says in text and "Nothing was kept." in text
    assert not f.tl and [(b.name, b.size) for b in f.bodies] == [("Plate", 10.0)]


def test_a_join_inside_the_body_is_a_warning(srv, captured):
    f = Fusion([("Plate", 10.0)], lambda f, e, a: None)
    text = extrude(srv, captured, f, '{"rect": [0,0,20,10]}', 5, operation="join", target_body="Plate")
    assert "*** WARNING" in text and "changed nothing" in text


def test_an_outline_that_crosses_itself(srv, captured):
    f = Fusion(areas=2)
    text = extrude(srv, captured, f, "[[0,0],[10,10],[10,0],[0,10]]", 5)
    assert "ERROR" in text and "encloses 2 areas instead of 1 - does it cross itself?" in text and not f.tl


def test_a_hole_beside_the_outline(srv, captured):
    f = Fusion(beside=True)
    text = extrude(srv, captured, f, '{"rect": [0,0,20,10]}', 5, holes_json='[{"circle": [40,5,2]}]')
    assert "ERROR" in text and "does a hole reach over its edge" in text and not f.tl


def test_a_body_with_the_wrong_volume_is_not_kept(srv, captured):
    f = Fusion(works=lambda f, e, a: f.bodies.append(Body("Body1", 0.1)))
    f.host.features.extrudeFeatures.add = lambda e, add=f.extrude: (
        add(e), setattr(f.tl[-1], "bodies", Collection([f.bodies[-1]])), f.tl[-1])[-1]
    text = extrude(srv, captured, f, '{"rect": [0,0,20,10]}', 5)
    assert "the body has 100.0 mm^3 where the outline gives 1000.0" in text and not f.bodies


@pytest.mark.parametrize("a, kw, says", [
    (("[[0,0],[1,0],[1,1]]", 5), {"operation": "add"}, "operation must be"),
    (("[[0,0],[1,0],[1,1]]", 5), {"operation": "cut"}, "needs target_body"),
    (("[[0,0],[1,0],[1,1]]", 5), {"target_body": "A"}, "takes no target_body"),
    (("[[0,0],[1,0],[1,1]]", 5), {"plane": "zz"}, "plane must be"), (("[[0,0],", 5), {}, ""),
    (("[[0,0],[1,0],[1,1]]", 5), {"units": "cm"}, "units must be"), (("[[0,0],[1,0],[1,1]]", 0), {}, "must not be 0"),
    (("[[0,0],[1,0],[1,1]]", "all"), {}, "for cuts"), (("[[0,0],[1,0],[1,1]]", " "), {}, "distance is empty"),
    (("[[0,0],[1,0],[1,1]]", 5), {"holes_json": '{"circle":[0,0,1]}'}, "must be a list"),
    (("[[0,0],[1,0],[1,1]]", 5), {"offset": ""}, "offset is empty"),
    (("[[0,0],[1,0],[1,1]]", 5), {"offset": float("nan")}, "not a usable number"),
    (("[[0,0],[1,0],[1,1]]", 5), {"repeat_json": "[]"}, "must be a list of up to 500"),
    (("[[0,0],[1,0],[1,1]]", 5), {"repeat_json": "[[5,0],[5,0]]"}, "two copies would lie on each other"),
    (("[[0,0],[1,0],[1,1]]", 5), {"repeat_json": "[[0,0]]"}, "two copies would lie on each other"),
    (("[[0,0],[1,0],[1,1]]", 5), {"repeat_json": "[[5,0,1]]"}, "a move in repeat_json"),
    (("[[0,0],[1,0],[1,1]]", 5), {"holes_json": "[[[0,0]]]"}, "hole 0:")])
def test_bad_arguments_never_reach_fusion(srv, captured, a, kw, says):
    text = srv.extrude_profile(*a, **kw)
    assert text.startswith("ERROR") and says in text and not captured


# ---------------------------------------------------------------- picking edges
class Vec(Pt):
    def dotProduct(self, o):
        return self.x * o.x + self.y * o.y + self.z * o.z

    def crossProduct(self, o):
        return Vec(self.y * o.z - self.z * o.y, self.z * o.x - self.x * o.z, self.x * o.y - self.y * o.x)


class Plane:
    pass


class Cylinder:
    pass


class Line3D:
    pass


class Circle3D:
    pass


class Bracket(Named):
    """An outline in x-z (mm), 20 mm deep along y, with an upright hole through one side
    face. Edge ids: 100+i along y at corner i, 200+i in front, 300+i behind, 400 the hole."""

    def __init__(self, outline, hole=None, deep=20.0):
        Named.__init__(self, name="Bracket", isValid=True, size=10.0)
        self.edges, self.ids = Collection(), {}
        n = len(outline)
        side, along = [], []
        for i in range(n):
            (x0, z0), (x1, z1) = outline[i], outline[(i + 1) % n]
            w = math.dist(outline[i], outline[(i + 1) % n])
            along.append(((x1 - x0) / w, 0, (z1 - z0) / w))
            side.append(self.face(Plane(), lambda p, v=((z1 - z0) / w, 0, (x0 - x1) / w): v))
        front, back = self.face(Plane(), lambda p: (0, -1, 0)), self.face(Plane(), lambda p: (0, 1, 0))

        def neg(v):
            return tuple(-c for c in v)
        for i, (x, z) in enumerate(outline):
            x1, z1 = outline[(i + 1) % n]
            inward = neg(side[i].evaluator.getNormalAtPoint(None)[1].asArray())
            self.line(100 + i, (x, 0, z), (x, deep, z), (side[i - 1], neg(along[i - 1])), (side[i], along[i]))
            self.line(200 + i, (x, 0, z), (x1, 0, z1), (front, inward), (side[i], (0, 1, 0)))
            self.line(300 + i, (x, deep, z), (x1, deep, z1), (back, inward), (side[i], (0, -1, 0)))
        if hole:
            i, cx, cy, z, r = hole
            wall = self.face(Cylinder(), lambda p: ((cx - p.x * 10) / r, (cy - p.y * 10) / r, 0))
            self.edge(400, Circle3D(), 2 * math.pi * r, lambda t: (
                cx + r * math.cos(2 * math.pi * t), cy + r * math.sin(2 * math.pi * t), z),
                lambda t: (-math.sin(2 * math.pi * t), math.cos(2 * math.pi * t), 0),
                (side[i], (-1, 0, 0)), (wall, (0, 0, -1)))      # seen halfway round, at -x
        self.boundingBox = NS(minPoint=Pt(0, 0, 0), maxPoint=Pt(9, 9, max(z for _x, z in outline) / 10))
        self.faces = []

    @staticmethod
    def face(kind, normal):
        return Named(geometry=kind, pointOnFace=Pt(0, 0, 0), evaluator=NS(
            getNormalAtPoint=lambda p: (True, Vec(*normal(p)))))

    def line(self, tid, a, b, *sides):
        n = math.dist(a, b)
        self.edge(tid, Line3D(), n, lambda t: tuple(p + (q - p) * t for p, q in zip(a, b)),
                  lambda t: tuple((q - p) / n for p, q in zip(a, b)), *sides)

    def edge(self, tid, kind, length, at, way, *sides):
        def pt(t):
            return Pt(*[v / 10 for v in at(t)])
        ev = NS(getParameterExtents=lambda: (True, 0.0, 1.0), getPointAtParameter=lambda t: (True, pt(t)),
                getEndPoints=lambda: (True, pt(0), pt(1)), getParameterAtPoint=lambda p: (True, 0.5),
                getTangent=lambda t: (True, Vec(*way(t))))
        co = Collection()
        for f, into in sides:           # a face lies to the left of its edges
            left = f.evaluator.getNormalAtPoint(pt(0.5))[1].crossProduct(Vec(*way(0.5)))
            co.append(NS(isOpposedToEdge=left.dotProduct(Vec(*into)) < 0, loop=NS(face=f)))
        e = Named(tempId=tid, geometry=kind, length=length / 10, evaluator=ev, coEdges=co, startVertex=NS(),
                  faces=Collection([s[0] for s in sides]), at=pt)
        self.edges.append(e)
        self.ids[tid] = e

    def findByTempId(self, tid):
        return [self.ids[tid]] if tid in self.ids else []


# an L with one corner (100+2) where the top of the foot runs straight on
CORNERS = [(0, 0), (40, 0), (40, 6), (20, 6), (6, 6), (6, 30), (0, 30)]


def pick(srv, captured, tool="select_edges", board=(-10, 0), fillets=None, **kw):
    """The text, and the edges picked. The board fills x = board[0]..board[1]."""
    body = Bracket(CORNERS, hole=(0, 30, 10, 0, 3))
    board_ = Named(name="Board", isValid=True, size=1.0)

    def measure(a, b):
        if b is board_:
            return NS(value=max(board[0] / 10 - a.x, a.x - board[1] / 10, 0.0))
        return NS(value=min(a.distanceTo(b.at(i / 50)) for i in range(51)))
    tl = Timeline()

    def add(inp):
        fillets.append(inp)
        body.size -= 0.215 * inp.r ** 2 * sum(e.length for e in inp.edges)
        return tl.put(Named())

    def new_input():
        i = NS()
        i.addConstantRadiusEdgeSet = lambda e, r, chain: i.__dict__.update(edges=e, r=r)
        return i
    host = NS(name="Root", bRepBodies=Collection([board_, body]),
              features=NS(filletFeatures=NS(createInput=new_input, add=add)))
    design = NS(rootComponent=host, timeline=tl, findEntityByToken=lambda t: [])
    kw.setdefault("body_name", "Bracket")
    code = gen(srv, captured, tool, **kw)
    if not captured:
        return code, None
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(code, "<gen>", "exec"), {
            "adsk": NS(core=NS(Point3D=NS(create=Pt), ObjectCollection=NS(create=Collection),
                               ValueInput=NS(createByReal=lambda v: v))),
            "app": NS(measureManager=NS(measureMinimumDistance=measure)), "volume_of": lambda b: b.size,
            "_require_design": lambda: design, "find_component": lambda n: host})
    text = out.getvalue()
    ids = [ln for ln in text.splitlines() if ln.startswith("edge_tempids=")]
    return text, sorted(int(t) for t in ids[0][13:].split(",") if t) if ids else None


ALL = sorted(b + i for b in (100, 200, 300) for i in range(7)) + [400]


@pytest.mark.parametrize("kw, ids", [
    ({}, ALL),
    ({"corner": "inside"}, [104]),
    ({"corner": "smooth"}, [103]),
    ({"corner": "outside"}, [i for i in ALL if i not in (103, 104)]),
    ({"direction": "y"}, [100, 101, 102, 103, 104, 105, 106]),
    ({"direction": "y", "corner": "outside", "x_min_mm": 39}, [101, 102]),
    ({"direction": "z", "z_min_mm": 10}, [204, 206, 304, 306]),
    ({"face_pair": "cylinder"}, [400]), ({"face_pair": "curved|-z"}, [400]), ({"face_pair": "curved|+z"}, []),
    ({"face_pair": "x|z", "corner": "outside"}, [100, 101, 102, 105, 106]),
    ({"face_pair": "+z|-x"}, [106]), ({"face_pair": "-x"}, [100, 106, 206, 306]),
    ({"min_len_mm": 30}, [200, 206, 300, 306]), ({"max_len_mm": 6.5}, [201, 205, 301, 305]),
    # a closed edge counts where its centre is
    ({"x_min_mm": 29.9, "x_max_mm": 30.1, "corner": "outside", "face_pair": "curved"}, [400]),
    ({"y_max_mm": 0.0}, [200, 201, 202, 203, 204, 205, 206]),
    ({"near_mm": "6,10,7"}, [104]), ({"near_mm": "6,10,7", "expect": 2}, [100, 104]),
    ({"near_mm": "30,10,1", "corner": "smooth"}, [103]),
    # only what lies on the board all along, not what merely ends there
    ({"touching": "Board"}, [100, 106, 206, 306]), ({"touching": "Board", "gap_mm": 7}, [
        100, 104, 105, 106, 204, 205, 206, 304, 305, 306])])
def test_edges_by_description(srv, captured, kw, ids):
    assert pick(srv, captured, **kw)[1] == ids


def test_another_number_of_edges_than_expected_is_an_error(srv, captured):
    assert pick(srv, captured, corner="inside", expect=1)[1] == [104]
    with pytest.raises(RuntimeError, match=r"expected 2 edge\(s\), found 1 - nothing was changed"):
        pick(srv, captured, corner="inside", expect=2)
    with pytest.raises(RuntimeError, match="0 other bodies are named 'Bord'. Bodies: Board, Bracket"):
        pick(srv, captured, touching="Bord")
    with pytest.raises(RuntimeError, match="no solid body is named 'Brackt' in Root"):
        pick(srv, captured, body_name="Brackt")


def test_each_edge_is_described(srv, captured):
    text, _ids = pick(srv, captured, near_mm="6,10,8")
    assert "tempId=104 len=20.00mm mid=(6.00, 10.00, 6.00) inside  Plane|Plane  2.00 mm away" in text
    assert "matched 1 edge(s)" in text


@pytest.mark.parametrize("kw, says", [
    ({"corner": "convex"}, "corner must be"), ({"direction": "up"}, "direction must be"),
    ({"face_pair": "round"}, "face_pair"), ({"face_pair": "x|y|z"}, "one or two faces"),
    ({"near_mm": "1,2"}, "near_mm must be"), ({"near_mm": "a,b,c"}, "near_mm must be"),
    ({"expect": 0}, "expect must be"), ({"gap_mm": 1}, "belongs to touching"),
    ({"x_min_mm": float("nan")}, "not a usable number")])
def test_bad_criteria_never_reach_fusion(srv, captured, kw, says):
    text = srv.select_edges(**kw)
    assert text.startswith("ERROR") and says in text and not captured
    if "nan" not in str(kw):
        text = srv.fillet_edges_smart(1, pick_json=json.dumps(kw))
        assert text.startswith("ERROR: pick_json: ") and says in text and not captured


@pytest.mark.parametrize("given, says", [("[1]", "must be an object"), ("{}", "names no criteria"), ("{", ""),
                                         ('{"cornr": "inside"}', "unknown edge criteria ['cornr']")])
def test_a_bad_pick_is_refused(srv, captured, given, says):
    text = srv.fillet_edges_smart(1, pick_json=given)
    assert text.startswith("ERROR: pick_json: ") and says in text and not captured
    assert "not both" in srv.fillet_edges_smart(1, edge_tempids="1", pick_json='{"corner": "inside"}')


def test_picking_and_filleting_in_one_call(srv, captured):
    done = []
    text, _ = pick(srv, captured, "fillet_edges_smart", fillets=done, radius_mm=2,
                   pick_json='{"corner": "inside", "expect": 1}')
    assert "RESOLVED: radius=2.00mm" in text
    assert [[e.tempId for e in i.edges] for i in done] == [[104]] and done[0].r == pytest.approx(0.2)


@pytest.mark.parametrize("criteria", ['{"corner": "inside", "expect": 3}', '{"face_pair": "cone"}'])
def test_nothing_is_filleted_when_the_pick_fails(srv, captured, criteria):
    done = []
    with pytest.raises(RuntimeError, match="nothing was"):
        pick(srv, captured, "fillet_edges_smart", fillets=done, radius_mm=2, pick_json=criteria)
    assert not done


def test_which_tools_can_be_batched(srv):
    assert {"extrude_profile", "fillet_edges_smart"} <= srv.BATCHABLE
    # these work on a file outside Fusion, which a batch would only have after its end
    assert not {"print_check", "melt_join"} & srv.BATCHABLE
