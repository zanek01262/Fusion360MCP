"""tapered_tube, loft_sections and join_smooth, executed against small fakes.

The fakes do what Fusion did when it was measured (build 2707.1.38, 2026-12):
a taper angle is rounded to 0.1 degree when the sweep is created or its .value is
set, but kept when set as an expression; a join of bodies that do not touch
succeeds and leaves them apart; every change to a body gives its edges new ids;
a loft through sections out of order is built and called healthy."""
import contextlib
import io
import itertools
import json
import math
from types import SimpleNamespace as NS

import pytest


class Pt:
    def __init__(self, x, y, z=0.0):
        self.x, self.y, self.z = x, y, z

    def asArray(self):
        return self.x, self.y, self.z

    def distanceTo(self, o):
        return math.dist(self.asArray(), o.asArray())


class Collection(list):
    @property
    def count(self):
        return len(self)

    def item(self, i):
        return self[i]

    def add(self, x):
        self.append(x)
        return x


class Plane(NS):
    pass


class Timeline(list):
    @property
    def markerPosition(self):
        return len(self)

    def item(self, i):
        return NS(entity=self[i])

    def put(self, obj, undo=lambda: None):
        def delete():
            self.remove(obj)
            undo()
        obj.deleteMe = delete
        self.append(obj)
        return obj


class Named(NS):
    """equality by identity, so a Timeline can find the very object"""
    __eq__, __hash__ = object.__eq__, object.__hash__


def run(code, design, host, **more):
    fusion = NS(DesignTypes=NS(ParametricDesignType="param"),
                FeatureOperations=NS(NewBodyFeatureOperation="new", JoinFeatureOperation="join"),
                SweepOrientationTypes=NS(PerpendicularOrientationType="perp"),
                PointContainment=NS(PointOnPointContainment="on", PointOutsidePointContainment="out"),
                BooleanTypes=NS(DifferenceBooleanType="minus"),
                TemporaryBRepManager=NS(get=lambda: NS(
                    copy=lambda b: b.copy(), booleanOperation=lambda a, b, how: a.minus.append((b.name, how)))))
    adsk = NS(fusion=fusion, core=NS(
        Point3D=NS(create=Pt), ObjectCollection=NS(create=Collection),
        ValueInput=NS(createByReal=lambda v: v),
        Plane=NS(cast=lambda g: g if isinstance(g, Plane) else None)))
    out, err = io.StringIO(), None
    with contextlib.redirect_stdout(out):
        try:
            exec(compile(code, "<gen>", "exec"), dict(
                more, adsk=adsk, _require_design=lambda: design,
                find_component=lambda cn: host, volume_of=lambda b: b.size))
        except Exception as e:
            err = e
    return out.getvalue(), err


def gen(srv, captured, tool, *a, **kw):
    captured.clear()
    res = getattr(srv, tool)(*a, **kw)
    return captured[0] if captured else res


def sketches(tl, curves, profiles=1):
    def new(plane):
        ends, arcs = [], []     # the outline's corners: line ends, or arc ends if rounded

        def draw(kind, ret=lambda *a: NS()):
            return lambda *a: curves.append((kind, a)) or ret(*a)
        def side(a, b):
            a, b = getattr(a, "geometry", a), getattr(b, "geometry", b)
            ends.append(a)
            return draw("line", line)(a, b)

        def corner(a, p, b, q, r):
            u, v = Pt(p.x - 0.05, p.y), Pt(p.x, p.y + 0.05)
            arcs.extend((u, v))
            return draw("corner", lambda *_: NS(startSketchPoint=NS(geometry=u),
                                                endSketchPoint=NS(geometry=v)))(a, p, b, q, r)
        line = lambda a, b: NS(length=a.distanceTo(b), a=a, b=b, startSketchPoint=NS(geometry=a),  # noqa: E731
                               endSketchPoint=NS(geometry=b))
        spline = lambda pts: Spline(pts)                                                        # noqa: E731
        return tl.put(Named(
            plane=plane, modelToSketchSpace=lambda p: Pt(*plane.flat(p)),
            sketchToModelSpace=lambda p: Pt(*plane.back(p)),
            profiles=NS(count=profiles, item=lambda i: NS(ring=[Pt(*plane.back(p)) for p in arcs or ends])),
            sketchPoints=NS(add=lambda p: "point"),
            sketchCurves=NS(
                sketchLines=NS(addByTwoPoints=side),
                sketchFittedSplines=NS(add=draw("spline", spline)),
                sketchArcs=NS(addByCenterStartSweep=draw("arc"), addFillet=corner),
                sketchEllipses=NS(add=draw("ellipse")),
                sketchCircles=NS(addByCenterRadius=draw("circle")))))
    return NS(add=new)


