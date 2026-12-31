"""import_mesh, export_stl (by name, mesh bodies, binary) and export_f3d.

A live session imported a generated STL twelve times with the same
hand-written snippet - delete the old mesh's two timeline items by name,
base feature, meshBodies.add, rename, restore visibility - and exported STLs
and .f3d backups by hand five times. These fakes follow what that snippet
relied on: an import adds the base feature AND an auto-named 'Base Mesh
Feature' item to the timeline, and a timeline item's name is its feature's."""
import contextlib
import io
import itertools
import os
import struct
import xml.etree.ElementTree as ET
import zipfile
from types import SimpleNamespace

import pytest

_tok = itertools.count(1)


class Entity:
    def __init__(self, tl, name, on_delete=None):
        self.tl, self.name, self.on_delete = tl, name, on_delete
        self.entityToken = "t%d" % next(_tok)

    def deleteMe(self):
        self.tl.items = [i for i in self.tl.items if i.entity is not self]
        if self.on_delete:
            self.on_delete()


class Item:                         # a timeline item's name is its feature's name
    def __init__(self, entity):
        self.entity = entity

    @property
    def name(self):
        return self.entity.name

    @name.setter
    def name(self, v):
        self.entity.name = v


class Timeline:
    def __init__(self):
        self.items = []

    @property
    def count(self):
        return len(self.items)

    def item(self, i):
        return self.items[i]

    def add(self, name, on_delete=None):
        e = Entity(self, name, on_delete)
        self.items.append(Item(e))
        return e


class Mesh:
    def __init__(self, name="Body1", visible=True):
        self.name, self.isLightBulbOn = name, visible
        self.boundingBox = SimpleNamespace(minPoint=SimpleNamespace(x=0, y=0, z=-1.27),
                                           maxPoint=SimpleNamespace(x=17.0, y=17.9, z=1.27))
        self.displayMesh = SimpleNamespace(triangleCount=348984)


class Meshes(list):
    def __init__(self, tl, parametric):
        super().__init__()
        self.tl, self.parametric, self.calls = tl, parametric, []
        self.reject = None              # "raise" or "nothing": a bad file

    @property
    def count(self):
        return len(self)

    def item(self, i):
        return self[i]

    def add(self, path, units, bf=None):
        self.calls.append((path, units, bf is not None))
        if self.reject:
            if self.reject == "raise":
                raise RuntimeError("3 : not a valid mesh")
            return None
        m = Mesh()
        self.append(m)
        if self.parametric:
            self.tl.add("Base Mesh Feature1", on_delete=lambda: self.remove(m))
        return [m]


def env(parametric=True):
    tl = Timeline()
    meshes = Meshes(tl, parametric)
    host = SimpleNamespace(meshBodies=meshes, features=SimpleNamespace(
        baseFeatures=SimpleNamespace(add=lambda: BaseFeature(tl))))

    class Design:
        designType = "param" if parametric else "direct"

        @property
        def timeline(self):
            if not parametric:
                raise RuntimeError("direct-modelling designs have no timeline")
            return tl
    design = Design()
    adsk = SimpleNamespace(fusion=SimpleNamespace(
        MeshUnits=SimpleNamespace(MillimeterMeshUnit="mm-unit", InchMeshUnit="in-unit"),
        DesignTypes=SimpleNamespace(ParametricDesignType="param")))
    ns = {"adsk": adsk, "_require_design": lambda: design, "find_component": lambda cn: host}
    return ns, tl, meshes


class BaseFeature:
    def __init__(self, tl):
        self.ent = tl.add("Base Feature1")

    def deleteMe(self):
        self.ent.deleteMe()

    def startEdit(self):
        pass

    def finishEdit(self):
        pass

    @property
    def name(self):
        return self.ent.name

    @name.setter
    def name(self, v):
        self.ent.name = v


def run(code, ns):
    out, err = io.StringIO(), None
    with contextlib.redirect_stdout(out):
        try:
            exec(compile(code, "<gen>", "exec"), ns)
        except Exception as e:
            err = e
    return out.getvalue(), err


