"""Which way is up. The same call must give the same part, standing the same way, in a
design with any axis up; and in a Z-up design [right, back, up] must be x, y, z.

The sketches here map points as measured live (2707.1.38): on the XZ plane the
sketch's second axis is model -Z, on the YZ plane its first one is."""
import contextlib
import io
import itertools
import json
import re
from types import SimpleNamespace as NS

import pytest

from test_mesh_export import Solid, export_env, read_3mf, read_stl
from test_organic_tools import circle, loft_host, run as organic_run
from test_profile_tools import Fusion

AXES = {"x": (1, 0, 0), "y": (0, 1, 0), "z": (0, 0, 1),
        "-x": (-1, 0, 0), "-y": (0, -1, 0), "-z": (0, 0, -1)}
UPS = list(AXES)


def cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


class P:
    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z

    def asArray(self):
        return (self.x, self.y, self.z)


def viewport(up="z", back=None):
    """`back`: by default the one _mcp_plan takes, which is also what Fusion shows"""
    u = AXES[up]
    if back is None:
        back = cross(u, (0, 1, 0) if u[0] else (1, 0, 0))
    return NS(frontEyeDirection=P(*back), frontUpDirection=P(*u))


def frame(srv, vp=None):
    ns = {"app": NS(activeViewport=vp) if vp else NS()}
    exec(srv._UP_AXIS, ns)
    return ns


# ---------------------------------------------------------------- the frame
def test_a_frame_never_mirrors(srv):
    ns = frame(srv)
    for up in UPS:
        r, b, u = ns["_mcp_plan"](up)
        assert u == AXES[up] and cross(r, b) == u
    assert ns["_mcp_plan"]("z") == ((1, 0, 0), (0, 1, 0), (0, 0, 1))
    assert ns["_mcp_plan"]("y") == ((1, 0, 0), (0, 0, -1), (0, 1, 0))
    assert ns["_mcp_xyz"](ns["_mcp_plan"]("y"), (1, 2, 3)) == (1, 3, -2)


def test_the_sides_are_the_viewcubes(srv):
    """all 24 ways to turn it, each a little askew, as directions come from Fusion"""
    n = 0
    for b, u in itertools.product(AXES.values(), repeat=2):
        if not any(cross(b, u)):
            continue
        n += 1
        ns = frame(srv, NS(frontEyeDirection=P(*[c + 0.02 for c in b]), frontUpDirection=P(*[c - 0.01 for c in u])))
        side = {w: ns["_mcp_side"](w) for w in srv._SIDES}
        assert side["back"] == b and side["top"] == u and side["right"] == cross(b, u)
        for one, other in (("top", "bottom"), ("back", "front"), ("right", "left")):
            assert side[one] == tuple(-c for c in side[other])
    assert n == 24


@pytest.mark.parametrize("vp", [None, NS(), NS(frontEyeDirection=P(0, 1, 0), frontUpDirection=P(0, 1, 0))])
def test_without_an_answer_from_fusion_z_is_up(srv, vp):
    assert frame(srv, vp)["_mcp_sides"]() == ((1, 0, 0), (0, 1, 0), (0, 0, 1))


# ---------------------------------------------------------------- building
FLAT = {"xY": (0, lambda p: (p.x, p.y, p.z), (0, 0, 1)), "xZ": (1, lambda p: (p.x, -p.z, p.y), (0, 1, 0)),
        "yZ": (2, lambda p: (-p.z, p.y, p.x), (1, 0, 0))}