class Spline:
    """Bends with radius `bend` mm everywhere; as long as its polygon."""
    bend = 40.0

    def __init__(self, pts):
        self.pts, self.isClosed = list(pts), False
        self.length = sum(p.distanceTo(q) for p, q in zip(pts, pts[1:]))
        self.worldGeometry = NS(evaluator=self)

    def getParameterExtents(self):
        return True, 0.0, 1.0

    def getCurvature(self, t):
        return True, None, 10.0 / self.bend

    def getLengthAtParameter(self, a, b):
        return True, (b - a) * self.length

    def getPointAtParameter(self, t):
        return True, self.pts[int(t * (len(self.pts) - 1))]


# ---------------------------------------------------------------- tapered_tube

class Angle:
    def __init__(self, value, keeps_text):
        self._v, self.keeps_text = self.rounded(value), keeps_text

    @staticmethod
    def rounded(v):
        return math.radians(round(math.degrees(v), 1))

    @property
    def value(self):
        return self._v

    @value.setter
    def value(self, v):
        self._v = self.rounded(v)

    @property
    def expression(self):
        return "%s deg" % math.degrees(self._v)

    @expression.setter
    def expression(self, text):
        if not self.keeps_text:
            raise RuntimeError("3 : the feature would fail")
        self._v = math.radians(float(text.replace(" deg", "")))


def tube_host(fails=None, keeps_text=True):
    tl, curves = Timeline(), []
    tl.put(Named(name="the user's own feature"))

    class XY:                       # sketch space = model space, seen from above
        flat = staticmethod(lambda p: p.asArray())
    made = []

    def sweep(inp):
        if fails:
            raise RuntimeError(fails)
        r0 = [c for c in curves if c[0] in ("circle", "arc")][0][1]
        r0 = r0[1] if isinstance(r0[1], float) else r0[0].distanceTo(r0[1])
        path = inp.path
        ends = (path.a, path.b) if hasattr(path, "a") else (path.pts[0], path.pts[-1])

        class Body:
            size, isSolid, name = 1.0, True, "Body1"

            @property
            def faces(self):
                r1 = r0 + path.length * math.tan(f.taperAngle.value)
                return [NS(geometry=Plane(), centroid=p, area=math.pi * r * r)
                        for p, r in zip(ends, (r0, r1))] + [NS(geometry=NS())]
        f = Named(name="", healthState=0, errorOrWarningMessage="", bodies=Collection([Body()]),
                  taperAngle=Angle(getattr(inp, "taperAngle", 0.0), keeps_text))
        made.append(f)
        return tl.put(f)
    planes = NS(createInput=lambda: NS(setByDistanceOnPath=lambda c, d: None),
                add=lambda i: tl.put(Named(flat=XY.flat, name="")))
    host = NS(sketches=sketches(tl, curves), xYConstructionPlane=XY, constructionPlanes=planes,
              features=NS(createPath=lambda c, chain: c, sweepFeatures=NS(
                  createInput=lambda prof, path, op: NS(path=path), add=sweep)))
    return NS(designType="param", timeline=tl), host, curves, made


CURVE = "[[0,0,0],[20,10,30],[50,0,60],[90,-20,70]]"


def test_a_tapered_tube_ends_at_the_radius_asked_for(srv, captured):
    """Fusion rounds the angle to 0.1 degree: a 10 to 5 mm tube ended at 5.06."""
    design, host, curves, made = tube_host()
    out, err = run(gen(srv, captured, "tapered_tube", CURVE, 10, 5, "Limb"), design, host)
    assert err is None and "end radii measured: 10.000 and 5.000 mm" in out and "***" not in out
    assert made[0].name == made[0].bodies[0].name == "Limb"
    assert "tightest bend: radius 40.0 mm" in out


def test_a_taper_that_stays_rounded_is_reported(srv, captured):
    design, host, _, _ = tube_host(keeps_text=False)
    out, err = run(gen(srv, captured, "tapered_tube", CURVE, 10, 5), design, host)
    assert err is None and "WARNING: end radii are 10.000 and" in out
    assert "asked for 10.000 and 5.000" in out


def test_points_in_a_line_are_swept_along_a_line(srv, captured):
    """A spline through them can be refused: ASM_DR_ANGLE_OR."""
    for pts, kind in (("[[0,60,0],[0,60,20],[0,60,45]]", "line"), ("[[0,0,0],[9,9,9]]", "line"),
                      (CURVE, "spline"), ("[[0,0,0],[0,0,30],[0,0.1,60]]", "spline")):
        design, host, curves, _ = tube_host()
        out, err = run(gen(srv, captured, "tapered_tube", pts, 6), design, host)
        assert err is None and curves[0][0] == kind and "ERROR" not in out, pts


