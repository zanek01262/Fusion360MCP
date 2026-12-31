"""view_model / capture_views / set_view.

A live session (1.9.1) showed view_model('front') looking at a Y-up design
from underneath: the presets were fixed Z-up eye vectors. Views now go
through Fusion's ViewCube orientations. The fake viewport below behaves like
a Y-up design - 'front' looks along -Z with +Y up - so the tests check the
capture code reports and uses what the ViewCube gives, not a hard-coded axis."""
import contextlib
import io
import json
import math
from types import SimpleNamespace

import pytest


class Vec:
    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z

    def normalize(self):
        n = (self.x ** 2 + self.y ** 2 + self.z ** 2) ** 0.5
        self.x, self.y, self.z = self.x / n, self.y / n, self.z / n


class Pt(Vec):
    def vectorTo(self, o):
        return Vec(o.x - self.x, o.y - self.y, o.z - self.z)


# Fusion's ViewCube in a Y-up design: (eye direction from target, up)
Y_UP = {"FrontViewOrientation": ((0, 0, 1), (0, 1, 0)),
        "TopViewOrientation": ((0, 1, 0), (0, 0, -1)),
        "RightViewOrientation": ((1, 0, 0), (0, 1, 0)),
        "IsoTopRightViewOrientation": ((1, 1, 1), (0, 1, 0))}


class Camera:
    def __init__(self):
        self.eye, self.target, self.upVector = Pt(0, 0, 10), Pt(0, 0, 0), Vec(0, 1, 0)
        self.cameraType = "perspective"
        self.isSmoothTransition = True
        self.extents = self.viewExtents = None
        self.isFitView, self.turn_to = False, None
        self.perspectiveAngle = math.radians(22.62)      # Fusion's own default

    def copy(self):
        c = Camera()
        c.__dict__.update(self.__dict__)
        return c

    @property
    def viewOrientation(self):
        return None

    @viewOrientation.setter
    def viewOrientation(self, name):
        self.turn_to = name          # as live: eye and target do not change yet

    def setExtents(self, w, h):
        self.extents = (w, h)


class Viewport:
    def __init__(self, fail_on=None):
        self._cam, self.saved, self.fail_on = Camera(), [], fail_on
        self.pending, self.delay, self.fitted = None, 0, []

    def turn(self, name):
        d, u = Y_UP[name]
        c = self._cam
        c.target, c.eye, c.upVector = Pt(0, 0, 0), Pt(*(10 * v for v in d)), Vec(*u)

    def do_events(self):
        if self.pending:
            self.delay -= 1
            if self.delay <= 0:
                self.turn(self.pending)
                self.pending = None

    @property
    def camera(self):
        return self._cam.copy()        # Fusion hands out copies

    @camera.setter
    def camera(self, c):
        # Measured live: a ViewCube turn happens an event cycle or two later,
        # unless isFitView is set too; setting a plain camera cancels it.
        assert not c.isSmoothTransition, "an animated move is captured half way"
        retyped = c.cameraType != self._cam.cameraType
        self.fitted.append(c.isFitView)
        self._cam, self.pending = c.copy(), None
        self._cam.isSmoothTransition = True
        if retyped:                 # measured live: size and distance are lost
            d = c.target.vectorTo(c.eye)
            d.normalize()
            self._cam.extents = (0.4, 0.4)
            self._cam.eye = Pt(*(getattr(c.target, k) + 225 * getattr(d, k) for k in "xyz"))
        self._cam.turn_to, self._cam.isFitView = None, False
        if c.turn_to and c.isFitView:
            self.turn(c.turn_to)
        elif c.turn_to:
            self.pending, self.delay = c.turn_to, 2

    def fit(self):
        raise AssertionError("fit() animates for 0.55 s; use camera.isFitView")

    def refresh(self):
        pass

    def saveAsImageFile(self, path, w, h):
        if self.fail_on and self.fail_on in path:
            raise RuntimeError("viewport busy")
        with open(path, "wb") as f:
            f.write(b"PNG")
        self.saved.append((path, w, h))
        return True


class Body:
    def __init__(self, name, visible=True):
        self.name, self.isLightBulbOn = name, visible


def env(vp, bodies):
    comp = SimpleNamespace(bRepBodies=[b for b in bodies if not b.name.endswith("mesh")],
                           meshBodies=[b for b in bodies if b.name.endswith("mesh")])
    adsk = SimpleNamespace(
        doEvents=vp.do_events,
        core=SimpleNamespace(
            Point3D=SimpleNamespace(create=Pt), Vector3D=SimpleNamespace(create=Vec),
            ViewOrientations=SimpleNamespace(**{k: k for k in Y_UP}),
            CameraTypes=SimpleNamespace(OrthographicCameraType="ortho",
                                        PerspectiveCameraType="perspective")))
    return {"adsk": adsk, "app": SimpleNamespace(activeViewport=vp),
            "_require_design": lambda: SimpleNamespace(allComponents=[comp])}