class World:
    """Records what is drawn and extruded, in model coordinates (cm)."""

    def __init__(self, body=((0, 0, 0), (1, 1, 1)), beside=False):
        self.beside = beside        # Fusion also draws beside the sketch's plane
        self.drawn, self.planes, self.solids, self.cuts = [], [], [], []
        self.body = NS(name="Body1", size=1.0, boundingBox=NS(minPoint=P(*body[0]), maxPoint=P(*body[1])))
        self.host = NS(name="Root", bRepBodies=_List([self.body]), sketches=NS(add=self.sketch),
                       features=NS(extrudeFeatures=NS(addSimple=self.grow, createInput=self.input, add=self.cut)),
                       constructionPlanes=NS(itemByName=self.named, createInput=lambda: NS(
                           setByOffset=lambda base, v: self.planes.append(NS(base=base.base, off=v))),
                           add=lambda _i: self.planes[-1]),
                       **{k + "ConstructionPlane": NS(base=k, off=0) for k in FLAT})

    def named(self, name):
        return next((p for p in self.planes if getattr(p, "name", "") == name), None)

    def sketch(self, plane):
        self.plane = plane

        def to_sketch(p):
            q = P(*FLAT[plane.base][1](p))
            assert self.beside or abs(q.z - plane.off) < 1e-9, "drawn beside its plane"
            q.model = p.asArray()
            return q
        return NS(modelToSketchSpace=to_sketch, profiles=NS(item=lambda i: "profile"), sketchCurves=NS(
            sketchLines=NS(addTwoPointRectangle=lambda a, b: self.drawn.append((a.model, b.model))),
            sketchCircles=NS(addByCenterRadius=lambda c, r: self.drawn.append((c.model, r)))))

    def span(self, dist):
        a, b = self.drawn[-1]
        if not isinstance(b, tuple):
            a, b = a, a
        b = tuple(c + dist * n for c, n in zip(b, FLAT[self.plane.base][2]))
        return tuple(map(min, a, b)), tuple(map(max, a, b))

    def grow(self, prof, dist, op):
        self.solids.append(self.span(dist))
        lo, hi = self.solids[-1]
        body = NS(name="New", boundingBox=NS(minPoint=P(*lo), maxPoint=P(*hi)))
        return NS(bodies=NS(item=lambda i: body))

    def input(self, prof, op):
        i = NS()
        i.setDistanceExtent = lambda sym, v: setattr(i, "dist", v)
        return i

    def cut(self, i):
        assert i.participantBodies == [self.body]
        self.cuts.append(self.span(i.dist))
        self.body.size -= 0.1


class _List(list):
    def item(self, i):
        return self[i]


def go(code, host, vp, **more):
    out = io.StringIO()
    fusion = NS(FeatureOperations=NS(NewBodyFeatureOperation="new", CutFeatureOperation="cut"))
    adsk = NS(fusion=fusion, core=NS(Point3D=NS(create=P), ValueInput=NS(createByReal=lambda v: v)))
    with contextlib.redirect_stdout(out):
        exec(compile(code, "<gen>", "exec"), dict({
            "adsk": adsk, "app": NS(activeViewport=vp), "_require_design": lambda: NS(rootComponent=host),
            "find_component": lambda cn: host, "volume_of": lambda b: b.size}, **more))
    return out.getvalue()


def seen(srv, up, box):
    """a model box as ((right, back, up) from, to), in mm"""
    f = frame(srv)["_mcp_plan"](up)
    ends = [[round(10 * sum(p * a for p, a in zip(q, v)), 6) + 0.0 for v in f] for q in box]
    return tuple(map(min, *ends)), tuple(map(max, *ends))


@pytest.mark.parametrize("up", UPS)
def test_a_box_and_a_cylinder_stand_on_the_ground(srv, captured, up):
    srv.create_box(60, 40, 10, 5, -7)
    srv.create_cylinder(8, 30, 20, 12)
    srv.box_in_component("Lid", 60, 40, 10)
    w = World()
    said = [go(c, w.host, viewport(up)) for c in captured]
    assert [seen(srv, up, s) for s in w.solids] == [
        ((5, -7, 0), (65, 33, 10)), ((20, 12, 0), (20, 12, 30)), ((0, 0, 0), (60, 40, 10))]
    for s in said:
        assert ("NOTE: %s is up" % up.upper() in s) == (up != "z")


def test_a_box_in_a_component_starts_at_model_coordinates(srv, captured):
    srv.box_in_component("Lid", 60, 40, 10, 1, 2, 3)
    w = World(beside=True)
    for up in "yz":
        go(captured[0], w.host, viewport(up))
    assert [pytest.approx(v) for v in w.solids[0]] == [(0.1, 0.2, -3.7), (6.1, 1.2, 0.3)]
    assert [pytest.approx(v) for v in w.solids[1]] == [(0.1, 0.2, 0.3), (6.1, 4.2, 1.3)]