def test_the_seam_starts_on_the_side_asked_for(srv, captured):
    design, host, curves, _ = tube_host()
    run(gen(srv, captured, "tapered_tube", "[[0,0,0],[0,0,50]]", 6, seam_dir="0, 2, 1"), design, host)
    arcs = [a for k, a in curves if k == "arc"]
    assert len(arcs) == 2 and [round(v, 6) for v in arcs[0][1].asArray()] == [0, 0.6, 0]
    assert round(arcs[1][1].y, 6) == -0.6 and all(a[2] == math.pi for a in arcs)


@pytest.mark.parametrize("fails,seam,says", [
    ("3 : ASM_SELF_INTER - The body would intersect itself.", "", "Cause: the curve bends too tightly"),
    (None, "0,0,1", "seam_dir points along the tube")])
def test_a_tube_that_fails_leaves_nothing_behind(srv, captured, monkeypatch, fails, seam, says):
    monkeypatch.setattr(Spline, "bend", 5.8)
    design, host, _, _ = tube_host(fails=fails)
    out, err = run(gen(srv, captured, "tapered_tube", CURVE, 12, 9, seam_dir=seam), design, host)
    assert err is None and out.startswith("ERROR") and says in out and "Nothing was kept." in out
    assert [e.name for e in design.timeline] == ["the user's own feature"]


def test_a_design_without_a_timeline_is_refused(srv, captured):
    design, host, _, _ = tube_host()
    design.designType = "direct"
    _, err = run(gen(srv, captured, "tapered_tube", CURVE, 6), design, host)
    assert "Capture Design History" in str(err) and len(design.timeline) == 1


@pytest.mark.parametrize("kw", [
    dict(points_json="[[0,0,0]]"), dict(points_json="{}"), dict(points_json="[[0,0],[1,1]]"),
    dict(points_json="[[0,0,0],[0,0,NaN]]"), dict(points_json="[[0,0,0],[0,0,true]]"),
    dict(points_json="[[0,0,0],[5,0,0],[5,0,0]]"), dict(start_radius_mm=0),
    dict(end_radius_mm=0), dict(end_radius_mm=float("nan")), dict(seam_dir="up"),
    dict(seam_dir="0,0,0")])
def test_bad_tube_arguments_never_reach_fusion(srv, captured, kw):
    args = dict(points_json=CURVE, start_radius_mm=6)
    args.update(kw)
    captured.clear()
    assert srv.tapered_tube(**args).startswith("ERROR") and captured == []


# ---------------------------------------------------------------- loft_sections

class Edge:
    """a side edge of a loft: straight from point to point"""
    def __init__(self, pts):
        self.pts, self.evaluator = pts, self

    def getEndPoints(self):
        return True, self.pts[0], self.pts[-1]

    def getParameterExtents(self):
        return True, 0.0, len(self.pts) - 1.0

    def getPointAtParameter(self, t):
        i = min(int(t), len(self.pts) - 2)
        a, b = self.pts[i].asArray(), self.pts[i + 1].asArray()
        return True, Pt(*(p + (q - p) * (t - i) for p, q in zip(a, b)))


def loft_edges(sections, shift):
    """What Fusion makes of neighbouring outlines with equally many corners. With
    a shift, every corner runs to a neighbour of the one it belongs to."""
    rings = [getattr(s.ent, "ring", []) for s in sections]
    n = len(rings[0])
    if shift is None or not n:
        return []
    run = [r for r in rings if len(r) == n]
    up = [Edge([r[(k + shift * j) % n] for j, r in enumerate(run)]) for k in range(n)]
    return up + [Edge([r[k], r[k - 1]]) for r in (run[0], run[-1]) for k in range(n)]


def loft_host(profiles=1, extent=None, shift=0):
    tl, curves = Timeline(), []
    tl.put(Named(name="the user's own feature"))
    planes = {                      # as measured: model (x,y,z) -> sketch (u,v,height)
        "xYConstructionPlane": lambda p, o: (p.x, p.y, p.z - o),
        "xZConstructionPlane": lambda p, o: (p.x, -p.z, p.y - o),
        "yZConstructionPlane": lambda p, o: (-p.z, p.y, p.x - o)}
    back = {"xYConstructionPlane": lambda q, o: (q.x, q.y, o),
            "xZConstructionPlane": lambda q, o: (q.x, o, -q.y),
            "yZConstructionPlane": lambda q, o: (o, q.y, -q.x)}
    host = NS(**{n: NS(fn=f, back=back[n]) for n, f in planes.items()})
    made = []

    def plane(i):
        return tl.put(Named(flat=lambda p: i.base.fn(p, i.offset),
                            back=lambda q: i.base.back(q, i.offset), name="", base=i.base, offset=i.offset))

    def add(inp):
        lo, hi = extent or (0, 3)
        body = NS(name="", size=5.0, isSolid=True, edges=loft_edges(inp.loftSections, shift),
                  boundingBox=NS(minPoint=Pt(-1, -1, lo), maxPoint=Pt(1, 1, hi)))
        made.append(inp)
        return tl.put(Named(name="", healthState=0, errorOrWarningMessage="", bodies=Collection([body])))

    def section(ent):
        s = NS(ent=ent, tangent=None)
        s.setPointTangentEndCondition = lambda w: setattr(s, "tangent", w)
        return s

    class Sections(list):
        def add(self, ent):
            self.append(section(ent))
            return self[-1]
    host.constructionPlanes = NS(add=plane, createInput=lambda: Offset())
    host.sketches = sketches(tl, curves, profiles)
    host.features = NS(loftFeatures=NS(createInput=lambda op: NS(loftSections=Sections()), add=add))
    return NS(designType="param", timeline=tl), host, curves, made


