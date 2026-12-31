"""Face, edge, sketch and document tools executed against small fakes.

Shapes follow Fusion's bundled Python stubs: collections iterate LIVE (their
__iter__ re-reads the length), projectToSurface takes lists, findByTempId
returns a list of faces, edges or vertices, and tempIds repeat across bodies."""
import contextlib
import io
import math
from types import SimpleNamespace as NS

import pytest

from conftest import volume_of


class Collection:
    def __init__(self, items=()):
        self.items = list(items)

    @property
    def count(self):
        return len(self.items)

    def item(self, i):
        return self.items[i]

    def __iter__(self):                 # as in adsk: sees items added meanwhile
        i = 0
        while i < len(self.items):
            yield self.items[i]
            i += 1

    def add(self, x):
        self.items.append(x)
        return x


class Pt:
    def __init__(self, x, y, z=0.0):
        self.x, self.y, self.z = x, y, z

    def asArray(self):
        return self.x, self.y, self.z

    def distanceTo(self, o):
        return math.dist((self.x, self.y, self.z), (o.x, o.y, o.z))


class Cylinder(NS):
    pass


class Plane(NS):
    pass


class Face(NS):
    pass


def run(code, host, root=None, **adsk_fusion):
    design = NS(rootComponent=root or host, timeline=Collection())
    adsk = NS(core=NS(Point3D=NS(create=Pt), ValueInput=NS(createByReal=lambda v: v),
                      Vector3D=NS(create=Pt), ObjectCollection=NS(create=Collection),
                      OrientedBoundingBox3D=NS(create=lambda *a: a)),
              fusion=NS(BRepFace=NS(cast=lambda e: e if isinstance(e, Face) else None),
                        SurfaceProjectTypes=NS(ClosestPointSurfaceProjectType="closest"),
                        FeatureOperations=NS(CutFeatureOperation="cut"),
                        BooleanTypes=NS(UnionBooleanType="union"), **adsk_fusion))
    out, err = io.StringIO(), None
    with contextlib.redirect_stdout(out):
        try:
            exec(compile(code, "<gen>", "exec"),
                 {"adsk": adsk, "_require_design": lambda: design,
                  "find_component": lambda cn: host, "volume_of": volume_of})
        except Exception as e:
            err = e
    return out.getvalue(), err


def gen(srv, captured, tool, **kw):
    captured.clear()
    res = getattr(srv, tool)(**kw)
    return captured[0] if captured else res


# ---------------------------------------------------------------- hole_on_face

def test_hole_on_a_components_face_is_measured_in_that_component(srv, captured):
    """It summed the ROOT's bodies, so every hole in a component printed
    'cut had NO effect' - and stopped a batch."""
    body = NS(volume=10.0, isValid=True)
    circles = []

    class Sketches:
        def add(self, face):            # Fusion also projects the face's edges
            return self._sketch(["face around the hole", "circle"])

        def addWithoutEdges(self, face):
            return self._sketch(["circle"])

        def _sketch(self, profiles):
            return NS(modelToSketchSpace=lambda p: p, profiles=Collection(profiles),
                      sketchCurves=NS(sketchCircles=NS(
                          addByCenterRadius=lambda c, r: circles.append(r))))
    used = []

    def cut(inp):
        used.append(inp.profile)
        body.volume -= 0.5
    comp = NS(bRepBodies=Collection([body]), sketches=Sketches(), features=NS(
        extrudeFeatures=NS(createInput=lambda p, op: NS(
            profile=p, setDistanceExtent=lambda s, d: None), add=cut)))
    body.parentComponent = comp
    import __main__
    __main__._mcp_face = NS(body=body, centroid=Pt(0, 0), isValid=True)
    try:
        code = gen(srv, captured, "hole_on_face", diameter_mm=3, u_mm=0, v_mm=0, depth_mm=5)
        out, err = run(code, comp, root=NS(bRepBodies=Collection()))
        assert err is None and "volume delta: -0.5000" in out and "WARNING" not in out
        assert used == ["circle"]
        __main__._mcp_face.isValid = False
        out, _ = run(code, comp)
        assert "ERROR: the selected face no longer exists" in out and len(used) == 1
    finally:
        del __main__._mcp_face


