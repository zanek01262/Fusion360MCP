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

class Options:
    def __init__(self, geometry, path):
        self.geometry, self.path = geometry, path
        self.meshRefinement = None
        self.isBinaryFormat = None
        self.sendToPrintUtility = True


def export_env(bodies, meshes):
    made = []

    def execute(opts):
        with open(opts.path, "wb") as f:
            f.write(b"data")
        made.append(opts)
        return True
    em = SimpleNamespace(createSTLExportOptions=lambda g, p: Options(g, p),
                         createFusionArchiveExportOptions=lambda p: Options(None, p),
                         execute=execute)
    comp = SimpleNamespace(bRepBodies=bodies, meshBodies=meshes)
    design = SimpleNamespace(allComponents=[comp], exportManager=em,
                             rootComponent=SimpleNamespace(bRepBodies=SimpleNamespace(
                                 item=lambda i: bodies[i])))
    adsk = SimpleNamespace(fusion=SimpleNamespace(
        MeshBody=SimpleNamespace(cast=lambda b: b if isinstance(b, Mesh) else None),
        MeshRefinementSettings=SimpleNamespace(MeshRefinementHigh="high",
                                               MeshRefinementMedium="medium")))
    return {"adsk": adsk, "_require_design": lambda: design}, made


def test_export_stl_by_name_finds_mesh_bodies_and_writes_binary(srv, captured, tmp_path):
    solid = SimpleNamespace(name="Cleat hook")
    organic = Mesh("Organic hook")
    ns, made = export_env([solid], [organic])
    captured.clear()
    srv.export_stl(str(tmp_path / "o.stl"), body_name="Organic hook")
    out, err = run(captured[0], ns)
    assert err is None and "CONFIRMED: exported STL" in out
    (o,) = made
    assert o.geometry is organic and o.isBinaryFormat is True
    assert o.sendToPrintUtility is False and o.meshRefinement is None   # mesh: no refinement


def test_export_stl_by_name_for_a_solid_sets_refinement(srv, captured, tmp_path):
    solid = SimpleNamespace(name="Cleat hook")
    ns, made = export_env([solid], [])
    captured.clear()
    srv.export_stl(str(tmp_path / "s.stl"), body_name="Cleat hook", quality="high")
    out, _ = run(captured[0], ns)
    assert made[0].geometry is solid and made[0].meshRefinement == "high"


def test_export_stl_unknown_name_lists_bodies(srv, captured, tmp_path):
    ns, made = export_env([SimpleNamespace(name="Cleat hook")], [Mesh("Organic hook")])
    captured.clear()
    srv.export_stl(str(tmp_path / "x.stl"), body_name="Hook")
    _, err = run(captured[0], ns)
    assert "no body named 'Hook'" in str(err) and "Organic hook" in str(err) and made == []


def test_export_f3d_is_confirmed_only_when_written(srv, captured, tmp_path):
    ns, made = export_env([], [])
    path = str(tmp_path / "backup.f3d")
    captured.clear()
    srv.export_f3d(path)
    out, err = run(captured[0], ns)
    assert err is None and "CONFIRMED: exported F3D" in out and os.path.getsize(path) > 0