@pytest.fixture
def stl(tmp_path):
    p = tmp_path / "organic_hook.stl"
    p.write_bytes(b"solid x")
    return str(p)


def imp(srv, captured, **kw):
    captured.clear()
    res = srv.import_mesh(**kw)
    return captured[0] if captured else res


# ---------------------------------------------------------------- import_mesh

def test_import_names_both_timeline_items_and_the_body(srv, captured, stl):
    ns, tl, meshes = env()
    out, err = run(imp(srv, captured, filepath=stl, name="Organic hook"), ns)
    assert err is None
    assert [i.name for i in tl.items] == ["Organic hook (mesh)", "Organic hook mesh"]
    assert [m.name for m in meshes] == ["Organic hook"]
    assert meshes.calls == [(stl, "mm-unit", True)]
    assert "imported 'Organic hook': 348984 triangle(s) | 170.0 x 179.0 x 25.4 mm" in out


def test_reimport_replaces_and_keeps_visibility(srv, captured, stl):
    ns, tl, meshes = env()
    run(imp(srv, captured, filepath=stl, name="Organic hook"), ns)
    meshes[0].isLightBulbOn = False                      # user had it hidden
    out, err = run(imp(srv, captured, filepath=stl, name="Organic hook"), ns)
    assert err is None
    assert [i.name for i in tl.items] == ["Organic hook (mesh)", "Organic hook mesh"]
    assert len(meshes) == 1 and meshes[0].isLightBulbOn is False
    assert "replaced the previous import" in out


def test_visible_overrides_and_units_are_passed(srv, captured, stl):
    ns, tl, meshes = env()
    out, _ = run(imp(srv, captured, filepath=stl, name="Part", units="in", visible=False), ns)
    assert meshes.calls[0][1] == "in-unit" and meshes[0].isLightBulbOn is False


def test_a_same_named_mesh_from_elsewhere_is_kept_and_reported(srv, captured, stl):
    ns, tl, meshes = env()
    meshes.append(Mesh("Organic hook"))                  # not imported by the tool
    out, _ = run(imp(srv, captured, filepath=stl, name="Organic hook"), ns)
    assert "were not imported by this tool" in out and len(meshes) == 2


def test_direct_modelling_design_uses_no_base_feature(srv, captured, stl):
    ns, tl, meshes = env(parametric=False)
    out, err = run(imp(srv, captured, filepath=stl, name="Scan"), ns)
    assert err is None and meshes.calls == [(stl, "mm-unit", False)]


@pytest.mark.parametrize("how", ["raise", "nothing"])
def test_a_bad_file_does_not_cost_the_mesh_it_would_have_replaced(srv, captured, stl, how):
    """The old mesh used to be deleted before the new file was even read."""
    ns, tl, meshes = env()
    run(imp(srv, captured, filepath=stl, name="Organic hook"), ns)
    old = meshes[0]
    meshes.reject = how
    _, err = run(imp(srv, captured, filepath=stl, name="Organic hook"), ns)
    assert err is not None
    assert list(meshes) == [old]
    # and no empty base feature is left behind
    assert [i.name for i in tl.items] == ["Organic hook (mesh)", "Organic hook mesh"]


def test_a_same_named_import_in_another_component_is_untouched(srv, captured, stl):
    ns, tl, meshes = env()
    run(imp(srv, captured, filepath=stl, name="Lid"), ns)
    for it in tl.items:
        it.entity.parentComponent = "component A"
    run(imp(srv, captured, filepath=stl, name="Lid"), ns)     # into another component
    assert [i.name for i in tl.items] == ["Lid (mesh)", "Lid mesh"] * 2


def test_missing_file_and_bad_arguments(srv, captured, tmp_path):
    ns, *_ = env()
    _, err = run(imp(srv, captured, filepath=str(tmp_path / "nope.stl"), name="X"), ns)
    assert "mesh file not found" in str(err)
    assert imp(srv, captured, filepath="a.stl", name="X", units="furlong").startswith("ERROR")
    assert imp(srv, captured, filepath="a.stl", name="").startswith("ERROR")