# ---------------------------------------------------------------- project / wrap

def curved(area, tid):
    return Face(geometry=Cylinder(), area=area, tempId=tid)


def body(name, *faces):
    def find(tid):
        hits = [f for f in faces if f.tempId == tid]
        if not hits:                    # live Fusion raises; it returns no []
            raise RuntimeError("3 : invalid argument tempId")
        return hits
    return NS(name=name, faces=faces, volume=10.0, isValid=True, findByTempId=find)


def sketch_host(*bodies, curves=3, project=None):
    sk = NS(name="Pattern", sketchCurves=Collection("c%d" % i for i in range(curves)),
            profiles=Collection(["p0", "p1"]))

    def same_sketch(*a):
        raise RuntimeError("3 : Not support projecting sketch geometry into same sketch")
    sk.projectToSurface = same_sketch
    host = NS(bRepBodies=Collection(bodies), sketches=Collection([sk]),
              xYConstructionPlane="XY")

    def add(plane):
        new = NS(name="Sketch9", sketchCurves=Collection())
        new.deleteMe = lambda: host.sketches.items.remove(new)

        def default(faces, cs, kind):
            assert isinstance(faces, list) and isinstance(cs, list)
            for c in cs:
                new.sketchCurves.add("projected " + c)
            return []                   # as in live Fusion, even on success
        new.projectToSurface = project or default
        host.sketches.items.append(new)
        return new
    host.sketches.add = add
    return host, sk


def test_projecting_fills_a_new_sketch(srv, captured):
    """It projected into the pattern's own sketch, which Fusion refuses, and
    swallowed the error: 'projected 0 curve(s)' every time."""
    host, sk = sketch_host(body("Vase", curved(5, 1)))
    out, err = run(gen(srv, captured, "project_to_surface"), host)
    assert err is None and "projected 3 curve(s)" in out and "WARNING" not in out
    assert [k.name for k in host.sketches] == ["Pattern", "Pattern projected"]
    assert sk.sketchCurves.count == 3 and host.sketches.item(1).sketchCurves.count == 3
    assert "'Pattern' is still sketch_index=0" in out


def test_curves_that_do_not_project_are_reported(srv, captured):
    def refuse(faces, curves, kind):
        raise RuntimeError("no projection")
    host, _ = sketch_host(body("Vase", curved(5, 1)), project=refuse)
    out, _ = run(gen(srv, captured, "project_to_surface"), host)
    assert "*** WARNING: 3 curve(s) were NOT projected: no projection" in out
    assert host.sketches.count == 1                 # no empty sketch left behind


@pytest.mark.parametrize("tool,arg", [("wrap_cut", {"face_tempids": "42"}),
                                      ("project_to_surface", {"face_tempid": 42})])
def test_a_stale_face_id_is_an_error_not_another_face(srv, captured, tool, arg):
    """It fell back to the largest curved face and cut that."""
    host, _ = sketch_host(body("Vase", curved(5, 1)))
    _, err = run(gen(srv, captured, tool, **arg), host)
    assert "no face has tempId 42" in str(err)


def emboss_host(result):
    b1, b2 = body("Vase", curved(5, 1)), body("Lid", curved(9, 1))
    host, sk = sketch_host(b1, b2)
    wrapped = []

    def add(ei):
        wrapped.append(ei[1])
        result(b1)
    host.features = NS(embossFeatures=NS(createInput=lambda p, f, d: (p, f, d), add=add))
    return host, b1, b2, wrapped


def test_an_id_shared_by_two_bodies_needs_body_index(srv, captured):
    def cut(b):
        b.volume -= 1
    host, b1, b2, wrapped = emboss_host(cut)
    _, err = run(gen(srv, captured, "wrap_cut", face_tempids="1"), host)
    assert "tempId 1 exists on 2 bodies (Lid, Vase)" in str(err) and wrapped == []
    out, err = run(gen(srv, captured, "wrap_cut", face_tempids="1", body_index=0), host)
    assert err is None and "ok=2" in out and "WARNING" not in out
    assert all(faces == [b1.faces[0]] for faces in wrapped)


