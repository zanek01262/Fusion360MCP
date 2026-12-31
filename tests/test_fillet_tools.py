"""fillet_edges_smart, executed against a fake body.

Its search loop had only ever been compiled, never run. Three of its promises
were not kept: a fillet that changes nothing was RESOLVED and left in the
timeline (ALREADY TANGENT was unreachable), a radius under the floor was never
tried, and a floor of 0 looped forever on Fusion's main thread."""
import contextlib
import io
from types import SimpleNamespace

import pytest

from conftest import volume_of


class Collection(list):
    @property
    def count(self):
        return len(self)

    def item(self, i):
        return self[i]

    def add(self, x):
        self.append(x)


class Edge:
    def __init__(self, tid, length=5.0):
        self.tempId, self.length = tid, length
        self.faces = Collection(["f1", "f2"])
        self.startVertex = SimpleNamespace(geometry=SimpleNamespace(x=0, y=0, z=0))
        self.endVertex = SimpleNamespace(geometry=SimpleNamespace(x=0, y=0, z=1))


class Model:
    """`works(r_mm, chain)` -> volume removed in mm^3, or raises."""

    def __init__(self, works, edges=(7, 8)):
        self.works, self.tried, self.volume, self.isValid = works, [], 100.0, True
        self.name, self.faces = "Body1", []
        self.edges = [Edge(t) for t in edges]
        self.boundingBox = SimpleNamespace(minPoint=SimpleNamespace(x=0, y=0, z=0),
                                           maxPoint=SimpleNamespace(x=5, y=5, z=1))
        self.features = []

    def findEntityByToken(self, token):
        return [f for f in self.faces if f.entityToken == token]

    def findByTempId(self, tid):
        if tid == 99:
            return [SimpleNamespace(area=1.0)]        # a face, not an edge
        hits = [e for e in self.edges if e.tempId == tid]
        if not hits:                                  # live Fusion raises
            raise RuntimeError("3 : invalid argument tempId")
        return hits

    # --- filletFeatures
    def createInput(self):
        inp = SimpleNamespace()
        inp.addConstantRadiusEdgeSet = lambda edges, r, chain: inp.__dict__.update(
            edges=edges, r=round(r * 10, 4), chain=chain)
        return inp

    def add(self, inp):
        self.tried.append((inp.r, inp.chain))
        assert len(self.tried) < 100, "endless search"
        faces = self.faces
        removed = self.works(inp.r, inp.chain) / 1000.0
        self.volume -= removed

        def undo():
            self.volume += removed
            self.faces = faces
            self.features.remove(item)
        item = SimpleNamespace(entity=SimpleNamespace(deleteMe=undo))
        self.features.append(item)


class Timeline:
    def __init__(self, features):
        self.features = features

    @property
    def markerPosition(self):
        return len(self.features)

    @property
    def count(self):
        return len(self.features)

    def item(self, i):
        return self.features[i]


def run(srv, captured, model, **kw):
    captured.clear()
    res = srv.fillet_edges_smart(**kw)
    if not captured:
        return res
    timeline = Timeline(model.features)
    host = SimpleNamespace(bRepBodies=Collection([model]),
                           features=SimpleNamespace(filletFeatures=model))
    design = SimpleNamespace(rootComponent=host, timeline=timeline,
                             findEntityByToken=model.findEntityByToken)
    adsk = SimpleNamespace(core=SimpleNamespace(
        ObjectCollection=SimpleNamespace(create=Collection),
        ValueInput=SimpleNamespace(createByReal=lambda v: v)))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(captured[0], "<smart>", "exec"),
             {"adsk": adsk, "_require_design": lambda: design,
              "find_component": lambda cn: host, "volume_of": volume_of})
    return out.getvalue()


def normal(r, chain):                # a 90-degree edge, 2 x 50 mm
    return 0.2146 * r * r * 100


def fails(r, chain):
    raise RuntimeError("ASM_BL_END_TOO_CMPLX")


def test_an_ordinary_fillet_resolves_at_the_requested_radius(srv, captured):
    m = Model(normal)
    out = run(srv, captured, m, radius_mm=2)
    assert "RESOLVED: radius=2.00mm tangent_chain=True" in out
    assert m.tried == [(2.0, True)] and len(m.features) == 1


def test_an_overshoot_is_rolled_back(srv, captured):
    m = Model(lambda r, chain: normal(r, chain) * (20 if chain else 1))
    out = run(srv, captured, m, radius_mm=2)
    assert "VOLUME OVERSHOOT" in out and "tangent_chain=False" in out
    assert len(m.features) == 1


def small_faces(m, works, after):
    """Two 15 mm^2 faces; the fillet at r=2 leaves the ones `after` returns."""
    face = lambda token, tid: SimpleNamespace(entityToken=token, tempId=tid,
                                              area=0.15, isValid=True)
    m.faces = [face("A", 1), face("B", 2)]

    def step(r, chain):
        if r == 2.0:
            m.faces = after(face)
        return works(r, chain)
    m.works = step
    return m


def test_a_trimmed_face_is_not_a_consumed_one(srv, captured):
    """Live, a 5 x 5 x 3 mm plate: trimmed faces come back with a new tempId."""
    m = small_faces(Model(normal), normal, lambda face: [face("A", 26), face("B", 27)])
    out = run(srv, captured, m, radius_mm=2)
    assert "RESOLVED: radius=2.00mm" in out and "CONSUMED" not in out
    assert "0 face(s) removed" in out


def test_a_face_that_is_gone_is_still_caught(srv, captured):
    m = small_faces(Model(normal), normal, lambda face: [face("A", 1)])
    out = run(srv, captured, m, radius_mm=2, min_radius_mm=2)
    assert "CONSUMED 1 small face(s)" in out and "RESOLVED" not in out
    assert m.features == []


def test_zero_change_is_already_tangent_and_leaves_no_feature(srv, captured):
    m = Model(lambda r, chain: 0.0)
    out = run(srv, captured, m, radius_mm=1)
    assert "ALREADY TANGENT" in out and "RESOLVED" not in out
    assert m.features == []


def test_the_search_ends_on_the_floor(srv, captured):
    m = Model(fails)
    out = run(srv, captured, m, radius_mm=2, min_radius_mm=0.2)
    assert [r for r, chain in m.tried if chain] == [2.0, 1.0, 0.5, 0.25, 0.2]
    assert "NO WORKING CONFIGURATION down to 0.20mm" in out


def test_a_radius_below_the_floor_is_still_tried(srv, captured):
    m = Model(normal)
    out = run(srv, captured, m, radius_mm=0.15)        # default floor: 0.2
    assert m.tried == [(0.15, True)] and "RESOLVED" in out


@pytest.mark.parametrize("kw", [dict(radius_mm=1, min_radius_mm=0), dict(radius_mm=0)])
def test_a_floor_of_zero_is_refused(srv, captured, kw):
    assert srv.fillet_edges_smart(**kw).startswith("ERROR") and captured == []


@pytest.mark.parametrize("ids", ["7,42", "7,99"])        # gone / not an edge
def test_a_stale_tempid_stops_it_instead_of_filleting_the_rest(srv, captured, ids):
    m = Model(normal)
    with pytest.raises(RuntimeError, match="nothing was filleted"):
        run(srv, captured, m, radius_mm=1, edge_tempids=ids)
    assert m.tried == []


def test_no_matching_edges_is_one_clear_error(srv, captured):
    m = Model(normal, edges=())
    out = run(srv, captured, m, radius_mm=1, which="top")
    assert out.count("no edges selected") == 1 and "ERROR" in out
    assert "NO WORKING CONFIGURATION" not in out