# ---------------------------------------------------------------- exports
# What Fusion's own exporter did with single bodies, measured live (2707.1.38):
# execute() returned True every time, while every STL quality gave the same file,
# a visible mesh body was added to the solid asked for, a mesh body gave no file
# and a hidden solid an empty one. The tools therefore write the file themselves,
# and the design in these fakes has NO exportManager for them to use.

CUBE = [((0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 0, 0)), ((0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)),
        ((0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)), ((0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0)),
        ((0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0)), ((1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1))]


class Solid:
    """A 10 mm cube. As in Fusion each face brings its own copy of its corners."""

    def __init__(self, name, faces=CUBE, visible=True):
        self.name, self.faces, self.isVisible, self.calcs = name, faces, visible, []
        self.parentComponent = SimpleNamespace(name="Root")
        self.meshManager = SimpleNamespace(createMeshCalculator=self._calc)

    def _calc(self):
        nodes = [c for f in self.faces for p in f for c in p]
        idx = [4 * i + k for i in range(len(self.faces)) for k in (0, 1, 2, 0, 2, 3)]
        c = SimpleNamespace(calculate=lambda: SimpleNamespace(
            nodeCoordinatesAsDouble=nodes, nodeIndices=idx))
        self.calcs.append(c)
        return c

    def createForAssemblyContext(self, occ):
        return SimpleNamespace(isVisible=self.isVisible and occ.isVisible)


class MeshBody(Mesh):
    """The same cube: one face as two triangles, four as quads, one a polygon."""

    def __init__(self, name, visible=True):
        super().__init__(name, visible)
        self.isVisible = visible
        self.parentComponent = SimpleNamespace(name="Root")
        pts = sorted({p for f in CUBE for p in f})
        n = [[pts.index(p) for p in f] for f in CUBE]
        a = n[0]
        self.mesh = SimpleNamespace(
            nodeCoordinatesAsDouble=[c for p in pts for c in p],
            triangleNodeIndices=[a[0], a[1], a[2], a[0], a[2], a[3]],
            quadCount=4, quadNodeIndices=[i for f in n[1:5] for i in f],
            polygonCount=1, polygonNodeIndices=n[5], nodeCountPerPolygon=[4])

    createForAssemblyContext = Solid.createForAssemblyContext


class Bodies(list):
    def item(self, i):              # Fusion: null for an index that does not exist
        return self[i] if 0 <= i < len(self) else None


def export_env(bodies, meshes, occurrences=()):
    root = SimpleNamespace(bRepBodies=Bodies(bodies), meshBodies=meshes,
                           allOccurrences=list(occurrences))
    design = SimpleNamespace(rootComponent=root,
                             allComponents=[root] + [o.component for o in occurrences])
    adsk = SimpleNamespace(fusion=SimpleNamespace(
        MeshBody=SimpleNamespace(cast=lambda b: b if isinstance(b, Mesh) else None)))
    return {"adsk": adsk, "_require_design": lambda: design}


def export(srv, captured, tool, ns, *a, **kw):
    captured.clear()
    res = getattr(srv, tool)(*a, **kw)
    assert captured, res
    return run(captured[0], ns)


def read_stl(path):
    b = open(path, "rb").read()
    if b.startswith(b"solid"):
        v = [tuple(map(float, ln.split()[1:])) for ln in b.decode().splitlines()
             if ln.startswith("vertex")]
        return [v[i:i + 3] for i in range(0, len(v), 3)]
    n, = struct.unpack("<I", b[80:84])
    assert len(b) == 84 + 50 * n
    f = [struct.unpack("<12f", b[84 + 50 * i:132 + 50 * i]) for i in range(n)]
    return [[q[3:6], q[6:9], q[9:12]] for q in f]


CORE = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"


def read_3mf(path):
    """name -> (corner points, triangles)"""
    with zipfile.ZipFile(path) as z:
        assert {"[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"} == set(z.namelist())
        for n in z.namelist():
            ET.fromstring(z.read(n))
        model = ET.fromstring(z.read("3D/3dmodel.model"))
    assert model.get("unit") == "millimeter"
    objects = list(model.iter(CORE + "object"))
    assert [i.get("objectid") for i in model.iter(CORE + "item")] == [o.get("id") for o in objects]
    out = {}
    for o in objects:
        v = [tuple(float(p.get(c)) for c in "xyz") for p in o.iter(CORE + "vertex")]
        out[o.get("name")] = v, [[v[int(f.get(k))] for k in ("v1", "v2", "v3")]
                                 for f in o.iter(CORE + "triangle")]
    return out