def test_failed_profiles_are_flagged(srv, captured):
    """'failed=2' alone read as success to run_batch."""
    def boom(b):
        raise RuntimeError("emboss failed")
    host, *_ = emboss_host(boom)
    out, _ = run(gen(srv, captured, "wrap_cut"), host)
    assert "failed=2" in out and "*** WARNING: only 0 of 2 profile(s)" in out


def test_face_ids_must_be_numbers(srv, captured):
    assert gen(srv, captured, "wrap_cut", face_tempids="top").startswith("ERROR")
    assert captured == []


# ---------------------------------------------------------------- cut_prisms

def prism_host(combine):
    """As in live Fusion: while the base feature is edited, its body has the
    name of a body outside it; the finished copy has another name."""
    target = NS(name="Block", volume=10.0, isValid=True)
    bodies = Collection([target])
    tool = NS(name="Tool", volume=1.0, isValid=True)
    bodies.add = lambda t, bf: NS(name="Block", volume=1.0, isValid=True)
    bf = NS(startEdit=lambda: None, finishEdit=lambda: bodies.items.append(tool),
            deleteMe=lambda: bodies.items.remove(tool), bodies=Collection([tool]))

    def add(ci):
        if ci.tools.items != [tool] or ci.target is not target:
            raise RuntimeError("3 : Some input argument is invalid.")
        combine(target)
        bodies.items.remove(tool)
    host = NS(bRepBodies=bodies, features=NS(
        baseFeatures=NS(add=lambda: bf),
        combineFeatures=NS(createInput=lambda b, t: NS(target=b, tools=t), add=add)))
    return host, bodies


def tmgr(fail_at=None):
    def box(obb):
        if obb[0].x == fail_at:
            raise RuntimeError("bad box")
        return "blk"
    return NS(get=lambda: NS(createBox=box, booleanOperation=lambda *a: None))


PRISMS = '[{"x":0,"y":0,"z":0,"w":1,"d":1,"h":1},{"x":50,"y":0,"z":0,"w":1,"d":1,"h":1}]'


def test_a_skipped_cutter_is_a_warning_with_its_position(srv, captured):
    """It was an indented line, which terse mode hides on a 'clean' success."""
    def cut(b):
        b.volume -= 1
    host, _ = prism_host(cut)
    out, err = run(gen(srv, captured, "cut_prisms", prisms=PRISMS), host,
                   TemporaryBRepManager=tmgr(fail_at=5.0))
    assert err is None and "built 1 of 2" in out
    assert "*** WARNING: cutter at (50.00, 0.00, 0.00) mm was SKIPPED" in out


def test_the_tool_is_the_base_features_own_body(srv, lst, captured):
    """It was looked up by the name it had while being edited, which found the
    TARGET (every live cut failed) or could have found an unrelated body."""
    def cut(b):
        b.volume -= 1
    host, bodies = prism_host(cut)
    out, err = run(gen(srv, captured, "cut_prisms", prisms=PRISMS), host,
                   TemporaryBRepManager=tmgr())
    assert err is None and "volume delta: -1.0000" in out and bodies.count == 1
    host, bodies = prism_host(cut)
    ns = {"adsk": NS(core=NS(ObjectCollection=NS(create=Collection)),
                     fusion=NS(FeatureOperations=NS(CutFeatureOperation="cut"))), "app": None}
    exec(compile(lst._HELPER_SOURCE, "<helpers>", "exec"), ns)
    ns["_active_design"] = lambda: NS(rootComponent=host)
    assert ns["commit_tool_body"]("temp", bodies.item(0)) == -1.0


def test_a_failed_combine_leaves_no_stray_tool_body(srv, captured):
    def boom(b):
        raise RuntimeError("combine failed")
    host, bodies = prism_host(boom)
    _, err = run(gen(srv, captured, "cut_prisms", prisms=PRISMS), host,
                 TemporaryBRepManager=tmgr())
    assert "combine failed" in str(err) and [b.name for b in bodies] == ["Block"]


def test_a_prism_needs_a_positive_size(srv, captured):
    res = gen(srv, captured, "cut_prisms", prisms='[{"x":0,"y":0,"z":0,"w":0,"d":1,"h":1}]')
    assert res.startswith("ERROR") and "must be > 0" in res