@pytest.mark.parametrize("up", UPS)
@pytest.mark.parametrize("tool,args", [("drill_hole", (3, 20, 10, 5)), ("tapped_hole", ("M3", 20, 10, 5))])
def test_holes_go_down_from_the_top_of_the_body(srv, captured, up, tool, args):
    getattr(srv, tool)(*args)
    w = World(((-1, -2, -3), (4, 5, 6)))
    top = dict(x=40, y=50, z=60)[up] if len(up) == 1 else dict(x=10, y=20, z=30)[up[1]]
    out = go(captured[0], w.host, viewport(up))
    assert seen(srv, up, w.cuts[0]) == ((20, 10, top - 5), (20, 10, top))
    sign = -1 if up[0] == "-" else 1
    assert "(%s=%.2f mm)" % (up[-1], sign * top) in out
    assert w.planes[0].name == "mcp_hole_plane_%s%dmm" % (up[-1], sign * top)
    go(captured[0], w.host, viewport(up))
    assert len(w.planes) == 1, "the second hole at that height takes the same plane"


CENTRES = [P(*c) for c in ((.5, .5, 0), (.5, .5, 1), (0, .5, .5), (1, .5, .5), (.5, 0, .5), (.5, 1, .5))]


@pytest.mark.parametrize("up,back,want", [
    ("z", None, dict(top=(0, 0, 1), front=(0, -1, 0), right=(1, 0, 0))),
    ("y", None, dict(top=(0, 1, 0), front=(0, 0, 1), right=(1, 0, 0))),
    ("z", (1, 0, 0), dict(top=(0, 0, 1), front=(-1, 0, 0), right=(0, -1, 0)))])
def test_faces_named_by_side(srv, captured, up, back, want):
    faces = [NS(centroid=c, area=1.0) for c in CENTRES]
    body = NS(faces=faces, size=1.0)
    host = NS(bRepBodies=_List([body]))
    for word, d in want.items():
        for name, way in ((word, d), (dict(top="bottom", front="back", right="left")[word], tuple(-c for c in d))):
            captured.clear()
            srv.sketch_on_face(which=name)
            m = re.search(r"\((.*?)\)cm", go(captured[0], host, viewport(up, back)))
            assert [float(v) for v in m.group(1).split(",")] == [0.5 + 0.5 * c for c in way]
    captured.clear()
    srv.measure_distance("top", "bottom")
    assert "= 10.000 mm" in go(captured[0], host, viewport(up, back))
    assert srv.sketch_on_face(which="upper").startswith("ERROR") and srv.measure_distance("top", "x").startswith("ERROR")


@pytest.mark.parametrize("up", UPS)
def test_edges_and_the_open_side_follow_up(srv, captured, up):
    """a cube: 4 upright edges, 4 around the top - the ones at the side that is up"""
    corners = list(itertools.product((0, 1), repeat=3))
    edges = [NS(startVertex=NS(geometry=P(*a)), endVertex=NS(geometry=P(*b)), length=1.0, a=a, b=b)
             for a, b in itertools.combinations(corners, 2) if sum(p != q for p, q in zip(a, b)) == 1]
    body = NS(edges=edges, faces=[NS(centroid=c, area=1.0) for c in CENTRES], size=1.0,
              boundingBox=NS(minPoint=P(0, 0, 0), maxPoint=P(1, 1, 1)))
    got = []

    class Coll(list):
        count = property(len)
        add = list.append
    inp = NS(addConstantRadiusEdgeSet=lambda e, r, chain: got.append(e))
    host = NS(bRepBodies=_List([body]), features=NS(
        filletFeatures=NS(createInput=lambda: inp, add=lambda i: None),
        shellFeatures=NS(createInput=lambda f: got.append(f) or NS(), add=lambda i: None)))
    axis, high = "xyz".index(up[-1]), int(up[0] != "-")
    adsk = NS(core=NS(ObjectCollection=NS(create=Coll), ValueInput=NS(createByReal=lambda v: v)))
    srv.fillet_edges(2, 0, "vertical")
    srv.fillet_edges(2, 0, "top")
    srv.shell_body(2)
    for c in captured:
        go(c, host, viewport(up), adsk=adsk)
    assert len(got[0]) == 4 and all(e.a[axis] != e.b[axis] for e in got[0])
    assert len(got[1]) == 4 and all(e.a[axis] == e.b[axis] == high for e in got[1])
    assert [f.centroid.asArray()[axis] for f in got[2]] == [high]