class Offset(NS):
    def setByOffset(self, base, offset):
        self.base, self.offset = base, offset


def test_no_sketch_is_left_with_its_recalculation_switched_off(srv, captured):
    env = loft_host()
    loft(srv, captured, [circle(0), {"at": [0, 0, 30], "shape": "rect", "w": 9, "h": 9}], env)
    assert [e.isComputeDeferred for e in env[0].timeline if hasattr(e, "isComputeDeferred")] == [False]


def loft(srv, captured, secs, design_host=None, **kw):
    code = gen(srv, captured, "loft_sections", json.dumps(secs), **kw)
    if not captured:
        return code, None, None
    design, host, curves, made = design_host or loft_host()
    out, err = run(code, design, host)
    assert err is None, err
    return out, curves, made


def circle(z, r=10, **kw):
    return dict({"at": [0, 0, z], "shape": "circle", "r": r}, **kw)


def test_a_loft_is_built_from_its_sections_in_order(srv, captured):
    out, curves, made = loft(srv, captured, [
        circle(0), {"at": [0, 0, 15], "shape": "rect", "w": 20, "h": 10, "corner": 2}, circle(30, 5)])
    assert "through 3 sections" in out and "***" not in out
    assert [k for k, _ in curves] == ["circle"] + ["line"] * 4 + ["corner"] * 4 + ["circle"]
    assert len(made[0].loftSections) == 3 and made[0].isSolid is True


@pytest.mark.parametrize("axis,corner", [("z", (1.5, 1.0, 1.0)), ("x", (1.0, 1.5, 1.0)),
                                         ("y", (1.5, 1.0, 1.0))])
def test_width_and_height_run_along_the_axes_promised(srv, captured, axis, corner):
    """w along X and h along Y; about axis x: Y and Z; about axis y: X and Z."""
    up = "xyz".index(axis)
    secs = [{"at": [10, 10, 10], "shape": "ellipse", "w": 10, "h": 4}, circle(0)]
    secs[1]["at"] = [10, 10, 10]
    secs[1]["at"][up] = 40
    captured.clear()
    srv.loft_sections(json.dumps(secs), axis=axis)
    world = eval([ln for ln in captured[0].splitlines() if ln.startswith("SECS")][0][7:])
    assert world[0][2][0] == pytest.approx(tuple(10 * c for c in corner))
    design, host, curves, _ = loft_host(extent=(1, 4))
    _, err = run(captured[0], design, host)     # raises if a section misses its plane
    assert err is None
    c, major, minor = [a for k, a in curves if k == "ellipse"][0]
    assert c.distanceTo(major) == pytest.approx(0.5) and c.distanceTo(minor) == pytest.approx(0.2)


def test_a_fluted_ring_runs_from_crest_to_trough(srv):
    kind, pts, _, twist = srv._loft_outline(
        {"shape": "fluted", "r": 30, "flutes": 8, "depth": 5, "rot": 10})
    radii = [math.hypot(*p) for p in pts]
    assert kind == "smooth" and twist == ("8 flutes", 11.25) and len(pts) == 64
    assert max(radii) == pytest.approx(30) and min(radii) == pytest.approx(25)
    assert math.degrees(math.atan2(pts[0][1], pts[0][0])) == pytest.approx(10)


def test_sections_out_of_order_are_refused(srv, captured):
    """Fusion built them, cut short at the second one, and called it healthy."""
    for zs in ((0, 40, 20), (0, 0, 20), (10, 0, 5)):
        out, *_ = loft(srv, captured, [circle(z) for z in zs])
        assert out.startswith("ERROR: sections must be in order") and captured == []
    out, *_ = loft(srv, captured, [circle(30), circle(0)])          # downwards is fine
    assert "through 2 sections" in out


@pytest.mark.parametrize("shape,limit", [
    ({"shape": "fluted", "r": 30, "flutes": 8, "depth": 5}, 11.25),
    ({"shape": "ellipse", "w": 20, "h": 10}, 45), ({"shape": "rect", "w": 20, "h": 20}, 33.75),
    ({"shape": "rect", "w": 20, "h": 10, "corner": 2}, 33.75),
    ({"shape": "polygon", "points": [[9, 0], [-5, 7], [-5, -7]]}, 45),
    ({"shape": "smooth", "points": [[9, 0], [0, 5], [-5, 0], [0, -5]]}, 30)])
