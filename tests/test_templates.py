"""Every tool builds a Python program that runs inside Fusion. None of that
code is seen by a linter, so compile every one of them here - with plausible
arguments - and check for patterns known to be wrong on Fusion's API."""
import ast
import inspect
import os
import tempfile

import pytest

# Arguments for tools whose parameters have no defaults (or whose defaults
# skip an interesting branch).
ARGS = {
    "activate_document": {"name_or_index": "Untitled"},
    "run_fusion_code": {"code": "print(1)"},
    "run_fusion_code_safe": {"code": 's = """a\nb"""\nprint(s)'},
    "set_parameter": {"name": "w", "value_mm": 12.5},
    "create_box": {"length_mm": 10, "width_mm": 10, "height_mm": 10},
    "create_cylinder": {"diameter_mm": 10, "height_mm": 10},
    "drill_hole": {"diameter_mm": 3, "x_mm": 1, "y_mm": 1, "depth_mm": 5, "body_name": "Lid {1}",
                   "head_diameter_mm": 6, "head_depth_mm": 2},
    "tapped_hole": {"thread_size": "M3", "x_mm": 1, "y_mm": 1, "depth_mm": 5,
                    "tap_drill_only": False},
    "hole_on_face": {"diameter_mm": 3, "u_mm": 0, "v_mm": 0, "depth_mm": 5},
    "measure_distance": {"which_a": "top", "which_b": "bottom"},
    "cross_section": {"at_mm": 3.0, "at_a_mm": 1.0},
    "create_component": {"name": "Lid"},
    "box_in_component": {"component_name": "Lid", "length_mm": 1,
                         "width_mm": 1, "height_mm": 1},
    "move_component": {"component_name": "Lid:1", "x_mm": 1, "y_mm": 2, "z_mm": 3},
    "copy_component": {"component_name": "Lid", "count": 2, "dx_mm": 5},
    "ground_component": {"component_name": "Lid"},
    "rigid_joint": {"component_a": "A", "component_b": "B"},
    "revolute_joint": {"component_a": "A", "component_b": "B"},
    "joint_at_point": {"component_a": "A", "ax_mm": 0, "ay_mm": 0, "az_mm": 0,
                       "component_b": "B", "bx_mm": 1, "by_mm": 1, "bz_mm": 1},
    "export_step": {"filepath": r"C:\tmp\a.step"},
    "export_dxf": {"filepath": r"C:\tmp\a.dxf", "component_name": "Plate"},
    "open_document": {"design_id": "abc"},
    "wrap_cut": {"face_tempids": "1,2"},
    "construction_plane_offset": {"offset_mm": 5, "base": "xz"},
    "cut_prisms": {"prisms": '[{"x":0,"y":0,"z":5,"w":4,"d":4,"h":20}]'},
    "fillet_edges_smart": {"radius_mm": 2, "edge_tempids": "1,2",
                           "component_name": "Lid"},
    "select_edges": {"face_pair": "Cone|z", "z_min_mm": 1.0, "corner": "outside", "touching": "Lid",
                     "near_mm": "1,2,3", "direction": "x", "expect": 2, "body_name": "Box"},
    "extrude_profile": {"outline_json": '[[0,-9],[20,-9,3],[20,0],{"arc":[[22,5],[20,10]]},'
                                        '{"curve":[[10,12],[0,10]],"tangent":"end"}]',
                        "distance": "thick * 2", "holes_json": '[{"circle":[8,5,2]}]',
                        "offset": "thick", "plane": "xz", "repeat_json": "[[30,0],[0,30]]"},
    "export_plate": {"filepath": os.path.join(tempfile.gettempdir(), "a.3mf"),
                     "parts_json": '{"Lid": {"up": "-z", "copies": 2}}'},
    "fillet_preview": {"radius_mm": 1, "edge_tempids": "3,4",
                       "component_name": "Lid"},
    "force_delete_feature": {"feature_name": "Fillet1"},
    "respline": {"points_json": "[[0,0],[5,5],[10,0]]", "plane": "yz"},
    "fillet_edges": {"radius_mm": 1},
    "shell_body": {"thickness_mm": 2},
    "capture_views": {"views_json": '[{"orientation": "front"}, '
                      '{"eye": [80, 40, 200], "target": [80, 40, 0], "extent_mm": 60}]',
                      "show": "Cleat hook", "hide": "Board"},
    "export_f3d": {"filepath": r"C:\tmp\a.f3d"},
    "export_stl": {"filepath": r"C:\tmp\a.stl", "body_name": "Organic hook"},
    "import_mesh": {"filepath": r"C:\tmp\hook.stl", "name": "Organic hook"},
    "export_3mf": {"filepath": r"C:\tmp\a.3mf"},
    "tapered_tube": {"points_json": "[[0,0,0],[5,0,20],[0,0,40]]", "start_radius_mm": 6,
                     "end_radius_mm": 4, "seam_dir": "0,1,0"},
    "loft_sections": {"sections_json": '[{"at":[0,0,0],"shape":"circle","r":20},'
                                       '{"at":[0,0,30],"shape":"rect","w":30,"h":20,"corner":4}]'},
    "join_smooth": {"target_body": "Trunk", "tool_bodies": "Limb, Twig", "radius_mm": 5},
    "melt_join": {"target_body": "Trunk", "tool_bodies": "Limb, Twig", "blend_mm": 5},
    "print_check": {"body_names": "Trunk, Limb"},
    "save_document": {"name": "x", "project_name": "_Project"},
    "list_recent_designs": {"project_name": "_Project"},
    "view_model": {"projection": "ortho", "show": "Cleat hook"},
}
# talk to the listener directly or generate no Fusion code
NOT_CODEGEN = {"ping_fusion", "get_state", "run_async", "job_status", "heartbeat",
               "explain_fillet_error", "fusion_help", "set_verbosity", "run_batch"}