# ---------------------------------------------------------------- outlines and lofts
def extruded(srv, captured, up, **kw):
    captured.clear()
    srv.extrude_profile("[[0,0],[40,0],[40,10],[0,30]]", **kw)
    f = Fusion()
    return f, f.run(captured[0], app=NS(activeViewport=viewport(up)))


@pytest.mark.parametrize("up", UPS)
def test_an_outline_lies_on_the_ground_and_grows_up(srv, captured, up):
    f, _out = extruded(srv, captured, up, distance=8, offset=5)
    sign = -1 if up[0] == "-" else 1
    assert f.sketch.plane == {"x": "yZ", "y": "xZ", "z": "xY"}[up[-1]]
    assert f.ein.extent == ("one", sign * 0.8) and f.ein.startExtent == sign * 0.5
    # not mirrored: seen from above it still runs counter-clockwise
    pts = [c.pts[0] for c in f.drawn if c.kind == "line"]
    area = sum(p.x * q.y - q.x * p.y for p, q in zip(pts, pts[1:] + pts[:1])) / 2
    assert area * 100 == pytest.approx(sign * 800)      # seen against the plane's normal: clockwise
    f, _out = extruded(srv, captured, up, distance="wall * 4")
    assert f.ein.extent == ("one", "wall * 4" if sign > 0 else "-(wall * 4)")
    f, _out = extruded(srv, captured, up, distance="wall * 4", symmetric=True)
    assert f.ein.extent[1] == "wall * 4"


def test_a_model_plane_stays_a_model_plane(srv, captured):
    for up, plane in itertools.product(UPS, ("xy", "xz", "yz")):
        f, _out = extruded(srv, captured, up, distance=8, offset=5, plane=plane)
        assert f.sketch.plane == plane[0] + plane[1].upper()
        assert f.ein.extent == ("one", 0.8) and f.ein.startExtent == 0.5


@pytest.mark.parametrize("up", UPS)
def test_a_loft_stands(srv, captured, up):
    srv.loft_sections(json.dumps([circle(0, 20), {"at": [3, 4, 30], "shape": "rect", "w": 9, "h": 5}]))
    srv.loft_sections(json.dumps([circle(0, 20), circle(30)]), axis="z")
    for code, axis in zip(captured, (up, "z")):
        design, host, curves, _made = loft_host()
        out, err = organic_run(code, design, host, app=NS(activeViewport=viewport(up)))
        assert err is None, err
        plane = {"x": "yZ", "y": "xZ", "z": "xY"}[axis[-1]] + "ConstructionPlane"
        offs = [e for e in design.timeline if hasattr(e, "base")]
        assert offs and all(e.base is getattr(host, plane) for e in offs)
        assert max((abs(e.offset) for e in offs)) == pytest.approx(3)
        assert "through 2 sections" in out


# ---------------------------------------------------------------- files for the slicer
def extents(points):
    return [(round(min(c), 3), round(max(c), 3)) for c in zip(*points)]


@pytest.mark.parametrize("up,want", [
    ("z", [(0, 10), (0, 20), (0, 30)]), ("y", [(0, 10), (-30, 0), (0, 20)]), ("x", [(0, 20), (0, 30), (0, 10)]),
    ("-z", [(0, 10), (-20, 0), (-30, 0)])])