def test_a_twist_step_fusion_gets_wrong_is_refused(srv, captured, shape, limit):
    """8 flutes turned 30 degrees a step came out turned 15 the other way; at a
    third of their repeat they lost a quarter of their depth."""
    def two(rot):
        return [dict(shape, at=[0, 0, 0]), dict(shape, at=[0, 0, 30], rot=rot)]
    for sign in (1, -1):
        out, *_ = loft(srv, captured, two(sign * (limit + 0.1)))
        assert out.startswith("ERROR") and "put 1 more section(s)" in out and captured == []
        out, *_ = loft(srv, captured, two(sign * limit))
        assert "ERROR" not in out
    assert "put 2 more section(s)" in loft(srv, captured, two(limit * 2.5))[0]


def test_corners_are_kept_apart_only_while_they_twist(srv, captured):
    """Merged, a rounded 40 x 20 rectangle was misshapen from 22 degrees on."""
    def corners(z, **kw):
        return dict({"shape": "rect", "w": 20, "h": 10, "corner": 2, "at": [0, 0, z], "rot": z}, **kw)
    for secs, want in (([corners(0), corners(20)], False), ([corners(0), corners(20, rot=0)], None),
                       ([corners(0), circle(30)], None),
                       ([dict(circle(r), shape="ellipse", w=9, h=5, rot=r) for r in (0, 30)], None)):
        for s in secs:
            if s["shape"] == "ellipse":
                del s["r"]
        out, _, made = loft(srv, captured, secs)
        assert "ERROR" not in out and getattr(made[0], "isTangentEdgesMerged", None) is want


@pytest.mark.parametrize("axis", "xyz")
@pytest.mark.parametrize("shift,corner", [(1, 0), (1, 2), (-1, 2), (None, 2)])
def test_corners_matched_to_a_neighbour_are_noticed(srv, captured, axis, shift, corner):
    """Seen live, and called healthy: a 30 x 30 square with 10 mm corners at 33.75
    degrees. shift None is a loft without side edges, which proves nothing."""
    up = "xyz".index(axis)

    def sec(i):
        at = [5, 5, 5]
        at[up] = 10 * i
        return {"shape": "rect", "w": 20, "h": 14, "corner": corner, "at": at, "rot": max(0, i - 1) * 20}
    secs = [sec(i) for i in range(4)]
    env = loft_host(shift=shift)
    out, *_ = loft(srv, captured, secs, env, axis=axis)
    assert out.startswith("ERROR") and "corners of sections 1 and 2 wrongly" in out
    assert "half way between them" in out and "Nothing was kept." in out
    assert [e.name for e in env[0].timeline] == ["the user's own feature"]
    out, *_ = loft(srv, captured, secs, axis=axis)
    assert "ERROR" not in out and "through 4 sections" in out


def test_a_rounded_tip(srv, captured):
    for rounded, want in ((True, 1.0), (False, None)):
        _, _, made = loft(srv, captured, [circle(0), {"at": [0, 0, 30], "shape": "point", "round": rounded}])
        assert [s.tangent for s in made[0].loftSections] == [None, want]


def test_an_outline_that_crosses_itself_leaves_nothing_behind(srv, captured):
    env = loft_host(profiles=2)
    out, *_ = loft(srv, captured, [
        {"at": [0, 0, 0], "shape": "polygon", "points": [[-1, -1], [1, 1], [1, -1], [-1, 1]]},
        circle(9)], env)
    assert out.startswith("ERROR") and "encloses 2 areas" in out and "Nothing was kept." in out
    assert [e.name for e in env[0].timeline] == ["the user's own feature"]


def test_a_loft_that_ends_short_is_reported(srv, captured):
    out, *_ = loft(srv, captured, [circle(0), circle(30)], loft_host(extent=(0, 2)))
    assert "WARNING: the loft runs from 0.00 to 20.00 mm" in out


@pytest.mark.parametrize("secs,says", [
    ([circle(0)], "2 to 60"), ([circle(0), 5], "section 1"),
    ([circle(0), {"at": [0, 0, 9], "shape": "blob"}], "unknown shape"),
    ([circle(0), circle(9, d=4)], "does not take 'd'"),
    ([circle(0), {"at": [0, 0, 9], "shape": "circle"}], "needs 'r'"),
    ([circle(0), {"shape": "circle", "r": 3}], "needs 'at'"),
    ([circle(0), circle(9, -2)], "at least"),
    ([circle(0), {"at": [0, 0, 5], "shape": "point"}, circle(9)], "first or last"),
    ([{"at": [0, 0, z], "shape": "point"} for z in (0, 5)], "must be an outline"),
    ([circle(0), {"at": [0, 0, 9], "shape": "rect", "w": 9, "h": 6, "corner": 3}], "corner"),
    ([circle(0), {"at": [0, 0, 9], "shape": "fluted", "r": 9, "flutes": 2, "depth": 1}], "flutes"),
    ([circle(0), {"at": [0, 0, 9], "shape": "smooth", "points": [[0, 0], [1, 1]]}], "3 to 400")])
