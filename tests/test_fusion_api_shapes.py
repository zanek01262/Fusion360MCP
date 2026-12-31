"""Behaviour that depends on the SHAPE of Fusion API return values.

These are the bugs a live Fusion run found in 1.9.0 and mocks had missed,
because the old fakes were written from the code's assumptions instead of
from Fusion. The fakes here reproduce what Fusion actually returned when
probed (2026-09): getCurvature gives three values, ThreadDataQuery's
all* methods return sequences directly, and inch sizes are decimal-inch
strings, some labelled ('0.19(#10)')."""
import contextlib
import io
import math
from types import SimpleNamespace

import pytest


def run(code, ns):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(code, "<generated>", "exec"), ns)
    return out.getvalue()


# ---------------------------------------------------------------- sweep_tube_check

class P(SimpleNamespace):
    def __init__(self, x, y, z=0.0):
        super().__init__(x=x, y=y, z=z)

    def distanceTo(self, o):
        return math.dist((self.x, self.y, self.z), (o.x, o.y, o.z))


class Line3D(SimpleNamespace):
    pass


class Evaluator:
    """CurveEvaluator3D as Fusion returns it: getCurvature -> (ok, dir, k/cm)."""

    def __init__(self, curvature_per_cm, length_cm=1.0, fail=False,
                 at=((0, 0), (9, 9)), dirs=((1, 0), (1, 0))):
        self.k, self.length, self.fail = curvature_per_cm, length_cm, fail
        self.at, self.dirs = [P(*p) for p in at], [P(*d) for d in dirs]

    def getEndPoints(self):
        return [True] + self.at

    def getTangent(self, t):                 # along the curve, not a unit vector
        return [True, self.dirs[0 if t < 0.5 else 1]]

    def getParameterExtents(self):
        return True, 0.0, 1.0

    def getLengthAtParameter(self, p0, p1):
        return True, self.length

    def getCurvature(self, t):
        if self.fail:
            raise RuntimeError("evaluator unavailable")
        return [True, SimpleNamespace(x=0, y=1, z=0), self.k]


def sweep_ns(*evaluators):
    curves = [SimpleNamespace(isConstruction=getattr(e, "construction", False),
                              geometry=(SimpleNamespace if e.k else Line3D)(evaluator=e))
              for e in evaluators]
    sk = SimpleNamespace(name="Path", sketchToModelSpace=lambda p: P(p.x, p.y, p.z + 5),
                         sketchCurves=SimpleNamespace(
                             count=len(curves), item=lambda i: curves[i]))
    host = SimpleNamespace(sketches=SimpleNamespace(count=1, item=lambda i: sk))
    design = SimpleNamespace(rootComponent=host)
    return {"_require_design": lambda: design, "find_component": lambda cn: host}


def test_sweep_measures_a_known_arc(srv, captured):
    # line + arc of radius 10 mm (curvature 1.0 per cm), as probed live
    srv.sweep_tube_check(tube_radius_mm=1.0)
    out = run(captured[0], sweep_ns(Evaluator(0.0, 2.0), Evaluator(1.0, 1.571)))
    assert "minimum curvature radius 10.000 mm" in out
    assert "comfortable" in out


def test_sweep_flags_a_tube_wider_than_the_bend(srv, captured):
    srv.sweep_tube_check(tube_radius_mm=12.0)
    out = run(captured[0], sweep_ns(Evaluator(1.0)))
    assert "WILL SELF-INTERSECT" in out


def test_sweep_reports_evaluation_errors_instead_of_guessing(srv, captured):
    srv.sweep_tube_check()
    out = run(captured[0], sweep_ns(Evaluator(1.0, fail=True)))
    assert "*** WARNING: curvature could not be evaluated" in out
    assert "evaluator unavailable" in out


def test_sweep_says_when_only_part_of_the_path_was_checked(srv, captured):
    """One readable curve used to earn 'comfortable' for the whole path."""
    class Unreadable(Evaluator):
        def getParameterExtents(self):
            raise RuntimeError("no extents")
    srv.sweep_tube_check(tube_radius_mm=1.0)
    out = run(captured[0], sweep_ns(Evaluator(1.0), Unreadable(9.0)))
    assert "only PARTLY checked" in out
    captured.clear()
    srv.sweep_tube_check(tube_radius_mm=1.0)
    out = run(captured[0], sweep_ns(Unreadable(9.0)))
    assert "NOT checked" in out and "straight lines only" not in out


