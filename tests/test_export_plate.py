"""export_plate: parts turned onto their best side, laid out, and written for the slicer."""
import math
import os
import zipfile
from types import SimpleNamespace as NS
from xml.etree import ElementTree as ET

import numpy as np
import pytest

import fusion_mesh as fm
from shapes import box, mesh, prism, tube
from test_melt_join import Solid, fusion  # noqa: F401  (a fixture)
from test_mesh_export import CORE, volume

BED = (220.0, 220.0, 250.0)
TABLE = [(-5, 0), (5, 0), (5, 20), (20, 20), (20, 25), (-20, 25), (-20, 20), (-5, 20)]


def read(path):
    """[(name, triangles where they lie on the bed), ...], one for every copy"""
    with zipfile.ZipFile(path) as z:
        assert {"[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"} == set(z.namelist())
        for n in z.namelist():
            ET.fromstring(z.read(n))
        model = ET.fromstring(z.read("3D/3dmodel.model"))
    assert model.get("unit") == "millimeter"
    objects, out = {}, []
    for o in model.iter(CORE + "object"):
        v = np.array([[float(p.get(c)) for c in "xyz"] for p in o.iter(CORE + "vertex")])
        objects[o.get("id")] = o.get("name"), v, [[int(f.get(k)) for k in ("v1", "v2", "v3")]
                                                  for f in o.iter(CORE + "triangle")]
    for i in model.iter(CORE + "item"):
        m = [float(c) for c in i.get("transform").split()]
        assert m[:9] == [1, 0, 0, 0, 1, 0, 0, 0, 1]
        name, v, t = objects[i.get("objectid")]
        out.append((name, (v + m[9:])[np.array(t)]))
    assert len(objects) <= len(out)
    return out


def check(path, gap, bed=BED):
    """every part on the bed, and none nearer to another than the gap"""
    parts = read(path)
    rooms = [(t.reshape(-1, 3).min(0), t.reshape(-1, 3).max(0)) for _n, t in parts]
    for lo, hi in rooms:
        assert lo[2] == pytest.approx(0, abs=1e-4) and (lo >= -1e-3).all() and (hi <= np.array(bed) + 1e-3).all()
    for i, (lo, hi) in enumerate(rooms):
        for lo2, hi2 in rooms[:i]:
            assert max((lo2 - hi)[:2].max(), (lo - hi2)[:2].max()) >= gap - 1e-3
    return parts, rooms


def plates(tmp_path, bodies, parts=None, up="z", bed=BED, gap=5.0):
    head = {"up": up, "bodies": [dict(name=n, body=n.split("/")[-1].split(" #")[0], kind="solid", mesh=mesh(s))
                                 for n, s in bodies]}
    path = str(tmp_path / "p.3mf")
    return fm.export_plates(head, path, bed, 45.0, gap, parts or {}), path


# ---------------------------------------------------------------- the layout
@pytest.mark.parametrize("seed", range(6))
def test_nothing_overlaps_and_nothing_hangs_over(seed):
    rng = np.random.default_rng(seed)
    flat = rng.uniform(5, 90, (40, 2))
    sizes = [[(w, d), (d, w)] for w, d in flat.tolist()]
    spots = fm.pack(sizes, BED, 4.0)
    rooms = {}
    for (n, k, x, y), s in zip(spots, sizes):
        w, d = s[k]
        assert x >= -1e-6 and y >= -1e-6 and x + w <= 220 + 1e-6 and y + d <= 220 + 1e-6
        for a, b, c, e in rooms.get(n, []):
            assert max(a - x - w, x - c, b - y - d, y - e) >= 4 - 1e-6
        rooms.setdefault(n, []).append((x, y, x + w, y + d))
    assert sorted(rooms) == list(range(len(rooms)))
    # no more plates than twice the area needs, and every plate centred
    assert len(rooms) <= math.ceil(2 * (flat + 4).prod(1).sum() / 220 ** 2)
    for r in rooms.values():
        r = np.array(r)
        assert r[:, 0].min() + r[:, 2].max() == pytest.approx(220) and r[:, 1].min() + r[:, 3].max() == pytest.approx(220)


def test_a_full_bed():
    sixteen = fm.pack([[(50, 50)]] * 16, BED, 6.0)
    assert {s[0] for s in sixteen} == {0} and len({s[2:] for s in sixteen}) == 16
    assert {s[0] for s in fm.pack([[(50, 50)]] * 17, BED, 6.0)} == {0, 1}
    assert fm.pack([[(220, 220)]], BED, 50.0) == [(0, 0, pytest.approx(0), pytest.approx(0))]