# ---------------------------------------------------------------- respline

def spline_host(accept=True):
    log = []
    old = NS(name="old", deleteMe=lambda: (log.append("delete old"), splines.items.remove(old)))
    splines = Collection([old])

    def add(points):
        log.append("add")
        if not accept:
            raise RuntimeError("bad points")
        return splines.items.append("new") or NS(length=1.0)
    splines.add = add
    sk = NS(name="S", sketchCurves=NS(sketchFittedSplines=splines))
    return NS(sketches=Collection([sk])), splines, log


def test_the_old_spline_survives_rejected_points(srv, captured):
    """It was deleted before Fusion had accepted the new points."""
    code = gen(srv, captured, "respline", points_json="[[0,0],[5,5]]")
    host, splines, log = spline_host()
    out, err = run(code, host)
    assert err is None and log == ["add", "delete old"] and splines.items == ["new"]
    host, splines, log = spline_host(accept=False)
    _, err = run(code, host)
    assert "bad points" in str(err) and [s.name for s in splines] == ["old"]


class FitPoint:
    def __init__(self, x, y, held=False):
        self.geometry, self.held = Pt(x, y), held

    def move(self, v):
        g = self.geometry
        if not self.held:                       # live: a fixed point just stays
            self.geometry = Pt(g.x + v.x, g.y + v.y, g.z + v.z)


class Spline:
    """As measured live: fit points are kept in order along the curve, and
    addFitPoint takes a parameter. Here the parameter is the x coordinate."""
    length, isClosed = 1.0, False

    def __init__(self, *xs, held=()):
        self.pts = [FitPoint(x, 0.0, x in held) for x in xs]
        self.geometry = NS(evaluator=NS(
            getParameterExtents=lambda: (True, float(min(xs)), float(max(xs))),
            getParameterAtPoint=lambda p: (True, p.x)))

    @property
    def fitPoints(self):
        points = Collection(self.pts)
        for p in self.pts:
            p.deleteMe = lambda p=p: self.pts.remove(p)
        return points

    def addFitPoint(self, t):
        assert all(p.geometry.x != t for p in self.pts), "added on top of another point"
        self.pts.append(FitPoint(t, 0.0))
        self.pts.sort(key=lambda p: p.geometry.x)

    def at(self):
        return [(round(p.geometry.x * 10, 6), round(p.geometry.y * 10, 6)) for p in self.pts]


def reshape(srv, captured, spline, points):
    captured.clear()
    code = gen(srv, captured, "respline", points_json=str(points))
    host, splines, log = spline_host()
    splines.items[:] = [spline]
    spline.deleteMe = lambda: (log.append("delete old"), splines.items.remove(spline))
    out, err = run(code, host)
    return out, err, log, splines.items


@pytest.mark.parametrize("points", [
    [[0, 0], [4, 10], [8, 12], [12, 13], [16, 8], [20, 0]],     # more than it has
    [[0, 0], [10, 15], [20, 0]], [[0, 5], [20, 5]]])            # as many, fewer
def test_a_spline_is_reshaped_in_place(srv, captured, points):
    """The tool said Fusion cannot add a fit point and always built a new curve,
    which breaks every feature made from the old one. addFitPoint exists."""
    old = Spline(0, 1, 2)
    out, err, log, items = reshape(srv, captured, old, points)
    assert err is None and log == [] and items == [old]          # same curve, nothing new
    assert old.at() == [tuple(p) for p in points]
    assert "in place: 3 -> %d fit points" % len(points) in out and "WARNING" not in out


def test_a_point_held_by_a_constraint_is_reported(srv, captured):
    out, err, log, items = reshape(srv, captured, Spline(0, 1, 2, held=(1,)),
                                   [[0, 0], [10, 20], [20, 0]])
    assert err is None and "*** WARNING: 1 fit point(s) did not move" in out
    assert "point 1 is 20.000 mm away from it" in out