def line(a, b):
    d = (b[0] - a[0], b[1] - a[1])
    return Evaluator(0.0, math.hypot(*d), at=(a, b), dirs=(d, d))


def corner(deg, leg_cm=3.0):
    """A 3 cm line, then one of leg_cm turning left by deg."""
    a = math.radians(deg)
    return line((0, 0), (3, 0)), line((3, 0), (3 + leg_cm * math.cos(a), leg_cm * math.sin(a)))


def sweep(srv, captured, *evaluators, r=2.0):
    captured.clear()
    srv.sweep_tube_check(tube_radius_mm=r)
    return run(captured[0], sweep_ns(*evaluators))


def test_a_straight_joint_is_not_a_corner(srv, captured):
    """Every path of straight lines used to be told it had sharp corners that
    WILL self-intersect. Fusion mitres them (live: 2 to 150 degrees all built)."""
    out = sweep(srv, captured, *corner(0))
    assert "straight lines only" in out and "corner" not in out and "WILL" not in out


@pytest.mark.parametrize("deg", [2, 30, 90, 150])
def test_a_corner_is_reported_with_its_angle_and_place(srv, captured, deg):
    out = sweep(srv, captured, *corner(deg))
    assert "*** WARNING: 1 sharp corner(s)" in out and "WILL" not in out
    assert "%.1f deg between curves 0 and 1 at (30.00, 0.00, 50.00) mm" % deg in out


def test_the_direction_a_line_was_drawn_in_does_not_matter(srv, captured):
    a, b = corner(90)
    back = Evaluator(0.0, 3.0, at=(b.at[1].__dict__.values(), b.at[0].__dict__.values()),
                     dirs=((0, -3), (0, -3)))
    assert "90.0 deg" in sweep(srv, captured, a, back)


def test_a_corner_beside_a_gentle_arc_is_still_found(srv, captured):
    """Curvature is only measured along curves: this path was 'comfortable'."""
    arc = Evaluator(0.5, 3.0, at=((3, 3), (1, 5)), dirs=((0, 1), (-1, 0)))
    out = sweep(srv, captured, *corner(90), arc)
    assert "1 sharp corner(s)" in out
    assert "comfortable for a 2.00 mm tube between the sharp corners" in out


@pytest.mark.parametrize("deg,leg_mm,fails", [          # each pair as built live, r = 2
    (90, 1.95, True), (90, 2.05, False), (45, 0.80, True), (45, 0.86, False),
    (150, 7.30, True), (150, 7.60, False)])
def test_an_end_leg_too_short_for_its_mitre_is_predicted(srv, captured, deg, leg_mm, fails):
    out = sweep(srv, captured, *corner(deg, leg_mm / 10))
    assert ("*** WILL FAIL (ASM_SWEEP_INVALID_RESULT): curve 1" in out) is fails


def test_a_short_leg_between_two_corners_is_not_a_failure(srv, captured):
    # live: an S-bend with a 1.5 mm middle leg sweeps fine at r = 2
    path = line((0, 0), (3, 0)), line((3, 0), (3, .15)), line((3, .15), (6, .15))
    out = sweep(srv, captured, *path)
    assert "2 sharp corner(s)" in out and "WILL" not in out


def test_closed_and_construction_curves_have_no_corners(srv, captured):
    ring = Evaluator(0.1, 60.0, at=((0, 0), (0, 0)))
    axis = line((3, 0), (3, 9))
    axis.construction = True
    out = sweep(srv, captured, line((0, 0), (3, 0)), ring, axis)
    assert "corner" not in out and "NOTE" not in out


def test_a_fork_is_named_not_guessed(srv, captured):
    out = sweep(srv, captured, *corner(90), line((3, 0), (6, 0)))
    assert "NOTE: 3 curves meet at one point" in out and "corner(s)" not in out


# ---------------------------------------------------------------- modeled threads

METRIC, INCH = "ISO Metric profile", "ANSI Unified Screw Threads"
SIZES = {
    METRIC: ("2.5", "3.0", "8.0", "20.0"),
    INCH: ("0.06(#0)", "0.073(#1)", "0.19(#10)", "0.216(#12)", "0.25",
           "0.3125", "0.375", "0.39"),
}
DESIGNATIONS = {
    "3.0": ["M3x0.5", "M3x0.35"],
    "8.0": ["M8x1.25", "M8x1", "M8x0.8", "M8x0.75", "M8x0.5"],
    "20.0": [],
    "0.073(#1)": ["1-64 UNC", "1-72 UNF"],
    "0.19(#10)": ["10-24 UNC", "10-28 UNS", "10-32 UNF", "10-36 UNS"],
    "0.25": ["1/4-20 UNC", "1/4-24 UNS", "1/4-27 UNS", "1/4-28 UNF"],
    "0.375": ["3/8-16 UNC", "3/8-18 UNS", "3/8-24 UNF"],
}