def run(srv, tmp_path, vp, bodies, shots, projection="ortho", show=(), hide=(),
        restore=True):
    for i, s in enumerate(shots):
        s.setdefault("label", "v%d" % i)
        s["path"] = str(tmp_path / ("v%d.png" % i))
    code = srv._capture_program(shots, 800, 600, projection, list(show), list(hide),
                                restore, str(tmp_path / "warm.png"))
    out, err = io.StringIO(), None
    with contextlib.redirect_stdout(out):
        try:
            exec(compile(code, "<capture>", "exec"), env(vp, bodies))
        except Exception as e:
            err = e
    return out.getvalue(), err


def test_named_view_follows_the_designs_up_axis(srv, tmp_path):
    out, err = run(srv, tmp_path, Viewport(), [Body("Hook")], [{"orientation": "front"}])
    assert err is None
    assert "screenshot ok | looking along (0.00, 0.00, -1.00), up (0.00, 1.00, 0.00)" in out
    assert "ViewCube front" in out


def test_each_view_is_turned_to_before_it_is_captured(srv, tmp_path):
    """Live, 'front' was captured from the previous angle and 'right' came out
    as a second front view: the turn had not happened yet."""
    out, _ = run(srv, tmp_path, Viewport(), [Body("Hook")],
                 [{"orientation": o} for o in ("top", "front", "right", "iso")])
    assert [l.split("along ")[1].split(", up")[0] for l in out.splitlines() if "along" in l] == [
        "(0.00, -1.00, 0.00)", "(0.00, 0.00, -1.00)", "(-1.00, 0.00, 0.00)", "(-0.58, -0.58, -0.58)"]


def test_set_view_turns_at_once(srv, captured):
    srv.set_view("right")
    vp, out = Viewport(), io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(captured[0], env(vp, []))
    assert "looking along (-1.00, 0.00, 0.00)" in out.getvalue()


def test_explicit_view_defaults_up_to_the_design_axis(srv, tmp_path):
    vp = Viewport()
    out, _ = run(srv, tmp_path, vp, [Body("Hook")],
                 [{"eye": (8, 4, 20), "target": (8, 4, 0), "extent": 6.0}])
    assert "up (0.00, 1.00, 0.00) | explicit eye/target" in out
    assert vp.saved[-1][1:] == (800, 600)


def test_ortho_extent_and_warmup_capture(srv, tmp_path):
    vp = Viewport()
    run(srv, tmp_path, vp, [Body("Hook")], [{"orientation": "front", "extent": 10.0}],
        restore=False)
    assert vp._cam.cameraType == "ortho" and vp._cam.extents == (10.0, 7.5)
    assert vp.saved[0][0].endswith("warm.png")       # throwaway first capture


def seen_height(cam):
    """What a perspective camera shows at its target, from top to bottom."""
    d = cam.eye.vectorTo(cam.target)
    return 2 * math.hypot(d.x, d.y, d.z) * math.tan(cam.perspectiveAngle / 2)


def test_perspective_extent_sets_the_eye_distance(srv, tmp_path):
    """viewExtents does nothing on a perspective camera."""
    vp = Viewport()
    run(srv, tmp_path, vp, [Body("Hook")],
        [{"eye": (8, 4, 20), "target": (8, 4, 0), "extent": 6.0}],
        projection="perspective", restore=False)
    assert seen_height(vp._cam) == pytest.approx(4.5)        # 6 wide at 800 x 600
    assert (vp._cam.eye.x, vp._cam.eye.y) == (8, 4)          # same line of sight


@pytest.mark.parametrize("projection", ["ortho", "perspective"])
def test_zoom_shows_the_whole_radius(srv, tmp_path, projection):
    vp = Viewport()
    run(srv, tmp_path, vp, [Body("Hook")], [{"orientation": "front", "zoom": (1, 2, 3, 1.5)}],
        projection=projection, restore=False)
    tall = vp._cam.extents[1] if projection == "ortho" else seen_height(vp._cam)
    assert tall == pytest.approx(3.3)                        # 1.1 x the diameter
    assert (vp._cam.target.x, vp._cam.target.y, vp._cam.target.z) == (1, 2, 3)


def test_the_users_camera_comes_back_exactly(srv, tmp_path):
    vp = Viewport()                                          # a perspective viewport
    run(srv, tmp_path, vp, [Body("Hook")], [{"orientation": "top"}], projection="ortho")
    assert vp._cam.cameraType == "perspective"
    assert (vp._cam.eye.x, vp._cam.eye.y, vp._cam.eye.z) == (0, 0, 10)


