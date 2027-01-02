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

    def __init__(self, body=((0, 0, 0), (1, 1, 1)), beside=False, flat=None):
        """flat=(up, sign): the body has a flat top, whose construction planes look up
        (sign 1) or down (-1)"""
        self.beside = beside        # Fusion also draws beside the sketch's plane
        self.flat = dict(FLAT)
        self.drawn, self.planes, self.solids, self.cuts, self.radii = [], [], [], [], []
        self.body = NS(name="Body1", size=1.0, boundingBox=NS(minPoint=P(*body[0]), maxPoint=P(*body[1])), faces=[])
        if flat:
            u = AXES[flat[0]]
            n, x = tuple(flat[1] * c for c in u), (0, 1, 0) if u[0] else (1, 0, 0)
            dot = lambda p, q: sum(a * b for a, b in zip(p.asArray(), q))
            self.flat["top"] = (9, lambda p: (dot(p, x), dot(p, cross(n, x)), dot(p, n)), n)
            ends = [[max(a * c, b * c) * c if c else q for a, b, c, q in zip(*body, u, q)] for q in body]
            lower = [[min(a * c, b * c) * c if c else q for a, b, c, q in zip(*body, u, q)] for q in body]
            side = 0 if not u[0] else 1
            wall = [body[0], [a if k == side else b for k, (a, b) in enumerate(zip(*body))]]
            # a round face as high as the top, a small flat one, the top, the bottom and a side
            for kind, box, size in (("round", ends, 99.0), (Flat(), ends, 0.1), (Flat(), ends, 5.0),
                                    (Flat(), lower, 9.0), (Flat(), wall, 50.0)):
                self.body.faces.append(NS(geometry=kind, area=size, base="top", boundingBox=NS(
                    minPoint=P(*box[0]), maxPoint=P(*box[1])), top=dot(P(*box[0]), n)))
        self.host = NS(name="Root", bRepBodies=_List([self.body]), sketches=NS(add=self.sketch),
                       features=NS(extrudeFeatures=NS(addSimple=self.grow, createInput=self.input, add=self.cut)),
                       constructionPlanes=NS(itemByName=self.named, createInput=lambda: NS(
                           setByOffset=self.offset),
                           add=lambda _i: self.planes[-1]),
                       **{k + "ConstructionPlane": NS(base=k, off=0) for k in FLAT})

    def offset(self, base, v):
        n, off = self.flat[base.base][2], v + getattr(base, "top", 0)
        self.planes.append(NS(base=base.base, off=off, on=getattr(base, "area", None), geometry=NS(
            normal=P(*n), origin=P(*[c * off for c in n]))))

    def named(self, name):
        return next((p for p in self.planes if getattr(p, "name", "") == name), None)

    def sketch(self, plane):
        self.plane = plane

        def to_sketch(p):
            q = P(*self.flat[plane.base][1](p))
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
        b = tuple(c + dist * n for c, n in zip(b, self.flat[self.plane.base][2]))
        return tuple(map(min, a, b)), tuple(map(max, a, b))

    def grow(self, prof, dist, op):
        self.solids.append(self.span(dist))
        lo, hi = self.solids[-1]
        body = NS(name="New", boundingBox=NS(minPoint=P(*lo), maxPoint=P(*hi)))
        return NS(bodies=NS(item=lambda i: body))

    def input(self, prof, op):
        i = NS()
        i.setDistanceExtent = lambda sym, v: setattr(i, "dist", v)
        i.setOneSideExtent = lambda dist, way, lean: i.__dict__.update(dist=dist * way, lean=lean)
        return i

    def cut(self, i):
        assert i.participantBodies == [self.body]
        self.cuts.append(self.span(i.dist))
        self.radii.append((self.drawn[-1][1], getattr(i, "lean", None)))
        self.body.size -= 0.1
        return NS()


class Flat:
    pass


class _List(list):
    def item(self, i):
        return self[i]


def go(code, host, vp, **more):
    out = io.StringIO()
    fusion = NS(FeatureOperations=NS(NewBodyFeatureOperation="new", CutFeatureOperation="cut"),
                DistanceExtentDefinition=NS(create=lambda v: v),
                ExtentDirections=NS(PositiveExtentDirection=1, NegativeExtentDirection=-1))
    adsk = NS(fusion=fusion, core=NS(
        Point3D=NS(create=P), ValueInput=NS(createByReal=lambda v: v, createByString=lambda s: s),
        Plane=NS(cast=lambda g: g if isinstance(g, Flat) else None)))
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
    assert w.planes[0].name == "mcp_hole_plane_Body1_%s%dmm" % (up[-1], sign * top)
    go(captured[0], w.host, viewport(up))
    assert len(w.planes) == 1, "the second hole at that height takes the same plane"