def test_a_refused_edit_falls_back_to_a_new_curve(srv, captured):
    old = Spline(0, 1, 2)
    old.isClosed = True

    def refuse(t):
        raise RuntimeError("not supported")
    old.addFitPoint = refuse
    out, err, log, items = reshape(srv, captured, old, [[0, 0], [5, 5], [10, 5], [20, 0]])
    assert err is None and log == ["add", "delete old"]
    assert "could not edit the spline in place (not supported)" in out
    assert "references to it are broken" in out


def test_respline_refuses_a_repeated_point(srv, captured):
    # live: Fusion accepts it, and the extrude built on the curve then fails
    res = gen(srv, captured, "respline", points_json="[[0,0],[5,5],[5,5],[9,0]]")
    assert res.startswith("ERROR: points 1 and 2 are the same") and captured == []


@pytest.mark.parametrize("kw", [dict(plane="zx"), dict(curve_index=-1)])
def test_respline_refuses_what_it_used_to_guess(srv, captured, kw):
    res = gen(srv, captured, "respline", points_json="[[0,0],[5,5]]", **kw)
    assert res.startswith("ERROR") and captured == []


# ---------------------------------------------------------------- tangent plane

def tangent_point(srv, captured, angle, origin, axis, radius, face_box):
    made = []
    face = Face(area=1.0, tempId=1, boundingBox=NS(minPoint=Pt(*face_box[0]), maxPoint=Pt(*face_box[1])),
                geometry=Cylinder(origin=Pt(*origin), axis=Pt(*axis), radius=radius))
    # a 10 x 10 x 1 plate carrying the cylinder: the body's centre is NOT its axis
    plate = NS(faces=[face], boundingBox=NS(minPoint=Pt(0, 0, 0), maxPoint=Pt(10, 10, 4)))
    sk = NS(name="s", sketchPoints=NS(add=lambda p: made.append(p) or p))
    pl = NS(geometry=NS(origin=Pt(0, 0, 0), normal=Pt(0, 0, 1)))
    host = NS(bRepBodies=Collection([plate]), xYConstructionPlane="XY",
              sketches=NS(add=lambda p: sk), constructionPlanes=NS(
                  createInput=lambda: NS(setByTangentAtPoint=lambda f, p: True),
                  add=lambda ci: pl))
    out, err = run(gen(srv, captured, "construction_plane_tangent", angle_deg=angle), host)
    assert err is None and "tangent plane at" in out
    return tuple(round(v, 6) for v in (made[0].x, made[0].y, made[0].z))


@pytest.mark.parametrize("sign", [1, -1])       # the API's axis may point either way
@pytest.mark.parametrize("angle,point", [(0, (3, 2, 2.5)), (90, (2, 3, 2.5))])
def test_tangent_point_is_on_an_off_centre_boss(srv, captured, angle, point, sign):
    assert tangent_point(srv, captured, angle, (2, 2, 1), (0, 0, sign), 1.0,
                         ((1, 1, 1), (3, 3, 4))) == point


def test_tangent_point_goes_round_a_lying_tube(srv, captured):
    box = ((0, 4, 1), (10, 6, 3))
    assert tangent_point(srv, captured, 0, (0, 5, 2), (1, 0, 0), 1.0, box) == (5, 6, 2)
    assert tangent_point(srv, captured, 90, (0, 5, 2), (1, 0, 0), 1.0, box) == (5, 5, 3)


class Nurbs(NS):
    pass


def wall(name, centre, radius, area, start=0, sweep=360, z=(0, 6)):
    """A vertical curved wall going `sweep` degrees round `centre`."""
    ends = [math.radians(start + sweep * i / 36) for i in range(37)]
    xs, ys = ([centre[k] + radius * f(a) for a in ends] for k, f in enumerate((math.cos, math.sin)))
    return Face(name=name, area=area, tempId=name, geometry=Nurbs(), centre=centre, radius=radius,
                start=start, sweep=sweep, boundingBox=NS(
                    minPoint=Pt(min(xs), min(ys), z[0]), maxPoint=Pt(max(xs), max(ys), z[1])))