def test_bad_sections_never_reach_fusion(srv, captured, secs, says):
    captured.clear()
    out = srv.loft_sections(json.dumps(secs))
    assert out.startswith("ERROR") and says in out and captured == []


# ---------------------------------------------------------------- join_smooth

_ids = itertools.count(1)


class Joint:
    """One closed joint: edges = [(body a, body b, length mm)], sharing vertices.
    fits(r) -> list of small faces it swallows, or raises like Fusion."""

    def __init__(self, at, edges, fits, gap=90.0, flat=False):
        self.at, self.edges, self.fits, self.gap, self.flat = Pt(*at), edges, fits, gap, flat


class Model:
    """Three solids that become one. Faces know which body they came from only
    through the pre-join copies, as in Fusion."""

    def __init__(self, joints, apart=0, names=("Trunk", "Limb", "Twig"), outside=(), kept=True):
        """outside: what is left of Limb outside of the others, [(middle, mm^3), ...];
        kept: it is still there when the joints are rounded"""
        self.outside, self.kept = outside, kept
        self.joints, self.tried, self.apart = joints, [], apart
        self.tl, self.small = Timeline(), {"cap%d" % i: NS(isValid=True) for i in range(3)}
        self.tl.put(Named(name="the user's own feature"))
        self.bodies = Collection([self.body(n) for n in names])
        self.design = NS(designType="param", timeline=self.tl, findEntityByToken=lambda t: [self.small[t]])
        fil = NS(createInput=self.fillet_input, add=self.fillet)
        self.host = NS(name="Root", bRepBodies=self.bodies, features=NS(
            combineFeatures=NS(createInput=lambda t, c: NS(target=t, tools=list(c)), add=self.join),
            filletFeatures=fil))

    def body(self, name):
        model = self

        class Body:
            size, isSolid, isValid = 1.0, True, True

            def pointContainment(self, p):
                return "on" if model.kept and "Limb" in p.origin else "out"

            def copy(self):
                c = NS(name=name, size=1.0, minus=[], pointContainment=lambda p: "on" if name in p.origin else "out",
                       boundingBox=NS(minPoint=Pt(-99, -99, -99), maxPoint=Pt(99, 99, 99)))
                c.copy = lambda: NS(**dict(c.__dict__, minus=[], lumps=Collection([NS(
                    size=v / 1000, boundingBox=NS(minPoint=Pt(*[q - 0.05 for q in at]), maxPoint=Pt(*[q + 0.05 for q in at])),
                    faces=[NS(area=1, pointOnFace=on("Trunk")), NS(area=0.5, pointOnFace=on(name))])
                    for at, v in (model.outside if name == "Limb" else ())])))
                return c

            edges = property(lambda self: model.cache)

            @property
            def faces(self):        # read before the edges: both get the same ids
                caps = [NS(tempId=next(_ids), pointOnFace=on("Trunk"), area=0.02, entityToken=t)
                        for t in model.small]
                return Collection(caps + [f for e in self._edges() for f in e.faces])

            def _edges(self):
                model.cache = [e for j in model.joints for e in model.edges_of(j)]
                return model.cache
        b = Body()
        b.name = name
        return b

    @staticmethod
    def edges_of(j):
        v = [NS(tempId=next(_ids)) for _ in j.edges]
        out = []
        for i, (a, b, length) in enumerate(j.edges):
            n = math.radians(180 - j.gap)

            def side(origin, normal):
                return NS(tempId=next(_ids), pointOnFace=on(origin), area=9.0, entityToken="big",
                          geometry=Plane() if j.flat else NS(),
                          evaluator=NS(getNormalAtPoint=lambda p, normal=normal: (True, normal)))
            out.append(NS(length=length / 10, faces=Collection([side(a, Pt(1, 0)), side(b, Pt(math.cos(n), math.sin(n)))]),
                          startVertex=v[i], endVertex=v[(i + 1) % len(v)], joint=j, pair=(a, b),
                          evaluator=NS(getParameterExtents=lambda: (True, 0.0, 1.0),
                                       getPointAtParameter=lambda t, j=j: (True, j.at))))
        return out

    def join(self, inp):
        gone = inp.tools[self.apart:]
        for b in gone:
            self.bodies.remove(b)
        return self.tl.put(Named(name=""), lambda: self.bodies.extend(gone))

    def fillet_input(self):
        i = NS()
        i.addConstantRadiusEdgeSet = lambda edges, r, chain: i.__dict__.update(edges=edges, r=round(r * 10, 3))
        return i

    def fillet(self, inp):
        j = inp.edges[0].joint
        pairs = sorted(set("+".join(e.pair) for e in inp.edges))
        assert all(e.joint is j for e in inp.edges), "two joints in one fillet"
        self.tried.append((tuple(pairs), inp.r))
        eaten = j.fits(inp.r, pairs) or []
        for t in eaten:
            self.small[t].isValid = False
        before, self.joints = self.joints, [x for x in self.joints if x is not j]
        rest = [e for e in j.edges if "+".join(e[:2]) not in pairs]
        if rest:
            self.joints = self.joints + [Joint(j.at.asArray(), rest, j.fits, j.gap, j.flat)]

        def undo():
            self.joints = before
            for t in eaten:
                self.small[t].isValid = True
        return self.tl.put(Named(name="", healthState=0, errorOrWarningMessage=""), undo)