def volume(tris):               # positive only when every triangle faces outwards
    return sum(a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0])
               + a[2] * (b[0] * c[1] - b[1] * c[0]) for a, b, c in tris) / 6


@pytest.mark.parametrize("binary", [True, False])
@pytest.mark.parametrize("body", [Solid("Hook"), MeshBody("Hook")], ids=["solid", "mesh"])
def test_stl_holds_the_whole_body_in_mm(srv, captured, tmp_path, body, binary):
    mesh = isinstance(body, Mesh)
    ns = export_env([] if mesh else [body], [body] if mesh else [])
    path = str(tmp_path / "o.stl")
    out, err = export(srv, captured, "export_stl", ns, path, body_name="Hook", binary=binary)
    assert err is None and "CONFIRMED: exported STL" in out and "12 triangles" in out
    assert "watertight" not in out
    tris = read_stl(path)
    assert len(tris) == 12 and volume(tris) == pytest.approx(1000)


def test_stl_holds_only_the_body_asked_for(srv, captured, tmp_path):
    """Fusion added a visible mesh body to the file of the solid."""
    ns = export_env([Solid("Cleat hook")], [MeshBody("Organic hook")])
    path = str(tmp_path / "s.stl")
    export(srv, captured, "export_stl", ns, path, body_name="Cleat hook")
    assert len(read_stl(path)) == 12


@pytest.mark.parametrize("tool,path", [("export_stl", "s.stl"), ("export_3mf", "s.3mf")])
def test_quality_and_tolerance_reach_the_mesher(srv, captured, tmp_path, tool, path):
    seen = {}
    for kw in ({"quality": "low"}, {"quality": "medium"}, {"quality": "high"},
               {"tolerance_mm": 0.02}):
        body = Solid("Hook", visible=False)         # hidden bodies export too
        out, err = export(srv, captured, tool, export_env([body], []),
                          str(tmp_path / path), body_name="Hook", **kw)
        assert err is None and "CONFIRMED" in out
        calc, = body.calcs
        seen[str(list(kw.values())[0])] = round(calc.surfaceTolerance * 10, 6), calc.maxNormalDeviation
    # mm, and DEGREES: 15 degrees given in radians meshed everything 60x too fine
    assert seen == {"low": (0.1, 30.0), "medium": (0.03, 15.0), "high": (0.01, 10.0),
                    "0.02": (0.02, 15.0)}


@pytest.mark.parametrize("tool,path", [("export_stl", "s.stl"), ("export_3mf", "s.3mf")])
def test_exporting_again_at_once_is_not_a_failure(srv, captured, tmp_path, monkeypatch, tool, path):
    """Two exports within one tick of the file clock leave the same time stamp;
    the second was reported as EXPORT FAILED (seen on GitHub's Windows machines)."""
    path, real = str(tmp_path / path), os.stat
    monkeypatch.setattr(os, "stat", lambda p, *a, **kw: SimpleNamespace(st_mtime_ns=5, st_size=real(p).st_size)
                        if p == path else real(p, *a, **kw))
    for _ in range(2):
        out, err = export(srv, captured, tool, export_env([Solid("Hook")], []), path, body_name="Hook")
        assert err is None and "CONFIRMED" in out and "FAILED" not in out


def test_3mf_shares_corner_points_and_keeps_the_name(srv, captured, tmp_path):
    """24 loose corners instead of 8 shared ones is a pile of triangles to a slicer."""
    path = str(tmp_path / "o.3mf")
    out, err = export(srv, captured, "export_3mf", export_env([Solid('Hook <1> & "co"')], []),
                      path, 'Hook <1> & "co"')
    assert err is None and "CONFIRMED: exported 3MF" in out
    (name, (points, tris)), = read_3mf(path).items()
    assert name == 'Hook <1> & "co"' and len(points) == 8 and volume(tris) == pytest.approx(1000)