# ---------------------------------------------------------------- the files
def test_every_part_lies_on_its_best_side(tmp_path):
    text, path = plates(tmp_path, [("Table", prism(TABLE, 40)), ("Block", box((100, 50, 30), (120, 60, 35)))])
    assert "'Table': turned, -z up, 40.0 x 40.0 mm, 25.0 mm tall, standing on 1600 mm2" in text
    assert "'Block': as it stands in the design, 20.0 x 10.0 mm, 5.0 mm tall" in text
    assert "CONFIRMED: %s (%d bytes): Table, Block" % (path, os.path.getsize(path)) in text and "***" not in text
    parts, rooms = check(path, 5)
    assert [n for n, _t in parts] == ["Table", "Block"]
    table, block = [t for _n, t in parts]
    # not mirrored, whole, and with the wide side down
    assert volume(table) == pytest.approx(mesh(prism(TABLE, 40)).volume()) and volume(block) == pytest.approx(1000)
    down = table[(table[:, :, 2] < 1e-3).all(1)]
    cross = np.cross(down[:, 1] - down[:, 0], down[:, 2] - down[:, 0])[:, 2]
    assert -cross.sum() / 2 == pytest.approx(1600)


def test_the_side_and_the_number_asked_for(tmp_path):
    bodies = [("Table", prism(TABLE, 40)), ("Key", box((0, 0, 0), (60, 20, 3)))]
    text, path = plates(tmp_path, bodies, {"Table": {"up": "z"}, "Key": {"copies": 7}}, gap=2)
    assert "'Table': as it stands in the design" in text and "standing on 400 mm2" in text
    assert "7 x 'Key'" in text and text.endswith("Table, 7 x Key")
    parts, _rooms = check(path, 2)
    assert sorted(n for n, _t in parts) == ["Key"] * 7 + ["Table"]
    with zipfile.ZipFile(path) as z:            # copies that lie the same way share one mesh
        assert z.read("3D/3dmodel.model").count(b"<object ") <= 3


@pytest.mark.parametrize("up", ["z", "y", "-x"])
def test_up_as_in_the_design(tmp_path, up):
    """the same brick 10 x 20 x 30: how tall it is depends on what is up in the design"""
    text, path = plates(tmp_path, [("Brick", box((0, 0, 0), (10, 20, 30)))], up=up)
    _parts, ((lo, hi),) = check(path, 0)
    assert (hi - lo)[2] == pytest.approx({"z": 30, "y": 20, "-x": 10}[up]) and "as it stands" in text


def test_more_than_one_plate(tmp_path):
    text, path = plates(tmp_path, [("Tile", box((0, 0, 0), (100, 100, 3)))], {"Tile": {"copies": 9}})
    assert not os.path.exists(path)
    n = 0
    for i in (1, 2, 3):
        one = str(tmp_path / ("p_%d.3mf" % i))
        assert "CONFIRMED: plate %d of 3: %s" % (i, one) in text
        n += len(check(one, 5)[0])
    assert n == 9 and "plate 3 of 3" in text and text.endswith("): Tile")


def test_long_parts_are_turned_to_fit(tmp_path):
    bed = (220.0, 120.0, 250.0)
    _text, path = plates(tmp_path, [("Bar", box((0, 0, 0), (20, 200, 5)))], bed=bed)
    (_part,), ((lo, hi),) = check(path, 0, bed)
    assert (hi - lo)[:2] == pytest.approx((200, 20))
    _text, path = plates(tmp_path, [("Long", box((0, 0, 0), (280, 10, 5)))])           # across the corners
    (part,), ((lo, hi),) = check(path, 0)
    assert volume(part[1]) == pytest.approx(14000, rel=1e-4) and 190 < (hi - lo)[0] < 220


def test_what_does_not_fit_writes_nothing(tmp_path):
    small, big = ("A", box((0, 0, 0), (20, 20, 20))), ("B", box((0, 0, 0), (300, 300, 20)))
    for bodies, parts, says in (([small, big], {}, "'B' does not fit the 220 x 220 x 250 mm bed on any side"),
                                ([("C", box((0, 0, 0), (20, 20, 260)))], {"C": {"up": "z"}},
                                 "'C' does not fit the 220 x 220 x 250 mm bed: 20.0 x 20.0 mm and 260.0 mm tall with z up"),
                                ([small], {"Lid": {"copies": 2}}, "parts_json names 'Lid', which is not among the bodies: A"),
                                ([small, ("D", small[1])], {"A": {"copies": 80}, "D": {"copies": 80}}, "160 parts are too many")):
        with pytest.raises(ValueError, match=says):
            plates(tmp_path, bodies, parts)
        assert not os.listdir(tmp_path)
    assert "turned" in plates(tmp_path, [("C", box((0, 0, 0), (20, 20, 260)))])[0]