def test_show_isolates_and_everything_is_restored(srv, tmp_path):
    bodies = [Body("Cleat hook"), Body("Organic mesh", visible=False), Body("Board")]
    vp = Viewport()
    seen = []
    real = vp.saveAsImageFile

    def spy(path, w, h):
        seen.append({b.name: b.isLightBulbOn for b in bodies})
        return real(path, w, h)
    vp.saveAsImageFile = spy
    cam0 = vp._cam
    out, _ = run(srv, tmp_path, vp, bodies, [{"orientation": "top"}],
                 show=["Organic mesh"])
    assert seen[-1] == {"Cleat hook": False, "Organic mesh": True, "Board": False}
    assert [b.isLightBulbOn for b in bodies] == [True, False, True]
    assert "marks the document modified" in out
    assert vp._cam.eye.__dict__ == cam0.eye.__dict__     # camera put back


def test_a_failing_shot_still_restores_visibility(srv, tmp_path):
    bodies = [Body("Cleat hook"), Body("Board")]
    out, err = run(srv, tmp_path, Viewport(fail_on="v1"), bodies,
                   [{"orientation": "front"}, {"orientation": "top"}], hide=["Board"])
    assert isinstance(err, RuntimeError)
    assert bodies[1].isLightBulbOn is True


def test_unknown_body_is_refused_before_anything_changes(srv, tmp_path):
    bodies = [Body("Cleat hook")]
    vp = Viewport()
    out, err = run(srv, tmp_path, vp, bodies, [{"orientation": "front"}], show=["Hook"])
    assert "no body named 'Hook'" in str(err) and "Cleat hook" in str(err)
    assert vp.saved == []


# ---------------------------------------------------------------- tool-level validation

@pytest.mark.parametrize("views,msg", [
    ("not json", "ERROR"),
    ("[]", "non-empty"),
    ('[{"orientation": "side"}]', "unknown orientation 'side'"),
    ('[{"eye": [0, 0, 1]}]', "give an 'orientation', or 'eye' and 'target'"),
    ('[{"eye": [1, 2, 3], "target": [1, 2, 3]}]', "same point"),
])
def test_capture_views_rejects_bad_input_without_touching_fusion(srv, captured, views, msg):
    res = srv.capture_views(views)
    assert isinstance(res, str) and msg in res and captured == []


def test_capture_views_converts_mm_and_returns_one_image_per_view(srv, monkeypatch):
    seen = {}

    def fake_run(shots, w, h, projection, show, hide, restore_camera):
        seen.update(shots=shots, projection=projection, restore=restore_camera, show=show)
        return "front: screenshot ok\nside: screenshot ok", [("front", b"A"), ("side", b"B")]
    monkeypatch.setattr(srv, "_run_capture", fake_run)
    res = srv.capture_views(json.dumps([
        {"orientation": "front"},
        {"eye": [80, 40, 200], "target": [80, 40, 0], "extent_mm": 60, "label": "side"}]),
        show="Cleat hook, Board")
    assert seen["shots"][1]["eye"] == (8.0, 4.0, 20.0) and seen["shots"][1]["extent"] == 6.0
    assert seen["projection"] == "ortho" and seen["restore"] is True
    assert seen["show"] == ["Cleat hook", "Board"]
    assert isinstance(res[0], str) and len(res) == 3
    assert all(isinstance(i, srv.Image) for i in res[1:])


def test_view_model_and_set_view_validate_orientation(srv, captured):
    with pytest.raises(RuntimeError, match="unknown orientation"):
        srv.view_model("side")
    with pytest.raises(RuntimeError, match="projection"):
        srv.view_model("front", projection="fisheye")
    assert srv.set_view("side").startswith("ERROR") and captured == []


def test_an_incomplete_zoom_is_refused_not_ignored(srv, captured):
    with pytest.raises(RuntimeError, match="zoom needs all"):
        srv.view_model("front", zoom_x_mm=1, zoom_y_mm=2, zoom_z_mm=3)
    assert captured == []


# ---------------------------------------------------------------- speed

@pytest.mark.parametrize("projection", ["ortho", "perspective"])
@pytest.mark.parametrize("shot", [
    {"orientation": "front"}, {"eye": (8, 4, 20), "target": (8, 4, 0)}])
def test_a_shot_without_an_extent_is_fitted_by_its_camera(srv, tmp_path, shot, projection):
    """vp.fit() took 0.55 s of every picture. isFitView gives the same pixels."""
    vp = Viewport()
    _, err = run(srv, tmp_path, vp, [Body("Hook")], [dict(shot)], projection, restore=False)
    assert err is None and vp.fitted[-1] is True


def test_a_shot_with_an_extent_is_not_refitted(srv, tmp_path):
    vp = Viewport()
    run(srv, tmp_path, vp, [Body("Hook")],
        [{"eye": (8, 4, 20), "target": (8, 4, 0), "extent": 6.0}], restore=False)
    assert vp.fitted[-1] is False and vp._cam.extents == (6.0, 4.5)