def tangent_on(srv, captured, angle, faces, box):
    """Run the tool on a body made of `faces`; returns the point and face used."""
    captured.clear()
    body = NS(faces=faces, boundingBox=NS(minPoint=Pt(*box[0]), maxPoint=Pt(*box[1])))
    for f in faces:
        f.body = body
    made, used, sketches = [], [], []

    def ray(origin, direction, kind, tolerance, visible_only, points):
        hits = Collection()
        for f in (f for f in faces if hasattr(f, "sweep")):
            ox, oy = origin.x - f.centre[0], origin.y - f.centre[1]
            b = ox * direction.x + oy * direction.y
            disc = b * b - (ox * ox + oy * oy - f.radius ** 2)
            for t in ((-b - math.sqrt(disc), -b + math.sqrt(disc)) if disc >= 0 else ()):
                p = Pt(origin.x + t * direction.x, origin.y + t * direction.y, origin.z)
                a = math.degrees(math.atan2(p.y - f.centre[1], p.x - f.centre[0]))
                if t > 0 and (a - f.start) % 360 <= f.sweep:
                    hits.add(f)
                    points.add(p)
        return hits
    sk = NS(name="s", sketchPoints=NS(add=lambda p: made.append(p) or p))
    host = NS(bRepBodies=Collection([body]), xYConstructionPlane="XY", findBRepUsingRay=ray,
              sketches=NS(add=lambda p: sketches.append(p) or sk), constructionPlanes=NS(
                  createInput=lambda: NS(setByTangentAtPoint=lambda f, p: used.append(f)),
                  add=lambda ci: NS(geometry=NS(origin=Pt(0, 0, 0), normal=Pt(0, 0, 1)))))
    out, err = run(gen(srv, captured, "construction_plane_tangent", angle_deg=angle), host,
                   BRepEntityTypes=NS(BRepFaceEntityType="face"))
    at = (round(made[0].x, 4), round(made[0].y, 4), round(made[0].z, 4)) if made else None
    return out, err, at, used, sketches


def test_a_big_wall_beats_a_small_hole(srv, captured):
    """Any cylinder used to win over any other face: on a fluted vase with a
    1 mm drain hole the plane was made inside the hole."""
    hole = Face(area=0.03, tempId=9, geometry=Cylinder(origin=Pt(0, 0, 0), axis=Pt(0, 0, 1),
                radius=0.05), boundingBox=NS(minPoint=Pt(-.05, -.05, 0), maxPoint=Pt(.05, .05, .1)))
    vase = wall("vase", (0, 0), 3.0, 110.0)
    out, err, at, used, _ = tangent_on(srv, captured, 90, [hole, vase], ((-3, -3, 0), (3, 3, 6)))
    assert err is None and used == [vase] and at == (0, 3, 3)
    assert "using the Nurbs face, area 11000.0 mm^2" in out


def test_the_plane_goes_round_the_walls_own_axis(srv, captured):
    # a vase at x = 12 on a plate that starts at x = -6
    vase = wall("vase", (12, 0), 3.0, 110.0)
    for angle, at in ((0, (15, 0, 3)), (180, (9, 0, 3)), (270, (12, -3, 3))):
        assert tangent_on(srv, captured, angle, [vase], ((-6, -3, 0), (15, 3, 6)))[2] == at


def test_the_outside_of_a_shelled_wall_is_used(srv, captured):
    faces = [wall("in", (0, 0), 2.8, 100.0), wall("out", (0, 0), 3.0, 110.0)]
    _, _, at, used, _ = tangent_on(srv, captured, 0, faces, ((-3, -3, 0), (3, 3, 6)))
    assert at == (3, 0, 3) and used == [faces[1]]