def test_parts_that_will_not_stand_or_slice_are_told(tmp_path):
    p, t, n = box((0, 0, 0), (20, 20, 20))
    text, _path = plates(tmp_path, [("Open", (p, t[1:], n)), ("Rod", tube((0, 0, 0), (30, 0, 0), 2))], {"Rod": {"up": "z"}})
    assert "'Open' is not watertight - 3 open edge(s)" in text and "'Rod' has hardly anything to stand on" in text
    assert "'Rod': turned, " in plates(tmp_path, [("Rod", tube((0, 0, 0), (30, 0, 0), 4))])[0]


def test_bodies_of_components_go_by_either_name(tmp_path):
    """Foot:1/Body1 and Foot:2/Body1 are the names the tool gives to bodies that share one"""
    bodies = [("Foot:1/Body1", box((0, 0, 0), (9, 9, 9))), ("Foot:2/Body1", box((0, 0, 0), (9, 9, 9)))]
    assert plates(tmp_path, bodies, {"Foot:2/Body1": {"copies": 3}})[0].endswith("Foot:1/Body1, 3 x Foot:2/Body1")
    assert plates(tmp_path, bodies, {"Body1": {"copies": 2}})[0].endswith("2 x Foot:1/Body1, 2 x Foot:2/Body1")


def test_names_are_safe_in_the_file(tmp_path):
    _text, path = plates(tmp_path, [('Hook <1> & "co"', box((0, 0, 0), (9, 9, 9)))])
    assert read(path)[0][0] == 'Hook <1> & "co"'


# ---------------------------------------------------------------- the tool
def test_the_tool_reads_what_is_visible(srv, fusion, tmp_path_factory):  # noqa: F811
    out = tmp_path_factory.mktemp("out")
    path = str(out / "set.3mf")
    fusion.root.bRepBodies += [Solid("Box", box((0, 0, 0), (40, 40, 20))), Solid("Off", box((0, 0, 0), (9, 9, 9)), visible=False),
                               Solid("Table", prism(TABLE, 40))]
    text = srv.export_plate(path, parts_json='{"Box": {"copies": 2}}')
    assert text.startswith("STATUS: OK\n") and "CONFIRMED: " + path in text
    assert sorted(n for n, _t in check(path, 5)[0]) == ["Box", "Box", "Table"]
    assert "'Off'" in srv.export_plate(path, "Off") and [n for n, _t in read(path)] == ["Off"]
    assert "no body is named 'Nope'" in srv.export_plate(path, "Nope")
    fusion.app.activeViewport = NS(frontEyeDirection=NS(asArray=lambda: (0.0, 0.0, -1.0)),
                                   frontUpDirection=NS(asArray=lambda: (0.0, 1.0, 0.0)))
    srv.export_plate(path, "Box")
    assert np.ptp(read(path)[0][1].reshape(-1, 3), axis=0) == pytest.approx((40, 20, 40), abs=1e-3)
    os.remove(path)
    assert srv.export_plate(path, "Table", bed_mm="30x30x30").startswith("ERROR: 'Table' does not fit")
    assert not os.listdir(out)


@pytest.mark.parametrize("kw, says", [
    (dict(filepath="a.3mf"), "ERROR"), (dict(filepath="C:/no such folder/a.3mf"), "folder that exists"),
    (dict(bed_mm="220"), "bed_mm must be"), (dict(gap_mm=-1), "gap_mm"), (dict(quality="best"), "quality"),
    (dict(parts_json="[1]"), "must be an object"), (dict(parts_json="{"), "ERROR"),
    (dict(parts_json='{"A": {"side": "z"}}'), "takes \"up\" and \"copies\""), (dict(parts_json='{"A": {}}'), "takes"),
    (dict(parts_json='{"A": {"up": "top"}}'), "must be one of"), (dict(parts_json='{"A": {"copies": 0}}'), "1 to 150"),
    (dict(parts_json='{"A": {"copies": true}}'), "1 to 150")])
def test_bad_arguments_never_reach_fusion(srv, fusion, tmp_path_factory, kw, says):  # noqa: F811
    args = dict(dict(filepath=str(tmp_path_factory.mktemp("o") / "a.3mf")), **kw)
    text = srv.export_plate(**args)
    assert text.startswith("ERROR") and says in text and not fusion.sent