def on(origin):
    p = Pt(0, 0, 0)
    p.origin = origin
    return p


def up_to(limit):
    def fits(r, pairs):
        if r > limit:
            raise RuntimeError("3 : Fillet1 / Compute Failed\n// ASM_BL_UNFIN_SHEET - "
                               "The fillet/chamfer could not be created at the requested size.")
    return fits


def smooth(srv, captured, model, *a, **kw):
    out, err = run(gen(srv, captured, "join_smooth", *a, **kw), model.design, model.host)
    assert err is None, err
    return out


LIMB, TWIG = [("Trunk", "Limb", 40.0)], [("Limb", "Twig", 20.0)]


def test_every_joint_gets_the_largest_radius_it_takes(srv, captured):
    m = Model([Joint((0, 0, 1), LIMB, up_to(99)), Joint((0, 0, 5), TWIG, up_to(3.5))])
    out = smooth(srv, captured, m, "Trunk", "Limb, Twig", 6, 2)
    assert "Limb + Trunk: 6 mm fillet near (0.0, 0.0, 10.0)" in out
    assert "Limb + Twig: 3.375 mm fillet near (0.0, 0.0, 50.0)" in out and "6 did not fit" in out
    assert "rounded 2 joint(s), 0 left as they are" in out and "***" not in out
    assert [b.name for b in m.bodies] == ["Trunk"]
    # failed tries are taken back: only the join and two fillets remain
    assert [f.name for f in m.tl][1:] == ["Join_Trunk", "Round_Trunk_1", "Round_Trunk_2"]


def test_two_joints_between_the_same_bodies_are_rounded_separately(srv, captured):
    """A rod through a plate: one side can fail without costing the other."""
    m = Model([Joint((0, 0, 0), LIMB, up_to(99), flat=True), Joint((0, 0, 1), LIMB, up_to(0), flat=True)])
    out = smooth(srv, captured, m, "Trunk", "Limb,Twig", 4, 1)
    assert out.count("4 mm fillet near") == 1 and out.count("NOT ROUNDED") == 1
    assert "rounded 1 joint(s), 1 left as they are" in out


def test_a_joint_that_takes_nothing_says_why(srv, captured):
    m = Model([Joint((0, 0, 1), [("Trunk", "Limb", 30.0), ("Trunk", "Limb", 1.9)], up_to(0), gap=34)])
    out = smooth(srv, captured, m, "Trunk", "Limb,Twig", 6, 2)
    assert "*** Limb + Trunk: NOT ROUNDED" in out and "Last reason: ASM_BL_UNFIN_SHEET ***" in out
    assert "only 34 degrees" in out and "2 edges, the shortest 1.90 mm" in out
    assert [r for _, r in m.tried] == [6, 4.5, 3.375, 2.531, 2]
    assert srv.explain_fillet_error(out).startswith("ASM_BL_UNFIN_SHEET")


def test_curved_joints_come_before_landings_on_a_flat_face(srv, captured):
    m = Model([Joint((0, 0, 0), LIMB, up_to(99), flat=True), Joint((0, 0, 5), TWIG, up_to(99))])
    smooth(srv, captured, m, "Trunk", "Limb,Twig", 4)
    assert [p for p, _ in m.tried] == [("Limb+Twig",), ("Trunk+Limb",)]


def test_a_radius_that_swallows_a_face_is_the_last_resort(srv, captured):
    m = Model([Joint((0, 0, 1), LIMB, lambda r, p: ["cap0"] if r > 3 else None)])
    out = smooth(srv, captured, m, "Trunk", "Limb,Twig", 4, 2)
    assert "3 mm fillet" in out and "absorbed" not in out          # a clean one exists
    m = Model([Joint((0, 0, 1), LIMB, lambda r, p: ["cap0", "cap1"])])
    out = smooth(srv, captured, m, "Trunk", "Limb,Twig", 4, 2)
    assert "Limb + Trunk: 4 mm fillet" in out and "it absorbed a face of 2 mm^2" in out