def test_a_wall_made_of_several_faces_is_followed_all_the_way_round(srv, captured):
    """The middle of a quarter wall is not its axis, and at 200 degrees the
    wall is another face than the largest one."""
    faces = [wall(i, (0, 0), 3.0, 30.0 - i, start=90 * i, sweep=90) for i in range(4)]
    for angle in (45, 200):
        _, err, at, used, _ = tangent_on(srv, captured, angle, faces, ((-3, -3, 0), (3, 3, 6)))
        th = math.radians(angle)
        assert err is None and at == (round(3 * math.cos(th), 4), round(3 * math.sin(th), 4), 3)
        assert used == [faces[angle // 90]]


def test_no_wall_at_the_angle_is_an_error_and_leaves_nothing(srv, captured):
    faces = [wall("quarter", (0, 0), 3.0, 30.0, start=0, sweep=90)]
    _, err, _, _, sketches = tangent_on(srv, captured, 200, faces, ((-3, -3, 0), (3, 3, 6)))
    assert "no curved face at 200.0 deg" in str(err) and sketches == []


# ---------------------------------------------------------------- edges

class Arc:
    """A circular arc in the XZ plane, centre (0, 0, zc), radius 1 cm."""

    def __init__(self, a0, a1, zc=0.0):
        self.a0, self.a1, self.zc = a0, a1, zc

    def at(self, t):
        return Pt(math.cos(t), 0.0, self.zc + math.sin(t))

    def getParameterExtents(self):
        return True, self.a0, self.a1

    def getPointAtParameter(self, t):
        return True, self.at(t)

    def getEndPoints(self):
        return True, self.at(self.a0), self.at(self.a1)


def edge_host():
    def edge(tid, ev):
        faces = Collection([NS(geometry=Plane()), NS(geometry=Cylinder())])
        return NS(tempId=tid, length=1.0, faces=faces, evaluator=ev)
    edges = Collection([edge(1, Arc(0, math.pi)),                    # arch, z 0..10..0 mm
                        edge(2, Arc(0.5, 0.5 + 2 * math.pi, 3.0))])  # hole rim at z = 30
    return NS(bRepBodies=Collection([NS(name="B", edges=edges)]))


def test_edge_midpoints_lie_on_the_curve(srv, captured):
    """The two ends were averaged: the arch read z=0, and a rim read whatever
    point its seam happened to be at."""
    out, err = run(gen(srv, captured, "list_edges"), edge_host())
    assert err is None
    assert "tempId=1 len=10.00mm mid=(0.0,0.0,10.0)mm" in out
    assert "tempId=2 len=10.00mm mid=(0.0,0.0,30.0)mm" in out.replace("-0.0", "0.0")
    out, _ = run(gen(srv, captured, "select_edges", z_min_mm=9, z_max_mm=11), edge_host())
    assert "edge_tempids=1\n" in out


# ---------------------------------------------------------------- arguments and documents

def test_cross_section_refuses_a_position_it_would_ignore(srv, captured):
    res = gen(srv, captured, "cross_section", span_axis="z", at_mm=5)     # axis is z too
    assert res.startswith("ERROR") and "ignored" in res
    assert gen(srv, captured, "cross_section", axis="Z").startswith("ERROR")
    assert captured == []


def activate(srv, captured, sel, names):
    docs = Collection()
    app = NS(documents=docs, activeDocument=NS(name="(unchanged)"))
    for n in names:
        d = NS(name=n)
        d.activate = lambda d=d: setattr(app, "activeDocument", d)
        docs.add(d)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(gen(srv, captured, "activate_document", name_or_index=sel), {"app": app})
    return app.activeDocument.name, out.getvalue()


def test_activate_prefers_the_exact_name_and_refuses_a_tie(srv, captured):
    names = ["Box lid", "Box", "Bracket"]
    assert activate(srv, captured, "box", names)[0] == "Box"       # was 'Box lid'
    assert activate(srv, captured, "brack", names)[0] == "Bracket"
    assert activate(srv, captured, "2", names)[0] == "Bracket"
    doc, out = activate(srv, captured, "b", names)
    assert doc == "(unchanged)" and "matches 3 open documents ([0] Box lid" in out
    assert gen(srv, captured, "activate_document", name_or_index=" ").startswith("ERROR")


class Placed:
    """An occurrence as Fusion has it: transform2 is a new matrix on every read, and a
    pinned one ignores what it is set to."""

    def __init__(self, pinned=False, held=False):
        self.name, self.isGroundToParent, self.held = "A:1", pinned, held
        self.at, self.rotation = Pt(0, 0, 0), "kept"

    @property
    def transform2(self):
        return NS(translation=self.at, rotation=self.rotation)

    @transform2.setter
    def transform2(self, m):
        if not self.isGroundToParent and not self.held:
            self.at, self.rotation = m.translation, m.rotation


def move(srv, captured, occ):
    code = gen(srv, captured, "move_component", component_name="A", x_mm=10, y_mm=0, z_mm=5)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(code, {"_require_design": lambda: NS(rootComponent=None, snapshots=None),
                    "find_occurrence": lambda n: occ, "adsk": NS(core=NS(Vector3D=NS(create=Pt)))})
    return out.getvalue()


def test_moving_a_part_uses_transform2(srv, captured):
    """Occurrence.transform is retired: it 'returns incorrect results'."""
    occ = Placed()
    assert move(srv, captured, occ) == "moved A to (10,0,5)mm\n"
    assert occ.at.asArray() == (1.0, 0.0, 0.5)
    assert occ.rotation == "kept" and not hasattr(occ, "transform")


def test_a_pinned_part_is_released_before_it_is_moved(srv, captured):
    """Fusion pins the first component; it stayed at 0,0,0 and the tool said 'moved'"""
    occ = Placed(pinned=True)
    text = move(srv, captured, occ)
    assert occ.at.asArray() == (1.0, 0.0, 0.5) and "moved A" in text
    assert "NOTE: it was pinned to its parent" in text and occ.isGroundToParent is False


def test_a_part_that_does_not_move_is_reported(srv, captured):
    text = move(srv, captured, Placed(held=True))
    assert "*** NOT APPLIED: A:1 is at (0, 0, 0) mm" in text and "moved" not in text


def test_copying_and_listing_parts_use_transform2(srv, captured):
    placed = []

    class Occ(NS):
        @property
        def transform2(self):           # as in adsk: a new matrix on every read
            return NS(translation=Pt(1.0, 0.0, 0.0), rotation="kept")
    occ = Occ(component=NS(name="Screw"), fullPathName="Screw:1", isGrounded=False)
    root = NS(allOccurrences=[occ], occurrences=NS(
        addExistingComponent=lambda c, m: placed.append((m.translation, m.rotation))))
    ns = {"_require_design": lambda: NS(rootComponent=root), "find_occurrence": lambda n: occ,
          "adsk": NS(core=NS(Vector3D=NS(create=lambda *a: a)))}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(gen(srv, captured, "copy_component", component_name="Screw", count=2, dx_mm=20), ns)
        exec(gen(srv, captured, "list_components"), ns)
    assert placed == [((3.0, 0.0, 0.0), "kept"), ((5.0, 0.0, 0.0), "kept")]
    assert "Screw:1  [Screw]  pos=(10.0,0.0,0.0)mm  free" in out.getvalue()


# ---------------------------------------------------------------- deleting, committing

def refuse():
    raise RuntimeError("blocked by Fillet2")


@pytest.mark.parametrize("delete,gone", [(lambda: True, True), (lambda: False, False),
                                         (refuse, False)])
def test_a_feature_that_was_not_deleted_is_a_failure(srv, captured, delete, gone):
    """It printed only 'deleted=False', which run_batch took for success."""
    items = [NS(name="Fillet1", entity=NS(deleteMe=delete), healthState=0)]
    tl = NS(count=1, item=lambda i: items[i], markerPosition=1, moveToEnd=lambda: None)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(gen(srv, captured, "force_delete_feature", feature_name="Fillet1"),
             {"_require_design": lambda: NS(timeline=tl), "progress": lambda m: None})
    assert ("*** FAILED: 'Fillet1' is still in the timeline" in out.getvalue()) is not gone
    assert ("deleted 'Fillet1'" in out.getvalue()) is gone


def test_commit_tool_body_removes_the_tool_when_the_cut_fails(lst):
    def boom(b):
        raise RuntimeError("combine failed")
    host, bodies = prism_host(boom)
    ns = {"adsk": NS(core=NS(ObjectCollection=NS(create=Collection)),
                     fusion=NS(FeatureOperations=NS(CutFeatureOperation="cut"))), "app": None}
    exec(compile(lst._HELPER_SOURCE, "<helpers>", "exec"), ns)
    ns["_active_design"] = lambda: NS(rootComponent=host)
    with pytest.raises(RuntimeError, match="combine failed"):
        ns["commit_tool_body"]("temp", bodies.item(0))
    assert [b.name for b in bodies] == ["Block"]
