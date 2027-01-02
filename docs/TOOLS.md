# TOOLS.md — Fusion 360 MCP tool reference

**Argument safety:** all arguments are emitted as proper Python literals, so
Windows paths (`C:\\parts\\x.step`), apostrophes, and quotes are handled
correctly and cannot alter the code that runs inside Fusion.

**Unit rule:** every argument is in **millimeters**. Internally tools convert
to Fusion's centimeters. When you (or Claude) write raw code, the API is in cm.

**Which body:** tools that work on one body take `body_name` or `body_index`. Use the
name: the numbers change as bodies come and go. A name that fits no body, or two, is an
error that lists them.

**Face selection rule:** `top/bottom` = max/min Z, `front/back` = min/max Y,
`right/left` = max/min X. Chosen by extreme face-centroid position. Reliable on
box-like parts; verify with `view_model` on complex geometry.

---

## Core

### `ping_fusion()`
Liveness + busy check, served on a **separate channel** from geometry
execution — so it answers even while a long op runs on the main thread (a hung
op no longer blocks ping). Reports `busy` and `current_job`.

### `get_state()`
**Cheap, guaranteed-fast** doc state from the listener cache: active document
name, lineage id, and body/sketch/component/timeline counts. Does **no geometry
work** and is served without the main thread — safe to call during a heavy op or
after a suspected hang. Use first for crash recovery. (For full per-body detail,
`get_model_state`.)

### `heartbeat()`
Crash-vs-busy check with explicit recovery instructions. Same liveness data as
`ping_fusion`, plus guidance: if it errors, restart the add-in; if `busy=True`,
poll `job_status`.

### `run_async(code)`
Start a long operation **without waiting** — returns a `job_id` immediately.
Poll `job_status(job_id)` for incremental progress and the final result. Use for
anything expected to exceed ~90s (large patterns, heavy booleans, full-assembly
rebuilds). Same injected helpers and unit rules. Call `progress(msg)` in your
code to mark stages visible while it runs.

### `job_status(job_id)`
Structured result of an async job: `status` (queued/running/ok/error),
`elapsed_ms`, stdout collected **so far** (works mid-run), and traceback on
failure. Poll until status is ok or error. A job that runs past its budget is
flagged `budget_exceeded` but **keeps running and still ends in ok/error** —
the flag is not a failure, so don't re-issue the job.

### `run_fusion_code(code)`
Execute arbitrary Python in Fusion via the **bounded sync path**: waits up to
~100s and returns a structured envelope (status / elapsed / stdout / traceback).
If the job outlives the wait it keeps running and stays pollable — the response
tells you the job id. `adsk`, `app`, `ui` in scope, plus injected helpers
(below). **Use `mm(x)` for every length** instead of hand-dividing by 10.

The docstring also documents the **sketch-plane axis mapping** (XY/XZ/YZ and
offset planes) so the XZ→world-−Z inversion doesn't cost you a debugging cycle.

**Injected helpers** (available in `run_fusion_code` and `run_fusion_code_safe`,
no import needed):
- `mm(x)` / `cm(x)` — mm→cm for values you pass to the API.
- `to_mm(x)` / `to_mm2(a)` / `to_mm3(v)` — cm→mm for reporting.
- `assert_scale(max_mm=2000)` — raise if any body is 10×-too-big (units slip).
- `volume_of(body)` — one body's volume in cm³. Use it instead of `body.volume`,
  which is measured again on **every read** and takes seconds on lofted or shelled
  spline bodies; this gives the same figure in under 1 ms.
- `total_volume()` — summed cm³ of all bodies; capture **before** a boolean.
- `report_volume_delta(before, label)` — print the change and **scream if ~0**
  (silent no-op boolean).
- `capture_state(target_body)` / `report_volume_delta(before, label, target_body)` —
  the correct before/after pair. Tracks body count **and** the target body's own
  volume, so a volume-neutral **Join** is no longer flagged as a false no-op.
- `fillet_volume_sanity(r_mm, edge_len_mm, delta_cm3)` — catches a fillet that
  propagated beyond its edges.
- `sliver_face_count(body, min_area_mm2=0.05)` — threshold raised; prefer
  `smallest_faces(body, n=5)`, which prints the actual smallest areas.
- `P_xy(x,y)` / `P_xz(x,z)` / `P_yz(y,z)` — world mm → correct sketch point.
- `verify_plane_mapping(sketch)` — print a plane's measured local→world basis.
- `retire_body(body)` — the safe replace-a-body idiom.
- `edge_ok(e)` / `safe_edges(body)` / `edge_face_pair(e)` — degenerate-edge
  guards and the surface-type-pair classifier.
- `path_report(path)` — segment count + total length, so a mis-chained path is
  visible (a short sweep is otherwise silent).
- `refresh_geometry()` — force a recompute and report whether volumes moved.
- `log_sketch_areas(sketch)` — print each profile area in mm² (catches scale slips).
- `delete_face(face)` — delete one face the way Fusion accepts (`DeleteFaceFeatures`).

Recommended pattern for any cut/join in raw code:
```python
_b = total_volume()
# ... do the boolean ...
report_volume_delta(_b, 'mycut'); assert_scale()
```

**Known-unstable (refused by the listener):** move-face via `defineAsFreeMove`
(hard-crashes the host) and `defineAsOffset` (missing on this build). Use
parametric edits / `offsetFeatures` / shell instead.

### `run_fusion_code_safe(code, probe=False)`
Transactional `run_fusion_code`. It snapshots the timeline first; on error it
deletes **exactly the features the call created** — identified as entities, not by count,
so a call that deletes old features and then builds new ones is undone
correctly — and re-checks. `ROLLED BACK` only when none of the new features
remain; otherwise `ROLLBACK INCOMPLETE` with their names. Pre-existing features
the call **deleted** can't be restored, and are listed by name — so build the
replacement first and delete the old one last. A direct-modelling document says
`NO ROLLBACK`. Your code runs as-is (not re-indented), so multi-line strings and
traceback line numbers are untouched. Same injected helpers.

**`probe=True` is a dry run:** the code runs and its output comes back, then
everything it created is rolled back even on success. Use it to test an
operation — does this fillet fit, what would this cut remove — instead of
raising an error on purpose to force a rollback.

### `clear_document()`
Delete all bodies, sketches, and timeline features. Returns design to empty.

---

## Parameters

### `set_parameter(name, value_mm)`
Create or update a user parameter (mm). Build parametric-first for anything
that might change later. If a feature stops working with the new value, such as a cut
that no longer reaches its body, a warning names it: Fusion itself only marks it in the
timeline.

### `list_parameters()`
List user parameters and their expressions.

---

## Which way is up

Fusion designs are Z-up or Y-up (Preferences → General → Default modeling
orientation, for new designs), and the ViewCube can be turned to anything else. Two
rules since 1.13.0:

- **Words follow the ViewCube.** Top, front, vertical, height and ground mean what you
  see on screen, in every tool.
- **x, y, z and the planes xy, xz, yz are the model's own**, always.

| Counts [right, back, up] | Counts model x, y, z |
|---|---|
| `create_box`, `create_cylinder`, `drill_hole`, `tapped_hole`, `extrude_profile` (plane `ground`), `loft_sections` (axis `up`) | everything else: `tapered_tube`, `cut_prisms`, `move_component`, joints, `cross_section`, ranges in `select_edges`, raw code |