@pytest.mark.parametrize("looks", [1, -1])
@pytest.mark.parametrize("up", UPS)
def test_a_hole_goes_along_with_a_flat_top(srv, captured, up, looks):
    """a taller body left its holes behind, at the height where the top had been"""
    srv.drill_hole(3, 20, 10, 5)
    w = World(((-1, -2, -3), (4, 5, 6)), flat=(up, looks))
    top = dict(x=40, y=50, z=60)[up] if len(up) == 1 else dict(x=10, y=20, z=30)[up[1]]
    go(captured[0], w.host, viewport(up))
    assert w.planes[0].on == 5.0, "the largest flat face at the very top"
    assert seen(srv, up, w.cuts[0]) == ((20, 10, top - 5), (20, 10, top))
    go(captured[0], w.host, viewport(up))
    assert len(w.planes) == 1
    w.planes[0].geometry.origin = P(*[c * 1.5 for c in w.planes[0].geometry.origin.asArray()])
    go(captured[0], w.host, viewport(up))
    assert len(w.planes) == 2, "a plane that has moved since is not at this height"


@pytest.mark.parametrize("up", UPS)
def test_room_for_a_screw_head(srv, captured, up):
    srv.drill_hole(3.4, 20, 10, 9, head_diameter_mm=6.4)
    srv.drill_hole(3.4, 20, 10, 9, head_diameter_mm=6.4, head_depth_mm=2)
    top = dict(x=40, y=50, z=60)[up] if len(up) == 1 else dict(x=10, y=20, z=30)[up[1]]
    for code, deep, lean, word in zip(captured, (1.5, 2), ("-45 deg", "0 deg"), ("countersink", "counterbore")):
        for flat in (None, (up, 1), (up, -1)):
            w = World(((-1, -2, -3), (4, 5, 6)), flat=flat)
            out = go(code, w.host, viewport(up))
            hole, head = [seen(srv, up, c) for c in w.cuts]
            assert hole == ((20, 10, top - 9), (20, 10, top)) and head == ((20, 10, top - deep), (20, 10, top))
            # as wide as the head at the top, and as the hole where it ends: 90 degrees
            assert w.radii == [(pytest.approx(0.17), None), (pytest.approx(0.32), lean)]
            assert "%s for the head: 6.4 mm wide, %g mm deep" % (word, deep) in out


@pytest.mark.parametrize("kw", [dict(head_diameter_mm=3), dict(head_diameter_mm=2), dict(head_depth_mm=2),
                                dict(head_diameter_mm=6, head_depth_mm=-1)])
def test_an_impossible_screw_head_never_reaches_fusion(srv, captured, kw):
    assert srv.drill_hole(3, 0, 0, 5, **kw).startswith("ERROR") and not captured


# ---------------------------------------------------------------- bodies by name
BY_NAME = {"drill_hole": (3, 0, 0, 5), "tapped_hole": ("M3", 0, 0, 5), "shell_body": (2,), "sketch_on_face": (),
           "measure_distance": ("top", "bottom"), "cross_section": (), "list_faces": (), "list_edges": (),
           "cut_prisms": ('[{"x":0,"y":0,"z":5,"w":4,"d":4,"h":20}]',)}


@pytest.mark.parametrize("tool", sorted(BY_NAME))
def test_a_body_is_found_by_name_or_number(srv, captured, tool):
    """the tools said body 3 without a word when a new body had moved the numbers"""
    names = ["Box", "Lid {1}", "Lid {1}", "it's"]
    host = NS(name="Root", bRepBodies=[NS(name=n, no=i) for i, n in enumerate(names)])
    def pick(**kw):
        captured.clear()
        getattr(srv, tool)(*BY_NAME[tool], **kw)
        at = [i for i, line in enumerate(captured[0].split("\n")) if line.startswith("_hit = ")]
        assert at
        found = []
        for i in at:
            ns = dict(root=host, host=host)
            exec("\n".join(captured[0].split("\n")[i:i + 6]), ns)
            found.append(ns.get("body", ns.get("_body2")).no)
        assert len(set(found)) == 1
        return found[0]
    assert (pick(), pick(body_index=3), pick(body_name="it's"), pick(body_name=" Box ", body_index=2)) == (0, 3, 3, 0)
    with pytest.raises(RuntimeError, match=r"more than one solid body 'Lid \{1\}' in Root. Bodies: 0 'Box', 1 'Lid"):
        pick(body_name="Lid {1}")
    with pytest.raises(RuntimeError, match="no solid body 'Nope' in Root"):
        pick(body_name="Nope")
    with pytest.raises(RuntimeError, match="no solid body number 4 in Root"):
        pick(body_index=4)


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