class ThreadDataQuery:
    """Shaped like Fusion's: no getAll* methods; all* return sequences."""
    defaultMetricThreadType = METRIC
    defaultInchThreadType = INCH

    def allSizes(self, t):
        return SIZES[t]

    def allDesignations(self, t, size):
        return tuple(DESIGNATIONS.get(size, []))

    def allClasses(self, internal, t, desig):
        return ("6H",) if t == METRIC else ("1B", "2B", "3B")


class ThreadFeatures:
    def __init__(self):
        self.threadDataQuery = ThreadDataQuery()
        self.added = []

    def createThreadInfo(self, internal, ttype, desig, cls):
        return (internal, ttype, desig, cls)

    def createInput(self, face, info):
        return SimpleNamespace(face=face, info=info, isModeled=False)

    def add(self, tin):
        self.added.append(tin)


def apply_thread(srv, size_text):
    canon, kind, size, pitch = srv._tap_drill(size_text)[1:]
    tf = ThreadFeatures()
    ns = {"root": SimpleNamespace(features=SimpleNamespace(threadFeatures=tf)),
          "hole": SimpleNamespace(sideFaces=["side-face"])}
    return run(srv._modeled_thread_code(canon, kind, size, pitch), ns), tf


@pytest.mark.parametrize("size,applied", [
    ("M3", "M3x0.5 6H"),
    ("M8x1", "M8x1 6H"),            # not the coarse M8x1.25 listed first
    ("#10-32", "10-32 UNF 2B"),     # Fusion drops the '#'
    ("10-24", "10-24 UNC 2B"),
    ("#1-64", "1-64 UNC 2B"),
    ("1/4-20", "1/4-20 UNC 2B"),
    ("3/8-16", "3/8-16 UNC 2B"),
])
def test_thread_matches_fusions_real_catalogue(srv, size, applied):
    out, tf = apply_thread(srv, size)
    assert "modeled thread applied: " + applied in out
    (tin,) = tf.added
    assert tin.isModeled and tin.face == "side-face"
    assert tin.info[0] is True       # internal thread


def test_thread_missing_designation_is_a_warning(srv):
    out, tf = apply_thread(srv, "M20")          # size listed, no designations
    assert "WARNING: modeled thread NOT applied" in out and tf.added == []


def test_unknown_designation_is_a_warning(srv):
    tf = ThreadFeatures()
    ns = {"root": SimpleNamespace(features=SimpleNamespace(threadFeatures=tf)),
          "hole": SimpleNamespace(sideFaces=["f"])}
    out = run(srv._modeled_thread_code("M17", None, None, None), ns)
    assert "cannot be matched" in out and tf.added == []


def test_tap_drill_only_adds_no_thread_code(srv, captured):
    srv.tapped_hole("M3", 0, 0, 5)
    assert "threadFeatures" not in captured[0]
    srv.tapped_hole("M3", 0, 0, 5, tap_drill_only=False)
    assert "allSizes" in captured[1]


# ---------------------------------------------------------------- holes and joints

@pytest.mark.parametrize("tool,args", [
    ("drill_hole", dict(diameter_mm=3, x_mm=10, y_mm=10, depth_mm=5)),
    ("tapped_hole", dict(thread_size="M3", x_mm=5, y_mm=5, depth_mm=5)),
])
def test_holes_start_at_the_body_top(srv, captured, tool, args):
    getattr(srv, tool)(**args)
    code = captured[0]
    assert "_top = body.boundingBox.maxPoint.z" in code
    assert "setByOffset(root.xYConstructionPlane" in code
    # sketching at z=0 and cutting toward -Z missed bodies built upward
    assert "sketches.add(root.xYConstructionPlane)" not in code


def test_joint_at_point_uses_sketch_points(srv, captured):
    srv.joint_at_point("A:1", 0, 0, 0, "B:1", 1, 1, 1)
    assert "sketchPoints.add" in captured[0]
    assert "constructionPoints" not in captured[0]