[right, back, up] is x, y, z in a Z-up design, so nothing changes there. In a Y-up
design it is x, −z, y, and the tools say so. `document_report` and `get_model_state`
show which axis is up.

### `new_document(up="z", assembly=False)`
Starts a new, empty design with Z up, whatever Fusion's own setting is, and makes it the
active one. Documents that are open stay open and untouched. `assembly=True` makes one
that can hold several components. Nothing is saved until `save_document`.

### `set_up_axis(up="z")`
Makes z, y or x the up direction of the active design: turns the ViewCube, the named
views and the home view. Nothing in the model moves, and Fusion saves it with the design.
Best on a new, empty Y-up design, before anything is built: then the two columns above
are the same. In a design with parts, use it if they were built for another up axis
than the ViewCube shows, and so lie on their side.

---

## Primitives (root component)

> **Auto-observability:** the material-removing tools (`drill_hole`,
> `hole_on_face`, `tapped_hole`, `shell_body`) automatically report the
> **volume delta** of the operation and **warn if it's ~zero** (a silent no-op
> cut that didn't touch the body). `shell_body` also reports sliver-face count.
> You no longer need to probe volume yourself to confirm a cut worked.

### `create_box(length_mm, width_mm, height_mm, origin_x_mm=0, origin_y_mm=0)`
A box standing on the ground: length to the right, width to the back, height up. The
origin is its front left corner. Returns the new body's name and where it is.

### `create_cylinder(diameter_mm, height_mm, origin_x_mm=0, origin_y_mm=0)`
A cylinder standing on the ground and growing up; the origin is its centre.

### `drill_hole(diameter_mm, x_mm, y_mm, depth_mm, body_index=0, body_name="", head_diameter_mm=0, head_depth_mm=0)`
Cut a hole straight down at (x, y), `depth_mm` deep measured from the **top of
the body** (its highest point). Cuts **only** that body; other bodies
the hole passes through are untouched. `head_diameter_mm` makes room for a screw head:
a 90° countersink, or with `head_depth_mm` a flat counterbore that deep.

The drilling plane is a hidden construction plane named
`mcp_hole_plane_<body>_z<height>mm` (`_y...` in a Y-up design), shared by every hole in
that body at that height. It lies on the body's flat top, so the holes go along when a
parameter makes the body taller. On a rounded top it stays at its height. (Before 1.9.1 these tools sketched at z = 0 and cut toward −Z,
missing any body built upward from XY — including every `create_box` body.)

### `fillet_edges(radius_mm, body_index=0, which="all")`
Round edges. `which`: `all` / `vertical` (vertical-running edges) / `top`
(edges lying on the top face plane). Warns if nothing matched.

### `shell_body(thickness_mm, body_index=0, open_top=True, body_name="")`
Hollow to a wall thickness. `open_top=True` removes the top face (open box);
`False` makes a closed hollow body.

### `tapped_hole(thread_size, x_mm, y_mm, depth_mm, body_index=0, tap_drill_only=True, tap_drill_mm=None, body_name="")`
Tapped hole at (x, y), cut straight down from the **top of the
body**, into that body only — same plane handling as `drill_hole`.
`thread_size` is case-insensitive: `M3`, `m4`, `M4x0.7`, `M8x1`, `#6-32`,
`10-32`, `1/4-20`, `1/4-20 UNC`.
- **Metric:** drill = major − pitch, so any pitch works (`M8x1` → 7.0 mm). The
  standard coarse sizes M1.6–M12 use the stock tap drills (M8 → 6.8 mm). A size
  without a standard coarse pitch needs the pitch given (`M17x1.5`).
- **Unified:** #0-80 through 3/4-16, from a tap-drill table.
- **Anything else is an ERROR and nothing is cut** — it never guesses. Pass
  `tap_drill_mm` to size the hole yourself.
- `tap_drill_only=True` (default): cuts only the tap-drill hole — best for
  3D-printed and hand-tapped parts.
- `False`: also applies a **modeled** thread (visualization / CNC) with the
  usual fit — `6H` metric, `2B` unified (e.g. `M3x0.5 6H`, `1/4-20 UNC 2B`). If
  Fusion has no matching designation it prints a `WARNING` with the reason; the
  tap-drill hole is still cut. (Modeled threads never applied before 1.9.1.)

---

## Outlines

### `extrude_profile(outline_json, distance, name="Part", operation="new", plane="ground", offset=0, holes_json="", target_body="", symmetric=False, units="mm", component_name="", repeat_json="")`
Draws an outline from lines, arcs and curves and extrudes it. On the `ground` (the
default) it lies flat and is seen from above: `[right, back]`, growing up. On a model
plane the numbers are model coordinates (`xy`: `[x,y]`, `xz`: `[x,z]`, `yz`: `[y,z]`).
There is no sketch mapping to get wrong either way. The outline closes itself.

| Step | Meaning |
|---|---|
| `[a, b]` | straight to this corner |
| `[a, b, radius]` | the same, with the corner rounded |
| `{"arc": [[a,b], [a,b]]}` | an arc: a point on the way, then its end |
| `{"curve": [[a,b], ...], "tangent": "both"}` | a smooth curve through points. `tangent` (`start`, `end`, `both`) makes it run smoothly into the line before / after it |

Or one whole shape: `{"circle": [a,b,r]}`, `{"rect": [a0,b0,a1,b1], "corner": r}`,
`{"slot": [a0,b0,a1,b1], "width": w}`, `{"smooth": [[a,b], ...]}` (a closed curve).
`holes_json` is a list of outlines to leave open. `repeat_json` makes more copies of all
that in the same feature, each moved by `[a, b]`: posts, vents, a pattern of holes.

```
extrude_profile('[[0,0],[60,0,5],[60,40,5],[0,40]]', 8, name="Plate",
                holes_json='[{"circle": [30,20,4]}]')
extrude_profile('{"slot": [10,20,50,20], "width": 6}', "all",
                operation="cut", target_body="Plate")
extrude_profile('{"circle": [7,7,4]}', "box_h - 6 mm", offset="wall", operation="join",
                target_body="Box", holes_json='[{"circle": [7,7,1.25]}]',
                repeat_json="[[76,0],[0,46],[76,46]]")          # four screw posts
```

- `distance` — a number, an expression such as `"wall * 2"` (stays linked to the
  parameter), or `"all"` to cut right through. It runs up (on a model plane: along the
  third axis), + or -, from `offset`; `symmetric=True` puts half on each side.
- `offset` — where it starts, a number or an expression. A lid at `"box_h"` goes up with
  its box.
- `operation` — `new`, or `join` / `cut` / `intersect` with `target_body`, which leaves
  every other body alone.
- `units` — `mm` or `in`, for all the numbers in the call.

An outline that crosses itself, a join that doesn't touch and a cut that misses are
refused, and nothing is left behind.

---

## Face-referenced features