# ---------------------------------------------------------------- new and older designs
TURNING = NS(Point3D=NS(create=P), Vector3D=NS(create=P), CameraTypes=NS(OrthographicCameraType="ortho"),
             ViewOrientations=NS(IsoTopRightViewOrientation="iso"), DocumentTypes=NS(FusionDesignDocumentType=0))


def fresh(srv, captured, intent="ok", opens=True, bodies=0, **kw):
    """new_document in a Fusion whose new designs are Y-up -> (what it said, design, cube)"""
    docs, cube = [NS(name="Mine")], Cube("y")

    class Design:
        rootComponent = NS(bRepBodies=NS(count=bodies))

        def __setattr__(self, k, v):
            if intent != "ok":
                raise intent
            self.__dict__[k] = v
    design = Design()

    class Docs:
        count = property(lambda s: len(docs))

        def add(self, kind):
            doc = NS(name="Untitled", activate=lambda: None)
            if opens:
                docs.append(doc)
            return doc
    captured.clear()
    srv.new_document(**kw)
    out = go(captured[0], None, None, app=NS(documents=Docs(), activeViewport=cube), _require_design=lambda: design,
             adsk=NS(doEvents=lambda: None, core=TURNING,
                     fusion=NS(DesignIntentTypes=NS(AssemblyDesignIntentType="assembly"))))
    return out, design, cube


def test_a_new_design_has_z_up(srv, captured):
    out, design, cube = fresh(srv, captured)
    assert "'Untitled' is active now; 2 document(s) are open" in out and "Z is up now (it was Y)" in out
    assert frame(srv, cube)["_mcp_sides"]() == ((1, 0, 0), (0, 1, 0), (0, 0, 1))
    assert not hasattr(design, "designIntent") and "***" not in out
    assert "Y was up already" in fresh(srv, captured, up="y")[0]
    for odd in (dict(opens=False), dict(bodies=3)):     # building would go on in the user's design
        with pytest.raises(RuntimeError, match="did not open a new design"):
            fresh(srv, captured, **odd)
    captured.clear()
    assert srv.new_document(up="up").startswith("ERROR") and not captured
    assert "new_document" not in srv.BATCHABLE, "what runs after it in a batch would hold the old design"


def test_a_new_design_for_several_components(srv, captured):
    out, design, _cube = fresh(srv, captured, assembly=True)
    assert design.designIntent == "assembly" and "can hold several components" in out
    out = fresh(srv, captured, assembly=True, intent=AttributeError("designIntent"))[0]
    assert "***" not in out and "Z is up now" in out          # an older Fusion: every design can
    out = fresh(srv, captured, assembly=True, intent=RuntimeError("no licence"))[0]
    assert "*** WARNING: it could not be made an assembly: no licence ***" in out and "Z is up now" in out


@pytest.mark.parametrize("up", ["y", "z"])
def test_an_older_design_that_lies_on_its_side(srv, captured, up):
    """the shelf of November came up lying down, and nothing said why"""
    doc = NS(name="Shelf", isSaved=True, isModified=False, activate=lambda: None,
             dataFile=NS(name="Shelf", id="urn:1", versionNumber=3, latestVersionNumber=3))
    design = NS(rootComponent=NS(bRepBodies=_List([NS(name="Shelf")]), name="Shelf"))

    class Docs(list):
        count = property(len)
        item = list.__getitem__
        open = lambda self, df: doc
    app = NS(data=NS(findFileById=lambda i: doc.dataFile), documents=Docs([doc]), activeDocument=doc,
             activeProduct=design, activeViewport=viewport(up))
    adsk = NS(doEvents=lambda: None, fusion=NS(Design=NS(cast=lambda p: p)), core=NS())
    for call in (lambda: srv.open_document("urn:1"), srv.document_report):
        captured.clear()
        call()
        out = go(captured[0], design.rootComponent, None, app=app, adsk=adsk)
        assert ('set_up_axis("z") stands them up' in out) == (up == "y"), out