def test_three_bodies_meeting_are_tried_pair_by_pair(srv, captured):
    ring = [("Trunk", "Limb", 20.0), ("Limb", "Twig", 20.0), ("Trunk", "Twig", 20.0)]

    def fits(r, pairs):
        if len(pairs) > 1 or pairs == ["Trunk+Twig"]:
            raise RuntimeError("ASM_BL_NO_VTX_GEOM")
    m = Model([Joint((0, 0, 1), ring, fits)])
    out = smooth(srv, captured, m, "Trunk", "Limb,Twig", 3, 3)
    assert out.count("3 mm fillet") == 2 and "rounded 2 joint(s), 1 left as they are" in out
    assert out.count("NOT ROUNDED") == 1 and "*** Trunk + Twig: NOT ROUNDED" in out


def test_bodies_that_do_not_touch_are_left_alone(srv, captured):
    """Fusion calls such a join healthy and keeps the pieces apart."""
    m = Model([], apart=1)
    out = smooth(srv, captured, m, "Trunk", "Limb,Twig", 5)
    assert out.startswith("ERROR: could not join") and "Nothing was kept." in out
    assert sorted(b.name for b in m.bodies) == ["Limb", "Trunk", "Twig"] and len(m.tl) == 1


@pytest.mark.parametrize("radius", [4, 0])
def test_an_end_that_comes_out_on_the_far_side(srv, captured, radius):
    """a stem started 4 mm deep in a 10 mm plate and came out at the back of it; all
    that was said was that a joint there could not be rounded"""
    through = [((0, 0, 9), 900.0), ((0, 0, -1), 0.5)]
    joints = lambda: [Joint((0, 0, 1), LIMB, up_to(99)), Joint((0, 0, -1), LIMB, up_to(0))]
    out = smooth(srv, captured, Model(joints(), outside=through), "Trunk", "Limb,Twig", radius, 2)
    assert "*** 'Limb' comes out on the far side of what it joins, near (0.0, 0.0, -10.0): a lump of 0.5 mm^3, " \
           "1.0 x 1.0 x 1.0 mm." in out and out.count("comes out") == 1
    assert "NOT ROUNDED" not in out
    if radius:
        # a lump that the rounding took in is none any more
        assert "***" not in smooth(srv, captured, Model(joints(), outside=through, kept=False),
                                   "Trunk", "Limb,Twig", radius, 2)
        # a joint elsewhere that takes nothing is still told
        far = [Joint((0, 0, 1), LIMB, up_to(0)), Joint((0, 0, -1), LIMB, up_to(0))]
        out = smooth(srv, captured, Model(far, outside=through), "Trunk", "Limb,Twig", 4, 2)
        assert out.count("NOT ROUNDED") == 1 and "near (0.0, 0.0, 10.0)" in out


@pytest.mark.parametrize("outside", [[((0, 0, 9), 900.0)], [((0, 0, 9), 500.0), ((0, 0, -9), 400.0)],
                                     [((0, 0, 9), 900.0), ((0, 0, -1), 0.005)]])
def test_a_rod_that_goes_on_is_no_end_that_sticks_out(srv, captured, outside):
    out = smooth(srv, captured, Model([Joint((0, 0, 1), LIMB, up_to(99))], outside=outside), "Trunk", "Limb,Twig", 4)
    assert "comes out" not in out and "***" not in out


def test_radius_zero_only_joins(srv, captured):
    m = Model([Joint((0, 0, 1), LIMB, up_to(99))])
    out = smooth(srv, captured, m, "Trunk", "Limb,Twig", 0)
    assert "joined Limb, Twig into 'Trunk'" in out and m.tried == [] and "WARNING" not in out


def test_a_name_that_does_not_exist_changes_nothing(srv, captured):
    m = Model([])
    _, err = run(gen(srv, captured, "join_smooth", "Trunk", "Limb,Leaf", 5), m.design, m.host)
    assert "no solid body is named 'Leaf'" in str(err) and "Limb, Trunk, Twig" in str(err)
    assert len(m.tl) == 1 and len(m.bodies) == 3


@pytest.mark.parametrize("kw", [
    dict(tool_bodies=""), dict(target_body=" "), dict(tool_bodies="Limb,Trunk"),
    dict(tool_bodies="Limb,Limb"), dict(radius_mm=-1), dict(min_radius_mm=0),
    dict(radius_mm=float("nan")), dict(radius_mm=float("inf")),
    dict(min_radius_mm=1e-9)])
def test_bad_join_arguments_never_reach_fusion(srv, captured, kw):
    args = dict(target_body="Trunk", tool_bodies="Limb", radius_mm=5)
    args.update(kw)
    captured.clear()
    assert srv.join_smooth(**args).startswith("ERROR") and captured == []


def test_the_new_tools_can_be_batched(srv):
    assert {"tapered_tube", "loft_sections", "join_smooth", "export_3mf"} <= srv.BATCHABLE
    for name in srv.BATCHABLE:
        assert callable(getattr(srv, name)), name