### `sketch_on_face(component_name="", which="top", body_index=0, body_name="")`
Select a face by orientation and stash it. Empty `component_name` = root.
Call `hole_on_face` immediately after (single-slot; don't interleave).

### `hole_on_face(diameter_mm, u_mm, v_mm, depth_mm, through=False)`
Drill into the stashed face. `(u, v)` are mm offsets from the face centroid
along the face's own axes. `through=True` cuts all the way. If the face no longer
exists, because an edit replaced it, this is an ERROR: run `sketch_on_face` again.

---

## Measurement & state

### `get_model_state()`
Comprehensive design state in one call. Per body: name, validity, volume (cm³),
bbox (mm), face/edge counts, and **sliver-face count** (flags a bad boolean).
Plus body/sketch counts and the **timeline feature names**. Replaces hand-rolled
introspection; makes crash recovery a one-call operation.

### `measure_distance(which_a, which_b, body_index=0, body_name="")`
True centroid-to-centroid distance (mm) between two oriented faces. Use to
verify wall thickness, overall size, gaps — more trustworthy than the bbox.

### `cross_section(body_index=0, axis="z", at_mm=None, span_axis="x", samples=41, at_a_mm=None, at_b_mm=None, body_name="")`
Scan a line of points through a body and report solid/void as an **ASCII row**
(`#`=solid, `.`=void) plus the **mm coordinates of every solid/void boundary**.
The best non-visual diagnostic for trapped voids, missed cuts, and wall
thickness. Holds the two non-span axes at their mid-value (or at `at_mm` along
`axis`) and sweeps `span_axis` across the bbox. **Pin the held axes explicitly**
with `at_a_mm` / `at_b_mm` to scan through a specific feature — e.g. a vent tube
at x=3.8: `cross_section(span_axis='y', at_a_mm=3.8)`. `at_mm` needs `axis` and
`span_axis` to differ; otherwise it would be ignored, so it is refused.
Example: `cross_section(axis="z", at_mm=10, span_axis="x")` → reads off wall
positions along X at Z=10 mm.


### `fillet_edges_smart(radius_mm, body_index=0, which="all", min_radius_mm=0.2, edge_tempids="", component_name="", body_name="", pick_json="")`
Fillet that **searches** for a working configuration: for each radius (halving
down to `min_radius_mm`) it tries tangent-chain on then off, verifies the volume
delta against `0.215*r^2*L` (a 90° edge), rolls back an overshoot, and reports
which combination worked. Exists because a blend that fails at every constant radius,
every variable radius, and as a chamfer can succeed on the *first* radius once
tangent chaining gives it a run-out.

### `explain_fillet_error(message)`
Translates raw ACIS/ASM codes (`ASM_BL_END_TOO_CMPLX`, `ASM_ABL_CAP_COMPLEX`,
`ASM_ABL_NO_GEOM_EE`, `ASM_BL_UNFIN_SHEET`, `ALL_TOOL_BODY_REFERENCE_LOST`, …)
into what actually fixes them.

### `list_faces(body_index=0, max_faces=40, body_name="")`
Faces with a stable **tempId**, centroid (mm), area (mm²), surface type, largest
first. The tempId lets you re-select the same face later via
`body.findByTempId(tempId)` in raw code — essential for multi-step face work.

### `list_edges(body_index=0, max_edges=40, body_name="")`
Edges with a stable **tempId**, length (mm), midpoint on the curve (mm; the centre
for a closed edge such as a hole's rim), longest first. Use
the tempId to target specific edges for fillets/chamfers in raw code.

---

## Visual feedback

Named views (iso/top/bottom/front/back/left/right) are **Fusion's own
ViewCube views**, so they follow the design's up axis — Y-up or Z-up. Before
1.10.0 they were fixed Z-up camera vectors, and in a Y-up design "front" looked
at the part from underneath. Every capture prints the direction the camera
actually looked.

### `view_model(orientation="iso", zoom_x_mm=None, zoom_y_mm=None, zoom_z_mm=None, zoom_radius_mm=None, width=800, height=600, projection="perspective", show="", hide="")`
Orient, fit, screenshot, and **return the image**. An unrecognised orientation
is an **ERROR**. Pass `zoom_*_mm` + `zoom_radius_mm` to frame a small detail.
- `projection="ortho"` for true side views with no foreshortening.
- `show` / `hide`: comma-separated body names. `show` isolates those bodies;
  `hide` hides them. Visibility is restored afterwards — but Fusion still marks
  the document modified.

### `capture_views(views_json, width=800, height=600, projection="ortho", show="", hide="")`
**Several screenshots in one call**, each returned as an image; the camera is
put back as it was. `views_json` is a JSON list; each entry is either
`{"orientation": "front"}` (fitted) or `{"eye": [x,y,z], "target": [x,y,z]}` in
mm, with optional `"up"` (defaults to the design's up axis), `"extent_mm"`
(visible width at the target; in perspective the eye moves along its line of sight
to give it) and `"label"`. `show` / `hide` work as in `view_model`.
Example — a side view plus a close-up:
`'[{"orientation":"front","label":"side"},{"eye":[80,40,200],"target":[80,40,0],"extent_mm":60,"label":"arm"}]'`

### `set_view(orientation="iso")`
Reposition the camera (ViewCube view) without returning an image.

---

## Components & occurrences

> **Needs an Assembly design.** Fusion refuses a second component in a **Part**
> design ("Part Design documents can only contain one component"). Every tool in
> this section and in *Joints* needs an Assembly design open;
> `new_document(assembly=True)` starts one.

A **component** is a part definition; an **occurrence** is one placed instance
of it, named like `Screw:1`, `Screw:2` (shown by `list_components`). Copies
made by `copy_component` share one component, so:

- Tools that act on **one placed part** (`move_component`, `ground_component`,
  the joint tools) take an **occurrence name** (`Screw:3`) — or a component
  name only when exactly one occurrence uses it. An ambiguous name is an ERROR
  listing the occurrence names to choose from.
- Tools that act on the **definition** (`box_in_component`, and every
  `component_name=` parameter) accept either.
- A name that matches nothing is an ERROR listing what exists — it never falls
  back to the root component.

### `create_component(name)`
New empty component as an occurrence at the origin. One per distinct part.

### `list_components()`
All occurrences: fullPathName, component name, origin position (mm), and
grounding — `grounded`, `grounded to parent`, or `free`. Only a free part can be
moved by a joint.

### `box_in_component(component_name, length_mm, width_mm, height_mm, ox_mm=0, oy_mm=0, oz_mm=0)`
Box built inside a named component. `ox/oy/oz_mm` is its front, left, bottom corner in the
component's own coordinates; from there length runs right, width back and height up.
`component_name` is required.

### `move_component(component_name, x_mm, y_mm, z_mm)`
Translate one occurrence's origin, **keeping its rotation**. Position BEFORE
jointing. Fusion pins the first component of a design to its parent, and a pinned
part ignores its new position; it is released first. The position is read back.

### `copy_component(component_name, count, dx_mm=0, dy_mm=0, dz_mm=0)`
Place `count` more occurrences of one definition in a linear pattern, with the
source's rotation. Reuses the definition (edit once, all update) — ideal for
repeated hardware. Address the copies by occurrence name afterwards.

### `ground_component(component_name, grounded=True)`
Lock/unlock one occurrence in space. Ground exactly one base per assembly,
first. Fusion has two grounding flags, `isGrounded` and a separate "ground to
parent"; a part can carry the second with the first off and still be fixed.
Ungrounding clears both, and the tool reads them back — **CONFIRMED** only when
the part is really in the requested state, **NOT APPLIED** otherwise.

---

## Joints

Joints reference component **origins** (or explicit points). To pivot at a
specific location, design the component so its local origin sits there, or use
`joint_at_point`. Position parts first; joints override transforms after.

**Fusion moves `component_a` onto `component_b`** — pass the grounded base as
`component_b`. An explicitly grounded `component_a` is refused before anything
is built. One that is only "grounded to parent" is freed, and the output says
so. **CONFIRMED** means the joint solved *and* its two points coincide: Fusion
will add a joint it cannot solve and only flag its health, so the joint count
going up proves nothing. A joint Fusion rejects leaves no helper geometry
behind.

### `rigid_joint(component_a, component_b)`
Rigid joint between the two components' **origin points**: component_a's origin
is moved onto component_b's.

### `revolute_joint(component_a, component_b, axis="z")`
One rotational DOF about `axis` (x/y/z). Hinges, lids, arms.

### `joint_at_point(component_a, ax_mm, ay_mm, az_mm, component_b, bx_mm, by_mm, bz_mm, motion="rigid", axis="z")`
Joint at explicit local points on each component. `motion`: rigid/revolute.
Places a hidden sketch point (sketch `mcp_joint_point`) in each component. It
used construction points before 1.9.1, which Fusion refuses in parametric
designs ("Environment is not supported").

### `list_joints()`
All joints and their motion type, including as-built joints and joints inside
sub-components.

---

## Export

### `export_step(filepath)`
STEP of the whole design. Absolute path, `.step`. It keeps the model's own axes, so
other CAD programs show a Y-up design lying down.

### `export_stl(filepath, body_index=0, quality="medium", body_name="", binary=True, tolerance_mm=None, up="")`
STL of **one** body for 3D printing, visible or not. `body_name` picks the body
by name in any component — a solid **or a mesh body** — and is safer than
`body_index`, which shifts as bodies come and go. `binary=True` writes binary STL.

`quality` keeps the flat facets within 0.1 / 0.03 / 0.01 mm of the true surface
(low / medium / high); `tolerance_mm` sets that distance yourself. A mesh body
keeps its own triangles. The file is read back before anything is CONFIRMED, and
a body that is not watertight is reported.

**The part stands in the file as it does on screen.** Slicers have Z up, so in a Y-up
design Y becomes Z in the file. `up` names another side to print upwards, such as `-z`,
which is what `print_check` advises; `up="z"` keeps the model's own axes, for a file that
goes back into `import_mesh` or a script.

The tool writes the file itself, from Fusion's own triangles. Fusion's STL
exporter gave the same file at every quality, put a visible mesh body into the
file of the solid that was asked for, and wrote nothing for mesh bodies and
hidden ones, each time returning success.

### `export_3mf(filepath, body_name="", quality="high", tolerance_mm=None, up="")`
3MF for a slicer: it carries the units and the body names, and is much smaller
than STL. With `body_name`, one body, as above. Without it, every **visible** body
of the design in one file, each as its own object, where it stands in the design.
Bodies that share a name ("Body1") get their component's in front. Same `quality`,
`tolerance_mm` and `up` as `export_stl`.

### `export_f3d(filepath)`
The whole design as a Fusion archive (`.f3d`): a complete local backup,
independent of the cloud — and the recovery route when a save-as leaves a
design with no cloud file (export, then upload the `.f3d` in the Fusion UI).

### `export_dxf(filepath, sketch_index=0, component_name="")`
DXF of a sketch profile for laser/waterjet/flat stock. Selects sketch by index
in root (or a named component).

---

## Meshes

### `import_mesh(filepath, name, units="mm", replace=True, visible=None, component_name="")`
Import an STL / OBJ / 3MF as a mesh body named `name` — e.g. a shape generated
outside Fusion. `units` is the file's: mm / cm / m / in / ft. In a parametric
design the mesh lands in a base feature named `<name> (mesh)`, and Fusion's
auto-created mesh feature is named `<name> mesh`. `replace=True` (default)
removes those two timeline items from an earlier import under the same name in
the same component, and keeps that mesh's visibility unless `visible` is given.
The old mesh goes only after the new one has loaded, so an unreadable file
changes nothing. Direct-modelling designs work too. A same-named
mesh that wasn't imported this way is left in place and reported. Prints the
triangle count and bounding box in mm.

---

## Print check

### `print_check(body_names="", up="", bed_mm="220x220x250", max_overhang_deg=45, min_wall_mm=0.8, min_gap_mm=0.2)`
Will it print? For a filament printer, before anything is exported, and with the
position of every problem:
- walls thinner than `min_wall_mm`, and slots that would print shut;
- overhangs beyond `max_overhang_deg` from upright, with how far they reach out from
  what carries them, and parts that start in mid-air. Bridges up to 10 mm, such as the
  ceiling of a cable hole, are counted but are no warning;
- too little contact with the bed, a flat side that something sticks out of, or a part
  that tips over;
- bodies too big for the bed, also when turned on it;
- loose pieces and open meshes;
- bodies that overlap, touch, or are closer than `min_gap_mm` to each other. A lid that
  rests on its box is told apart from a part that is stuck, with the clearance beside it.

If another side up prints better, it says which, also when no side fits the bed. Empty `body_names` checks every
visible body, solids and meshes alike. Each is judged on its own, set down on the bed as
it stands in the design, or with `up` upwards; gaps are measured where the bodies are now.
Changes nothing.

It samples the surface, so it finds problems, but it can't prove there are none. It is
no replacement for a look at the slicer's preview.

### `export_plate(filepath, body_names="", parts_json="", bed_mm="220x220x250", gap_mm=5, quality="high")`
A 3MF that is ready to slice: every part on the side it prints best on (by the rule of
`print_check`), set down on the bed and laid out with `gap_mm` in between, wherever the
parts are in the design. What doesn't fit on one plate goes into more files: `name_1.3mf`,
`name_2.3mf`. Nothing in the design moves.

`parts_json` chooses the side or the number for some of them:
`{"Lid": {"up": "-z"}, "Key": {"copies": 8}}`. Empty `body_names` takes every visible body.
A part that fits on no side is an error, and no file is written. Parts are laid out by
the rectangle around them, so a slicer's own arranging can pack odd shapes closer.

---

## Document identity & persistence

> **The single most damaging failure class.** Every tool operates on the
> **active document**, and Claude cannot see the Fusion window. Three things
> compound: `doc.dataFile` routes through `app.data` (which can be dead for a
> whole session), the cheap state is a **cache** that goes stale when the user
> switches documents in the UI, and `isSaved` alone is ambiguous. Together they
> produce: overwriting the wrong design, starting a new document instead of
> continuing in the open one, and reporting a save that never happened.

### `document_report()`
**Run this before any save, clear, or destructive edit.** Authoritative *live*
read (not the cache) of the active document and **every other open document**:
name, `isSaved` and `isModified` read independently, lineage id, version number,
and whether `app.data` was reachable at all. Also which way is up in the active design.

It ends with an explicit **VERDICT** and — crucially — distinguishes
*"never saved"* from *"cannot tell"*. When `app.data` is broken the lineage is
unreadable, and treating that as "unsaved" is precisely what causes a duplicate
document to be created.

### `activate_document(name_or_index)`
Make a specific open document active, by name or by the index shown in
`document_report`. An exact name wins; otherwise the text must match only **one**
open document, or it is an ERROR listing the candidates. Use it to **bind to the user's document** rather than assuming
the active one is right.

### `save_document(name="", create_new=False, force_new_lineage=False, project_name="")`
Saves and then **verifies against the cloud**. Never branches on a single flag:

| Situation | Action |
|---|---|
| Lineage readable + present | `doc.save()` — version the **open** document |
| Lineage readable + absent | `saveAs name` — genuine first save |
| Lineage **unreadable** | try `doc.save()` **first** (non-destructive; needs no `app.data`). If it fails, **stop** — no silent `saveAs` |
| `create_new=True` | always `saveAs` — explicit new lineage |

**CONFIRMED only when the cloud shows it**: the design's folder lists a higher
version number, or a design with the new name appears. It waits up to ~20 s,
because uploads lag the save call. Fusion's own flags are not proof: a save-as
once returned True and cleared them without creating any cloud file. Otherwise
it prints **UNCONFIRMED** and says not to report the document as saved — for a
missing save-as file, with the recovery steps.

New designs go to `project_name`, else the active project, else — when Fusion's
active-project lookup fails, as it can for a whole session — the hub project
with the most designs (the output names it and lists the others). A name that
already exists in that folder is refused. `force_new_lineage=True` overrides the
duplicate guard deliberately.

### `get_state()`
Cheap cached state, now including **every open document** and its own
**snapshot age**. If `fresh=False`, the user may have switched documents since —
use `document_report()` before acting.

### `list_recent_designs(limit=15, project_name="")` / `open_document(design_id)` / `list_versions(design_id="")`
`list_recent_designs` shows the last changed design first, with its date, and uses the
same project fallback as `save_document`. `open_document` tells when another axis than Z
is up: parts built before 1.13.0 then lie on their side, and `set_up_axis("z")` stands
them up.
`open_document` and `list_versions` need `app.data` file lookups; when those
are broken, ask the user to open the design in the Fusion UI.


---

## Typical workflows

**Single part:** `clear_document` → `set_parameter`(s) → primitive(s) →
features (`fillet_edges`, `shell_body`, `tapped_hole`, `sketch_on_face` +
`hole_on_face`) → `view_model` → `get_model_state` / `measure_distance` →
`export_stl` / `export_dxf`.

**Printed part with an outline:** `new_document` → `extrude_profile` (new, then cuts and
joins) → `fillet_edges_smart(pick_json=...)` → `print_check` → `export_3mf`, or
`export_plate` for several parts.

**Assembly:** `new_document(assembly=True)` → `create_component` per part → `box_in_component` (or build
geometry) → `ground_component` base → `move_component` others →
`rigid_joint` / `revolute_joint` / `joint_at_point` → `view_model` →
`save_document`.

**Resume later:** `list_recent_designs` → `open_document(id)` → modify →
`save_document` (new version).

---

## Curved-surface features (wrap / emboss / project)

> These exist because every hand-rolled alternative is unreliable on this build:
> closed splines on curved faces, `createRuledSurface`, loft between non-planar
> closed splines, and `BRepBodyDefinition` all fail. Use these tools instead.

### `wrap_cut(sketch_index=-1, depth_mm=1.0, face_tempids="", protrude=False, component_name="", body_index=-1)`
Wrap a flat sketch onto a **non-planar** face and cut to depth (`protrude=True`
embosses outward). The primitive for Voronoi / text / texture on curved and
revolved bodies.
- `sketch_index=-1` uses the most recent sketch.
- **Omit `face_tempids`** to auto-target the largest curved face — recommended,
  because tempIds die the moment an operation splits faces. An id that no longer
  resolves is an ERROR and nothing is cut. An id found on several bodies (they
  are unique only within a body) needs `body_index`.
- Cuts **per-profile with an individual volume check**, reporting
  `ok / no-op / failed` counts, with a `*** WARNING` if any profile did not cut.
- A **no-op profile almost always fell outside the face's angular sector**: one
  flat sketch only wraps onto roughly a 70–100° sector. Split large patterns
  into sectors (0/90/180/270°) using `construction_plane_tangent`.

### `project_to_surface(sketch_index=-1, face_tempid=0, component_name="", body_index=-1)`
Project sketch curves onto a face without cutting — use it to see where a
pattern will actually land before committing to `wrap_cut`. The curves land in a
**new sketch**, `<sketch> projected` (Fusion refuses to project a sketch into
itself), so afterwards pass `wrap_cut` the pattern's own `sketch_index`, which the
output gives, instead of `-1`. Faces are chosen as in `wrap_cut`, and curves that
could not be projected are reported.

### `construction_plane_offset(offset_mm, base="xy", component_name="")`
Offset construction plane from a principal plane. Use this **instead of raw
`ConstructionPlaneInput.setByPlane`**, which raises "Environment is not
supported" here. Echoes the plane's world origin/normal so a unit slip is
visible immediately — `setByOffset` takes **internal cm**, so passing mm places
the plane 10× too far and makes subsequent embosses silently no-op.

### `construction_plane_tangent(angle_deg=0.0, body_index=0, component_name="")`
Plane tangent to the largest curved face at an angle around its axis. The
reliable way to place sketches for **multi-sector wraps** on revolved and lofted
bodies. Angle 0 is +X (+Y for a cylinder lying along X), counter-clockwise about
the cylinder's own axis, wherever that axis is in the body.
The face can be of any kind — cylinder, cone, loft — and the tool prints which one
it used, with its area. (Before 1.10.2 any cylinder won, even a 1 mm hole in a
large vase.) On other shapes than a cylinder the axis is vertical, through the
middle of the wall, and the plane touches the wall at half its height; if there is
no wall at that angle you get an error and nothing is created.
Echoes world position/normal. The plane is built from a sketch point, so each
call leaves one **hidden reference sketch** named `mcp_tangent_ref_<angle>deg`;
the plane depends on it, so don't delete it.

### `sketch_axis_map(sketch_index=-1, component_name="")`
Probe a sketch's local→world mapping via `sketchToModelSpace` and print where
local (0,0), (1,0), (0,1) land in world mm, plus a plain-language summary
(`local +X -> world -Z`). **Run this before placing geometry on any offset or
tangent plane** — local axes rarely match world.

---

## TemporaryBRepManager — the robust path for many cuts

### `cut_prisms(prisms, body_index=0, component_name="", body_name="")`
Cut **many rectangular prisms in ONE timeline feature** using
`TemporaryBRepManager`. This is usually a better investment than `wrap_cut` for
cell/lattice patterns because it depends on **neither construction planes nor
face tempIds** — the two most fragile things in this environment — and nothing
is re-selected, so it survives face-splitting.

`prisms` is a JSON list, each entry a centre plus full sizes in mm:
```json
[{"x":0,"y":0,"z":5,"w":4,"d":4,"h":20}]
```
Reports volume delta and warns on a no-op, and on any cutter that could not be
built. Sizes must be > 0. Hundreds of cutters complete as a single operation.

### Rolling your own with `tbm()`
Two helpers are injected into every raw-code namespace:

- **`tbm()`** → `TemporaryBRepManager`. Build throwaway solids in memory,
  boolean them together, commit one result.
- **`commit_tool_body(tool_temp, target_body, keep_tool=False)`** → lands a temp
  solid in the design and cuts it from `target_body` in one combine feature,
  printing the volume delta and warning on ~zero.

```python
t = tbm()
obb = adsk.core.OrientedBoundingBox3D.create(
    adsk.core.Point3D.create(mm(0), mm(0), mm(5)),
    adsk.core.Vector3D.create(1,0,0), adsk.core.Vector3D.create(0,1,0),
    mm(4), mm(4), mm(20))
tool = t.createBox(obb)
# union more cutters into `tool` ...
commit_tool_body(tool, root.bRepBodies.item(0))
```

Why it wins here: no construction planes (`setByPlane` and
`ConstructionPoints.add` are environment-blocked), no tempId re-selection, and
one timeline feature instead of N.

---

## Edge selection & fillet verification

`which=all/vertical/top` cannot express what real fillets need — *"the edges
between surface type A and B, within a z range, longer than L."* These tools do.

### `select_edges(body_index=0, face_pair="", z_min_mm=None, z_max_mm=None, min_len_mm=None, max_len_mm=None, component_name="", body_name="", corner="", x_min_mm=None, x_max_mm=None, y_min_mm=None, y_max_mm=None, direction="", touching="", gap_mm=None, near_mm="", expect=None)`
Picks edges by description and returns a comma-separated **tempId list** for
`fillet_edges_smart(edge_tempids=...)`, with a line about each edge. An edge has to
meet every criterion you give.
- `corner` — `"outside"` (sticks out), `"inside"` (a crease) or `"smooth"` (the faces
  already flow into each other, so there is nothing to fillet).
- `face_pair` — the faces on both sides, in any order, e.g. `"cylinder|plane"` or
  `"z|curved"`; or one of them, `"cone"`. A face is a surface type, `flat`, `curved`,
  or a direction: `z` is flat and looks up or down, `-z` looks down.
- `x_min_mm` … `z_max_mm` — range of the edge's **midpoint** (the centre, for a closed
  edge such as a hole's rim).
- `min_len_mm` / `max_len_mm` — length. `direction` — straight and along `x`, `y`, `z`.
- `touching` — name of another body the edge lies against for its whole length, within
  `gap_mm` (default 0.1): "every edge that rests on the board".
- `near_mm` — `"x,y,z"`: only the nearest edge, or the `expect` nearest.
- `expect` — how many edges you mean. Any other number is an **ERROR** with a summary
  of the body's edges. Give it whenever you know it.

`body_name` is safer than `body_index`, which shifts as bodies come and go.

### `fillet_preview(radius_mm, edge_tempids, body_index=0, component_name="")`
What a fillet *would* touch, before committing: selected edges, adjacent faces,
and any face smaller than **~4r²** — the signature of a radius too large for the
feature it lands on, which is how a fillet silently **consumes** a narrow
feature (a 1.3 mm rim annulus, say) while the volume delta still looks fine.

### `fillet_edges_smart(radius_mm, body_index=0, which="all", min_radius_mm=0.2, edge_tempids="", component_name="", body_name="", pick_json="")`
`pick_json` takes the criteria of `select_edges` as an object and does both steps in
one call:
`fillet_edges_smart(3, body_name="Hook", pick_json='{"corner": "outside", "touching": "Board", "expect": 2}')`.
If another number of edges matches, nothing is filleted.

With `edge_tempids`, pass the same `component_name` you gave `select_edges`, or its
tempIds won't resolve. Searches radius × tangent-chain and verifies **two** ways:
- **Volume** — delta vs `0.215·r²·L` (a 90° edge), catching a blend that propagated and *added*
  geometry far away.
- **Topology** — which faces *disappeared*, warning when a face smaller than
  `4r²` was consumed. This is the opposite failure and volume checks miss it
  entirely.

Overshoots are rolled back and the search continues. **A zero delta at every
radius is reported as a RESULT, not a failure** — it means the surfaces already
meet tangentially and need no fillet, which is real design information. Nothing
is left in the timeline. An `edge_tempids` entry that no longer resolves is an
ERROR, and nothing is filleted.

### `force_delete_feature(feature_name)`
Escape hatch for a **mutual-reference deadlock** — two features each reporting
the other as the blocking failure, where neither suppress nor `deleteMe()` works
in either order. Does what the Fusion UI does: rolls the timeline marker to just
*before* the feature, deletes it there, rolls forward, and reports what else
became unhealthy.

---

## Organic shapes

Branches, handles, vases. Build each part as its own named body, then let
`join_smooth` join them and round the joints, or `melt_join` where Fusion can't. All of
them need a design with a timeline, and leave nothing behind when they fail. `fusion_help('organic')` has
the short version of the advice below.

### `tapered_tube(points_json, start_radius_mm, end_radius_mm=None, name="Tube", seam_dir="", component_name="")`
A round tube along a smooth curve through `[[x,y,z],...]` (mm, start first),
tapering evenly. Points in a straight line give a straight tube. It prints the
length, the volume, the **measured** end radii and the tightest bend. If the curve
bends tighter than the tube is thick, it says where.

`seam_dir` ("x,y,z") puts the tube's seam on that side at its start. Point it away
from where another tube will join: a seam through a joint can stop the fillet.

### `loft_sections(sections_json, name="Loft", axis="up", component_name="")`
One smooth solid through cross-sections stacked along an axis. Each section is
`{"at":[right,back,up], "shape":..., "rot":degrees}` plus the shape's own sizes. With
`axis` `"x"`, `"y"` or `"z"`, `at` is model `[x,y,z]` and the sections stack along that axis.

| Shape | Sizes |
|---|---|
| `circle` | `r` |
| `ellipse` | `w`, `h` |
| `rect` | `w`, `h`, `corner` |
| `fluted` | `r` (at the crests), `flutes`, `depth` |
| `smooth` | `points`: closed curve through `[a,b]` pairs around `at` |
| `polygon` | `points`, `corner` |
| `point` | `round` (true: rounded tip); first or last section only |

`w`/`a` run to the right and `h`/`b` to the back; for `axis="z"` along X and Y, for
`axis="x"` along Y and Z, for `axis="y"` along X and Z.

Refused, because Fusion builds something else and calls it healthy:
- sections that are not in order along the axis;
- too much twist in one step. Fusion does not turn a smooth outline, it blends one
  section into the next, so flutes get shallower in between and finally turn the
  other way. The most per step:

| Shape | Degrees per step |
|---|---|
| `fluted` | 90 / flutes (halfway, about 90% of the depth is left) |
| `ellipse` | 45 |
| `smooth` | 30 |
| `rect`, `polygon` | 135 / corners: 33 for a rectangle, 45 for a triangle |

Smaller steps keep a pattern crisper. The error says how many sections to add.
Rectangles and polygons are also checked on the finished body, corner by corner: if
Fusion matched one to its neighbour, nothing is kept and you are told where to add a
section. This happens near the limit with long shapes or large corner radii.
`rot` is only dependable between neighbouring sections of the same shape.

### `join_smooth(target_body, tool_bodies, radius_mm, min_radius_mm=1.0, component_name="")`
Joins the bodies and rounds every joint between them. It finds the joints itself,
gives each its own fillet, and steps down from `radius_mm` until one fits. The
result lists the radius each joint took. A joint that takes none stays a plain
join, with the reason. `radius_mm=0` only joins.

For different sizes, call it more than once: the branches to each other first,
then the result to its plate. As a test, the 13 branches of a real shelf bracket
joined in one call, with all 12 forks rounded (2 to 6 mm).

What decides whether a fork can be rounded:
- the branch leaves its parent at 50-60 degrees (at 15-35 little or nothing fits);
- its start radius is at most 0.78 of the parent's;
- it starts on the parent's centre line, and a landing starts a few mm inside the
  plate;
- no tube seam runs through the joint.

An end that comes out on the far side of what it joins, such as a stem that pokes through
the back of its plate, is reported with its place and size.

Each try costs Fusion about half a second, so a dozen forks can take half a minute.

### `melt_join(target_body, tool_bodies, blend_mm, name="Melted", detail_mm=0, cut_bodies="", hide_originals=True, component_name="")`
Melts bodies into **one mesh body** whose joints are rounded with radius `blend_mm`.
For what `join_smooth` leaves as a hard crease: forks at narrow angles, many branches
meeting in one place, surfaces that only just touch. Try `join_smooth` first, because
it keeps an editable solid; a mesh is for printing.

- Away from the joints every surface stays where it is. Faces that lie flush, such as
  undersides, stay flat. A body's own corners and holes are not filled.
- `cut_bodies` are cut out after the melting and keep sharp edges. Use them for holes
  that run through a joint.
- `detail_mm` is the size of the mesh cells; 0 picks one. Finer takes longer: from a
  few seconds to a minute. Parts thinner than a cell can go missing, and you get a
  warning with the place.
- The originals are kept and hidden. Change them and call this again with the same
  `name` to replace the mesh.
- Solids and meshes can be melted, also the result of an earlier `melt_join`.

Bodies that don't all touch are refused. The mesh is checked for holes before it is
imported.

---

## Sweeps and splines

### `sweep_tube_check(path_sketch_index=-1, tube_radius_mm=1.0, samples=60, component_name="")`
Check a sweep **path** before sweeping. `ASM_SELF_INTER` on a circular-profile
sweep blames the profile or taper angle, but the cause is almost always the
path: if its minimum curvature radius is below the tube radius, the swept body
self-intersects. Reports minimum curvature radius, where it occurs, and total
path length.
It also lists every **sharp corner** where two curves meet, with its angle and
world position. Fusion does not round a corner: it mitres the tube into a hard
elbow, so fillet the path if you want it smooth. The sweep only *fails* if the
first or last straight leg is no longer than `r · tan(angle / 2)` — the length the
mitre needs — and the tool says `WILL FAIL` when that is so. Where three or more
curves meet, that point is named but not checked.

### `respline(points_json, sketch_index=-1, curve_index=0, plane="xy", component_name="")`
Give a fitted spline a **new** set of fit points, more or fewer than it has now.
Points are given in **world mm** and mapped onto the chosen plane using the
measured mappings.
The spline is edited **in place**: it stays the same curve, open or closed, so
the features built on it follow. A fit point held by a constraint, a dimension or
Fix stays where it is, and the tool tells you which one and how far off it is.
Only if Fusion refuses the edit is the curve replaced by a new one, which *breaks*
references to it; the old curve is deleted only once the new points are accepted.
Either way the tool reports every feature that became unhealthy.

---

## Batching

`run_batch(operations_json, stop_on_error=True)` fuses several operations into
ONE round trip and one Fusion job. Only **geometry and parameter** tools are
batchable (an explicit allowlist). Reporting, async and document-level tools —
`clear_document`, `save_document`, `view_model`, `document_report`, … — must be
called directly so their results and safety checks are not swallowed. An invalid
batch — including one whose tool rejects its own arguments — is rejected before
anything executes, with that tool's message.

`import_mesh`, `export_f3d`, `export_3mf` and the organic-shape tools are
batchable too, except `melt_join`. `stop_on_error=True` stops at
the first op that **raises or reports a failure** in its output (`ERROR`, `WARNING`, `***`, `FAILED`, `NOT CREATED`,
`REFUSED`, `MISMATCH`, `UNCONFIRMED`) — most tools report failure by printing,
not raising. `False` runs every op and lists the ones that failed or were
flagged. Each op runs as its own compiled string, so `run_fusion_code` ops are
not re-indented.

## Verification guarantees (what "success" means)

The most expensive failures in this project were **silent wrong-target** and
**unverified success** — a tool reporting that it did something it did not do.
These are now checked rather than assumed:

| Operation | What is verified |
|---|---|
| Any geometry tool | The active product **is a Design**. In a Drawing/CAM/Render workspace you get a clear error naming the workspace and document, not an obscure `.rootComponent` failure. |
| `export_stl` / `export_3mf` | The file is **read back** and holds every triangle → **CONFIRMED**. Warns if a body is not watertight. |
| `tapered_tube` | Both end radii are **measured** on the finished tube. |
| `loft_sections` | The loft spans exactly from the first section to the last. |
| `extrude_profile` | A new body's volume matches outline × distance. A join touched, a cut removed something; otherwise nothing is kept. |
| `melt_join` | The mesh is watertight and in one piece. Corners too thin for its cells are reported. |
| `move_component` | The new position is **read back**, else **NOT APPLIED**. |
| `join_smooth` | The bodies became **one** (Fusion calls a join healthy when they did not), every fillet is healthy, and no small face was swallowed unnoticed. |
| `export_plate` | Every part is on the bed with its clearance, and each file is **read back** and holds every triangle → **CONFIRMED**. |
| `export_step` / `export_dxf` | The export call's return value, **and** the file was written by *this* call (its modification time changed) with non-zero size → **CONFIRMED**. A file left at the path by an earlier export no longer passes. |
| `set_parameter` | The stored expression is **read back** and compared. Fusion silently rejects or clamps expressions it dislikes. Features that no longer work with the new value are named. |
| `rigid_joint` / `revolute_joint` / `joint_at_point` | The joint is **healthy** and its two points **coincide** in world space → **CONFIRMED**; otherwise **NOT SOLVED** / **UNCONFIRMED**. |
| `ground_component` | Both grounding flags read back and match the request → **CONFIRMED**, else **NOT APPLIED**. |
| `drill_hole` / `hole_on_face` / `tapped_hole` / `shell_body` | Volume delta, with a no-op warning. Holes cut only the target body. `tapped_hole` refuses a size it can't look up rather than guessing a drill. |
| `run_fusion_code_safe` | After a failure, none of the features the call created remain → **ROLLED BACK**, else **ROLLBACK INCOMPLETE**; deleted pre-existing features are named. |
| `save_document` | The cloud folder shows the new version or the new design → **CONFIRMED**, else **UNCONFIRMED**. |
| Every response | Another MCP client ran jobs in this Fusion session since your last call → a `*** WARNING` naming it. |
| Component / occurrence names | Resolved or refused — never a silent fallback to the root component or to the first of several copies. |
| `fillet_edges` / `fillet_edges_smart` | Volume delta **and** face topology (consumed faces). |
| `cut_prisms` | Volume delta. |
| `clear_document` | States the target **document name and lineage before destroying anything**. |

**Rule of thumb: if a tool prints UNCONFIRMED or a `***` warning, do not report
the action as done.** Those messages exist because the underlying API call
returned successfully while achieving nothing.

---

## API traps on this build (measured, not guessed)

Each of these cost real debugging time. They fail **quietly** — valid bodies,
success messages, plausible bounding boxes — so they're worth reading once.

### Sketch-plane mapping: the YZ plane is not what you'd expect
Measured with `sketchToModelSpace`:

| Plane | Mapping | Helper |
|-------|---------|--------|
| XY | `sketch(u,v) -> world(u, v, 0)` | `P_xy(x,y)` |
| XZ | `sketch(u,v) -> world(u, 0, -v)` | `P_xz(x,z)` |
| YZ | `sketch(u,v) -> world(0, v, -u)` | `P_yz(y,z)` |

The YZ row is **sketch X → world −Z, sketch Y → world +Y** — *not* the
"sketch X → world Y, sketch Y → world Z" that earlier docs claimed. A wrong
mapping produces a body with a correct bounding box and a correct profile area
that only reveals itself several operations later.

**Don't reason about it — use `P_xy` / `P_xz` / `P_yz`** (they take world mm and
return the right sketch point), and call `verify_plane_mapping(sketch)` once on
any new, offset, or tangent plane to print its measured basis.

### Degenerate edges crash edge iteration
Two lofts meeting tangentially can leave a **zero-length edge with fewer than
two faces**; `e.faces.item(1)` then raises `Bad index parameter`. Guard every
walk of `body.edges`:
```python
if e.faces.count < 2 or to_mm(e.length) < 1e-4: continue
```
`edge_ok(e)` and `safe_edges(body)` are injected, and `list_edges` /
`select_edges` / `fillet_edges_smart` all apply the guard internally.

### `computeAll()` does not guarantee a fresh `body.volume`
After editing sketch points, `body.volume` and `boundingBox` can read
**byte-identical** to before, even after `computeAll()`. An identical volume does
**not** prove the edit failed. Use the injected `refresh_geometry()` (recomputes
and reports whether volumes moved), and confirm with `cross_section` or point
sampling.

### `app.data` can be dead for an entire session
`InternalValidationError : group` on any `app.data` access survives a Fusion
restart and kills `list_recent_designs`, `open_document`, and `saveAs`.
`save_document` detects it and falls back to `doc.save()` on an already-saved
document. **`open_document` and `list_recent_designs` cannot be worked around** —
they need `app.data`. Have the user open the design in the Fusion UI.

### `TimelineObject` has no `deleteMe`
Use `tl.item(i).entity.deleteMe()`. The TimelineObject exposes only
`entity, rollTo, reorder, isSuppressed, healthState`.

### Bodies added via `BaseFeature` return a STALE reference
```python
bf = root.features.baseFeatures.add()
bf.startEdit()
root.bRepBodies.add(tempBody, bf)      # returns the SOURCE body: edit mode only
bf.finishEdit()
body = bf.bodies.item(0)               # the finished body
```
Using the source body afterwards raises `ALL_TOOL_BODY_REFERENCE_LOST`, and
renaming through it silently doesn't stick. **Don't look it up by name either**
(this page said to before 1.10.1): the finished copy gets a different name, so
`Body1` found the cut's own target, and could have found an unrelated body.
`cut_prisms` and `commit_tool_body()` handle this internally.

### Sketch entity properties return fresh wrappers — `is` is a trap
```python
arc.startSketchPoint is arc.startSketchPoint   # False!
```
Using `is` to pick which end of an arc to connect to silently selects the same
point twice, giving an ambiguous chain and a sweep that produces a fraction of
the expected volume with no error. Compare `.geometry` coordinates instead, and
**print `path.count`** after `Path.create` — a mis-chain is invisible otherwise.

### `addByCenterStartSweep` normalizes start/end
With a negative sweep angle, `startSketchPoint` comes back as the geometric
*end* of what you asked for. Prefer `addByThreePoints` with explicitly computed
points.

### `setMidRadii` takes Python lists, not `ObjectCollection`
```python
vs.setMidRadii([ValueInput.createByReal(mm(0.5))],
               [ValueInput.createByReal(0.5)])
```
Passing ObjectCollections gives a raw SWIG error with no hint.

### `app.data` can fail for an entire session
`InternalValidationError : group` on `app.data.activeProject` disables
`list_recent_designs`, `open_document`, and any `saveAs`. It can persist across a
Fusion restart. `save_document` now detects this and falls back to
`doc.save()` — which works on an already-saved document — and tells you a new
lineage can't be created. Create the new document in the Fusion UI first.

### Fillets can destroy geometry silently
A tangent-chained fillet can propagate down a tangent-continuous surface and
fill in a relief tens of mm away, reverting a bore radius, while reporting
success with a valid body and no slivers. `fillet_edges` now checks the volume
delta against `0.215*r^2*L` (a 90° edge) and warns on a 5× overshoot. An edge
sharper than about 48° exceeds that legitimately, so check those by eye. The
same check is available as `fillet_volume_sanity()` in raw code. `isTangentChain`
is genuinely double-edged — it also *rescues* blends that have no run-out — so
**verify, don't just try**: that's what `fillet_edges_smart` does.

---

## Replacing a body (recommended over clearing)

Don't reach for `clear_document` to start over. The safer idiom keeps history and
can't destroy unrelated work:

```python
# build the new body first, then retire the old one
retire_body(old_body)      # -> root.features.removeFeatures.add(old_body)
```

`retire_body()` is injected into every raw-code namespace. `clear_document` is
still available (now reverse-order and async), but replacement is strictly safer.

---

## Known-unstable operations (refused by the listener)

The listener actively **refuses** these calls before they reach Fusion, because
they have hard-crashed the host in practice (which kills the listener and
requires a manual add-in restart). If you send code containing them, you'll get
a `REFUSED (stability guard)` message instead of a crash:

| Call | Why refused | Use instead |
|------|-------------|-------------|
| `*.defineAsFreeMove(...)` (move-face free move) | Hard-crashes the Fusion host | Edit the parametric feature, or rebuild the body |
| `*.defineAsOffset(...)` | Not reliably available on this build | `offsetFeatures`, or a shell / offset-plane extrude |

If you find another operation that reliably crashes the host, add its call
signature to `_DANGEROUS_PATTERNS` in `MCPListener.py` and document it here.

## Diagnosing a hang or suspected crash

The listener runs jobs **asynchronously** and answers ping/state on a separate
channel, so you can always tell what's happening:

1. `heartbeat()` (or `ping_fusion()`). If it responds with `busy=True`, a job is
   still running — `job_status(current_job)` for its partial output. If it
   errors/times out, the listener is down.
2. If a `run_fusion_code` call returned "STILL RUNNING" or `budget_exceeded`,
   the job kept going — poll `job_status(job_id)` rather than re-issuing it
   (re-issuing stacks another job behind the stuck one).
3. `get_state()` is always cheap and never blocks — use it to see the active
   document and counts even mid-operation.
4. If the listener is truly down: in Fusion, **Shift+S → Add-Ins → MCPListener →
   Run** to restart it, then `get_state()` to see what survived.

A job that exceeds its budget is flagged `budget_exceeded` in the envelope (the
watchdog can't force-kill a hung main thread, but you get a clear signal instead
of a dead channel). The status still moves to OK or ERROR when the job ends, so
you learn whether it actually completed.

5. If a tool returns **AUTH ERROR**, the listener rejected the auth token —
   usually Fusion and Claude Desktop are running as different OS users, or
   the token file was deleted. Stop → Run the add-in; it writes a fresh token.