def _tools(srv):
    return sorted(
        name for name, fn in vars(srv).items()
        if callable(fn) and not name.startswith("_") and not inspect.isclass(fn)
        and getattr(fn, "__module__", "") == srv.__name__
        and name not in NOT_CODEGEN)


def _generate(srv, captured, name):
    captured.clear()
    try:
        getattr(srv, name)(**ARGS.get(name, {}))
    except RuntimeError:
        if name != "view_model":   # reads the screenshot back after _send
            raise
    assert captured, "%s generated no code" % name
    return list(captured)


def test_no_tool_overwrites_an_injected_helper(srv, lst, captured):
    """Ops in one run_batch share a namespace: cut_prisms assigned `tbm`, so a
    later op calling the tbm() helper failed."""
    helpers = {n.name for n in ast.parse(lst._HELPER_SOURCE).body
               if isinstance(n, ast.FunctionDef)} | {"math", "adsk", "app", "ui"}
    for name in _tools(srv):
        for code in _generate(srv, captured, name):
            for n in ast.walk(ast.parse(code)):
                stored = (n.id if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                          else n.name if isinstance(n, ast.FunctionDef) else None)
                assert stored not in helpers, "%s overwrites %s" % (name, stored)


def test_every_tool_is_covered(srv):
    assert len(_tools(srv)) >= 45


@pytest.mark.parametrize("name", _tools(__import__("fusion_mcp_server")))
def test_generated_code_compiles(srv, captured, name):
    for code in _generate(srv, captured, name):
        compile(code, "<%s>" % name, "exec")


@pytest.mark.parametrize("name", _tools(__import__("fusion_mcp_server")))
def test_no_known_bad_patterns(srv, captured, name):
    for code in _generate(srv, captured, name):
        # TimelineObject has no deleteMe - only its .entity does
        assert ".item(_i).deleteMe()" not in code
        assert "tl.item(i).deleteMe()" not in code
        # component lookups must go through find_component/find_occurrence,
        # which raise on a miss instead of falling back to the root
        assert "occ.component.name ==" not in code
        # API shapes found wrong in a live Fusion run (1.9.0): these methods
        # do not exist, and getCurvature returns THREE values
        for bad in ("getAllSizes", "getAllDesignations", "getAllClasses",
                    "okc, curv = ev.getCurvature",
                    # raw-coordinate construction points fail in parametric designs
                    "constructionPoints.createInput"):
            assert bad not in code, bad


@pytest.mark.parametrize("name", _tools(__import__("fusion_mcp_server")))
def test_volumes_are_read_through_the_fast_helper(srv, captured, name):
    """body.volume is measured again on every read: 3.1 s for one shelled loft,
    so filleting it took 7.4 s, nearly all of it spent reading volumes."""
    for code in _generate(srv, captured, name):
        reads = [ast.unparse(n) for n in ast.walk(ast.parse(code))
                 if isinstance(n, ast.Attribute) and n.attr == "volume"]
        assert not reads, reads


def test_the_injected_helpers_read_volumes_the_same_way(lst):
    for fn in ast.parse(lst._HELPER_SOURCE).body:
        if getattr(fn, "name", "") != "volume_of":
            assert not [n for n in ast.walk(fn)
                        if isinstance(n, ast.Attribute) and n.attr == "volume"], ast.unparse(fn)[:80]