def test_3mf_of_a_design_has_every_visible_body_in_place(srv, captured, tmp_path):
    def occ(body, m, visible=True):
        bodies = [body, Solid("Off too", visible=False)]
        return SimpleNamespace(isVisible=visible, name="Part:1", transform2=SimpleNamespace(asArray=lambda: m),
                               component=SimpleNamespace(bRepBodies=bodies, meshBodies=[]))
    turned = (0, -1, 0, 5, 1, 0, 0, 0, 0, 0, 1, 2, 0, 0, 0, 1)       # 90 deg about Z; cm
    plain = (1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)
    ns = export_env([Solid("Base"), Solid("Hidden", visible=False)], [MeshBody("Skin")],
                    [occ(Solid("Arm"), turned), occ(Solid("Off"), plain, visible=False)])
    path = str(tmp_path / "all.3mf")
    out, err = export(srv, captured, "export_3mf", ns, path)
    assert err is None and "3 object(s), 36 triangles" in out and "CONFIRMED" in out
    got = read_3mf(path)
    assert sorted(got) == ["Arm", "Base", "Skin"]
    points, tris = got["Arm"]
    assert [(min(c), max(c)) for c in zip(*points)] == [(40, 50), (0, 10), (20, 30)]
    assert volume(tris) == pytest.approx(1000)


def test_an_open_body_is_reported(srv, captured, tmp_path):
    out, _ = export(srv, captured, "export_stl", export_env([Solid("Shell", CUBE[:5])], []),
                    str(tmp_path / "s.stl"), body_name="Shell")
    assert "WARNING" in out and "not watertight - 4 open edge(s)" in out


def test_an_export_without_triangles_is_not_confirmed(srv, captured, tmp_path):
    for tool, name in (("export_stl", "s.stl"), ("export_3mf", "s.3mf")):
        out, _ = export(srv, captured, tool, export_env([Solid("Empty", [])], []),
                        str(tmp_path / name), body_name="Empty")
        assert "CONFIRMED" not in out and "EXPORT FAILED" in out
    _, err = export(srv, captured, "export_3mf", export_env([Solid("Base", visible=False)], []),
                    str(tmp_path / "n.3mf"))
    assert "no body of the design is visible" in str(err) and not (tmp_path / "n.3mf").exists()


def test_export_unknown_name_lists_bodies(srv, captured, tmp_path):
    ns = export_env([Solid("Cleat hook")], [MeshBody("Organic hook")])
    _, err = export(srv, captured, "export_stl", ns, str(tmp_path / "x.stl"), body_name="Hook")
    assert "no body named 'Hook'" in str(err) and "Organic hook" in str(err)
    _, err = export(srv, captured, "export_stl", ns, str(tmp_path / "x.stl"), body_index=4)
    assert "no body 4" in str(err)


def test_export_arguments_are_checked(srv, captured):
    captured.clear()
    for tool, args in (("export_stl", dict(filepath="a.3mf")), ("export_3mf", dict(filepath="a.stl")),
                       ("export_3mf", dict(filepath="a.3mf", quality="ultra")),
                       ("export_stl", dict(filepath="a.stl", tolerance_mm=0)),
                       ("export_stl", dict(filepath="a.stl", tolerance_mm=float("nan")))):
        assert getattr(srv, tool)(**args).startswith("ERROR"), args
    assert captured == []


def test_export_f3d_is_confirmed_only_when_written(srv, captured, tmp_path):
    path = str(tmp_path / "backup.f3d")

    def execute(p):
        with open(p, "wb") as f:
            f.write(b"data")
        return True
    ns = {"_require_design": lambda: SimpleNamespace(exportManager=SimpleNamespace(
        createFusionArchiveExportOptions=lambda p: p, execute=execute))}
    captured.clear()
    srv.export_f3d(path)
    out, err = run(captured[0], ns)
    assert err is None and "CONFIRMED: exported F3D" in out and os.path.getsize(path) > 0