def test_parts_stand_in_the_file_as_in_the_design(srv, captured, tmp_path, up, want):
    brick = Solid("Brick", faces=[[(x, 2 * y, 3 * z) for x, y, z in f] for f in Solid("c").faces])
    ns = dict(export_env([brick], []), app=NS(activeViewport=viewport(up)))
    p = str(tmp_path / "a.stl")
    for kw, box, says in (({}, want, up != "z"), ({"up": "z"}, [(0, 10), (0, 20), (0, 30)], False)):
        captured.clear()
        srv.export_stl(p, **kw)
        out = go(captured[0], None, None, **ns)
        tris = read_stl(p)
        assert extents([q for t in tris for q in t]) == box and ("standing:" in out) == says
        assert sum(a[0] * cross(b, c)[0] + a[1] * cross(b, c)[1] + a[2] * cross(b, c)[2]
                   for a, b, c in tris) / 6 == pytest.approx(6000), "mirrored parts have a negative volume"
    p = str(tmp_path / "a.3mf")
    captured.clear()
    srv.export_3mf(p)
    go(captured[0], None, None, **ns)
    assert extents(read_3mf(p)["Brick"][0]) == want
    assert srv.export_stl(p, up="up").startswith("ERROR") and srv.export_3mf(p, up="w").startswith("ERROR")


def test_bodies_that_share_a_name_say_where_they_are_from(srv, captured, tmp_path):
    def occ(name, body):
        return NS(isVisible=True, name=name, component=NS(bRepBodies=[body], meshBodies=[]), transform2=NS(
            asArray=lambda: (1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)))
    ns = dict(export_env([Solid("Body1")], [], [occ("Lid:1", Solid("Body1")), occ("Pin:1", Solid("Pin"))]),
              app=NS(activeViewport=viewport()))
    p = str(tmp_path / "a.3mf")
    srv.export_3mf(p)
    go(captured[0], None, None, **ns)
    assert sorted(read_3mf(p)) == ["Body1", "Lid:1 Body1", "Pin"]


# ---------------------------------------------------------------- turning the ViewCube
class Cube:
    """The viewport calls set_up_axis makes, as measured: a camera type set together
    with a new eye loses the eye; setCurrentAsFront takes the camera as it looks."""

    def __init__(self, up, stuck=False):
        self.frontEyeDirection, self.frontUpDirection = viewport(up).frontEyeDirection, viewport(up).frontUpDirection
        self.cam, self.stuck, self.home = dict(eye=P(9, 9, 9), target=P(1, 1, 1), upVector=P(0, 1, 0),
                                               cameraType="persp"), stuck, None

    @property
    def camera(self):
        return NS(**self.cam)

    @camera.setter
    def camera(self, c):
        new = dict(c.__dict__)
        assert new.pop("isSmoothTransition") is False
        if new["cameraType"] != self.cam["cameraType"]:
            new.update(eye=self.cam["eye"], target=self.cam["target"])
        self.cam = new

    def setCurrentAsFront(self):
        if not self.stuck:
            e, t = self.cam["eye"].asArray(), self.cam["target"].asArray()
            assert self.cam["cameraType"] == "ortho"
            self.frontEyeDirection = P(*[(b - a) / 50 for a, b in zip(e, t)])
            self.frontUpDirection = self.cam["upVector"]

    def setCurrentAsHome(self, fit):
        self.home = (self.cam.get("viewOrientation"), self.cam["cameraType"])


def turn(srv, captured, cube, to):
    captured.clear()
    srv.set_up_axis(to)
    adsk = NS(doEvents=lambda: None, core=NS(
        Point3D=NS(create=P), Vector3D=NS(create=P), CameraTypes=NS(OrthographicCameraType="ortho"),
        ViewOrientations=NS(IsoTopRightViewOrientation="iso")))
    return go(captured[0], None, cube, adsk=adsk)


def test_set_up_axis_turns_the_cube_and_nothing_else(srv, captured):
    for was, to in itertools.product(UPS, repeat=2):
        cube = Cube(was)
        out = turn(srv, captured, cube, to)
        ns = frame(srv, cube)
        assert ns["_mcp_sides"]() == ns["_mcp_plan"](to)
        if was == to:
            assert "nothing changed" in out and cube.home is None
        else:
            assert "%s is up now (it was %s)" % (to.upper(), was.upper()) in out
            assert cube.home == ("iso", "persp")
    assert "NOT APPLIED" in turn(srv, captured, Cube("y", stuck=True), "z")
    assert srv.set_up_axis("up").startswith("ERROR") and "set_up_axis" in srv.BATCHABLE
