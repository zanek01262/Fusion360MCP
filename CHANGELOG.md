# Changelog

## 1.14.0

From modelling a screw-lid box, a coat hook and an older shelf in a live Fusion session,
and fixing what got in the way. The exported plates were also sliced in Bambu Studio.
Protocol unchanged (3).

### Added
- `export_plate`: one 3MF that is ready to slice, with every part turned onto its best
  side and laid out on the bed. Copies per part; more files when one plate is not enough.
- `new_document`: an empty design with Z up, whatever Fusion's setting is;
  `assembly=True` for one that can hold several components.
- `extrude_profile`: `repeat_json` for copies in the same feature, and `offset` may be a
  parameter expression, as `distance` could already.
- `drill_hole`: `head_diameter_mm` (countersink) and `head_depth_mm` (counterbore).
- `body_name` in `drill_hole`, `tapped_hole`, `shell_body`, `sketch_on_face`,
  `measure_distance`, `cross_section`, `list_faces`, `list_edges` and `cut_prisms`.

### Changed
- `print_check`: a lid that rests on its box is no longer called a bad fit, and the
  clearance beside the contact is measured. Bridges up to 10 mm are a note, not a warning.
  A bump that holds a flat side off the bed is named with its place. Advice on the best
  side is also given for parts that fit the bed on no side.
- `join_smooth` reports an end that comes out on the far side of what it joins.
- `set_parameter` names features that stop working with the new value.
- `list_recent_designs` shows the last changed first, with dates. It was alphabetical.
- `open_document` and `document_report` say how to stand up a design that was built lying
  on its side before 1.13.0.
- Cuts and joins without a name are called `Cut_Box`, not `Part`.
- A batch that stops no longer adds a traceback of its own last line.

### Fixed
- Holes from `drill_hole` and `tapped_hole` stayed at their height when a parameter made
  the body taller, and were lost without a word. Their plane now lies on the body's top.
- `launch.py update` said "Nothing to restart" when nothing was replaced, also if Claude
  Desktop had not been restarted since the last update.

### Tests
891 tests (was 789). New: `test_export_plate.py`.

## 1.13.0

The tools know which way is up, parts stand in the slicer as they do in Fusion, and
updating is one step. Everything was run in a live Fusion session; exports were also
sliced in Bambu Studio. Protocol unchanged (3).

### Changed: up is what the ViewCube shows
Fusion designs are Z-up or Y-up. Only the views knew that: every other tool took Z for
up, so in a Y-up design parts were built lying on their side, "top" was the front, and
exports lay down in the slicer. **Z-up designs behave exactly as before.**
- `create_box`, `create_cylinder`, `box_in_component`, `drill_hole`, `tapped_hole`,
  `extrude_profile` and `loft_sections` build upwards, counting [right, back, up].
- "top", "front", "vertical" and so on mean what is on screen in `sketch_on_face`,
  `measure_distance`, `fillet_edges`, `fillet_edges_smart` and `shell_body`.
- `extrude_profile` has the plane `ground` and `loft_sections` the axis `up`, now their
  defaults. The planes xy, xz, yz and the axes x, y, z are the model's own, as before.
- `export_stl` and `export_3mf` write the part standing, and take `up` to turn another
  side up. `up="z"` keeps the model's axes, as before. `print_check` judges the part the
  way it will be exported.
- `construction_plane_tangent` takes lofts to stand upright.

### Added
- `set_up_axis`: turns the ViewCube of a design so that Z (or another axis) is up.
- `launch.py update`, or a double-click on `update.bat`: installs a new version in the
  folder Claude Desktop runs and in Fusion's add-in folder. Keeps a backup of every file
  it replaces, never replaces a newer version, puts everything back if a copy fails, and
  says what to restart. `--dry-run` only looks.
- `document_report` and `get_model_state` say which axis is up.

### Fixed
- In a 3MF of several components every part was called "Body1" in the slicer. Bodies that
  share a name now have their component's in front.
- `launch.py` finds the Claude Desktop config where the Windows app keeps it.

### Tests
789 tests (was 719). New: `test_up_axis.py`, `test_update.py`.

## 1.12.0

From an outline to a checked print, and joints that Fusion can't round. Everything
was run in a live Fusion session. Protocol unchanged (3). `print_check` and
`melt_join` need `numpy` and the new file `fusion_mesh.py` next to the server.

### Added
- `extrude_profile`: draws an outline from lines, rounded corners, arcs and smooth
  curves (or one circle, rectangle, slot or closed curve, with holes) and extrudes it
  as a new body, join, cut or intersection. Coordinates are world mm. The distance may
  be a parameter expression. It refuses an outline that crosses itself, a join that
  doesn't touch and a cut that misses, and leaves nothing behind.
- Edge picking. `select_edges` also takes `corner` (outside / inside / smooth), x and y
  ranges, `direction`, `touching` another body, `near_mm`, `body_name` and `expect`;
  `face_pair` also takes directions, `flat` and `curved`. `fillet_edges_smart` takes
  the same criteria as `pick_json`, so one call picks and rounds. If the number of
  edges is not the expected one, nothing is filleted.
- `print_check`: thin walls, slots that print shut, overhangs with their reach, parts
  in mid-air, bed contact and tipping, bed size (also turned), loose pieces, open
  meshes, and bodies that overlap, touch or are too close. Suggests a better side up.
- `melt_join`: melts bodies into one mesh with every joint rounded, at any angle. For
  forks that `join_smooth` has to leave as a crease.
- `fusion_help('parts')`, and five more entries in `fusion_help('traps')`.
- `launch.py check` reports missing numpy or `fusion_mesh.py`.

### Fixed
- `move_component` said "moved" while the part stayed at 0,0,0. Fusion pins the first
  component of a design to its parent and ignores a new position without a word. The
  part is released first, and the position is read back.

### Tests
719 tests (was 536). New: `test_profile_tools.py`, `test_print_check.py`,
`test_melt_join.py`.

## 1.11.1

### Fixed
- `export_stl` and `export_3mf` could report EXPORT FAILED for a good file, when the
  same file was exported twice within one tick of the clock (15 ms, or 2 s on a USB
  stick). They compared time stamps; now the file they read back is the proof.
- The test suite works with pytest 9.2, which broke four listener tests.

536 tests. Everything else is as in 1.11.0.

## 1.11.0

Tools for organic shapes, and exports that hold what was asked for. Everything
was measured in a live Fusion session (build 2707.1.38). Protocol unchanged (3).

### Added
- `tapered_tube`: a round tube along a smooth 3D curve, tapering evenly. Fusion
  rounds a sweep's taper to 0.1 degree, so a 10 to 5 mm tube ended at 5.06 mm;
  this one ends at 5.000, and both ends are measured. Says where a curve bends too
  tightly for the tube.
- `loft_sections`: a solid through stacked circles, ellipses, rectangles, fluted
  rings, free outlines and tips. Refuses two things Fusion builds wrong without a
  word: sections out of order, and a twist step that would flatten the pattern or
  turn it backwards (8 flutes asked to turn 30 degrees a step turned 15 the other
  way). Rectangles and polygons keep their corners while they twist, which is
  checked on the finished body.
- `join_smooth`: joins bodies and rounds each joint with the largest radius that
  fits, without picking edges. A 13-branch shelf bracket joined in one call with
  all 12 forks rounded.
- `export_3mf`: one body, or every visible body of the design as named objects.
- `export_stl(tolerance_mm=...)`: how far facets may stray from the true surface.
- `fusion_help('organic')`.

### Fixed
- `export_stl` gave the same file at every `quality`: Fusion ignores the setting.
  It now keeps within 0.1 / 0.03 / 0.01 mm (measured: 0.096 / 0.029 / 0.0099).
- `export_stl` of a solid also contained a mesh body, if one was visible.
- `export_stl` could not export mesh bodies or hidden solids.
  All three come from Fusion's exporter, which reports success each time. Both
  tools now write the file from Fusion's own triangles, read it back, and warn
  when a body is not watertight.

### Tests
534 tests (was 434). New: `test_organic_tools.py`.

## 1.10.2

Speed, and three wrong answers on organic shapes. Everything below was measured
or checked in a live Fusion session (build 2707.1.38). Protocol unchanged (3).

### Faster
- Volumes. `body.volume` measures the exact surfaces again on every read, 3 s for
  one shelled, fluted loft, and most tools read every body before and after an
  edit. The new `volume_of(body)` helper reads the same figure in under 1 ms, and
  all tools use it. `cut_prisms` next to that body: 2.2 s -> 0.1 s.
- Screenshots. `Viewport.fit()` animates for 0.55 s; the camera now fits itself.
  Five views: 2.8 s -> 0.5 s, with identical pixels. `set_view`: 0.67 s -> 0.04 s.
- Every call. The add-in looked for a finished job every 0.1 s; now the job wakes
  the waiting request. A trivial call: 116 ms -> 30 ms.
- `ping_fusion`, `heartbeat`, `get_state`, `job_status`, `fusion_help` and
  `explain_fillet_error` answer while another call waits for a long job. A ping
  during a 4 s job took 3.6 s, now about 20 ms. Everything else still runs one at
  a time, in the order it was sent.

### Fixed
- `sweep_tube_check` missed sharp corners: a 90-degree corner beside one gentle
  arc was "comfortable". It now lists each corner with its angle and position. It
  also claimed that a corner WILL self-intersect, which is wrong: Fusion mitres it
  into a hard elbow. What does fail is an end leg no longer than
  `r * tan(angle / 2)`, and that is now predicted.
- `construction_plane_tangent` preferred any cylinder over any other face, so a
  vase with a 1 mm hole got its plane inside the hole. It now takes the largest
  curved face of any kind and says which. On lofts and cones the plane is placed
  on the wall itself; it used to come out tilted and at another angle.
- `respline` said Fusion cannot add a fit point, and always replaced the curve,
  which broke every feature built on it. It now edits the curve in place, open or
  closed, with more or fewer points. Points held by a constraint are reported, a
  repeated point is refused, and features that were already unhealthy are no
  longer blamed on the edit.

### Tests
434 tests (was 330). New: `test_concurrency.py`.

## 1.10.1

A full review of both files, then a live run in Fusion (build 2705.1.30) that
found five more bugs. The fixes have regression tests. Protocol unchanged (3).

### Fixed - found by the live run
- `cut_prisms` and `commit_tool_body` failed on every cut. They looked the tool
  body up by name, but Fusion renames it when the base feature is finished, so
  the name could also match an unrelated body. They now take the base feature's
  own body.
- `project_to_surface` never projected anything: Fusion refuses to project a
  sketch into itself, and the error was hidden. The curves now go into a new
  sketch, `<sketch> projected`.
- `view_model`, `capture_views` and `set_view` could show the previous view under
  the new view's name, because Fusion turns the camera a moment later.
- `fillet_edges_smart` rejected sound fillets on small parts: a face that was only
  trimmed gets a new id, and was counted as consumed.
- `extent_mm` and the `view_model` zoom were lost when the projection changed and
  ignored in perspective, and a zoom cut off the top and bottom of its radius.
  Restoring the camera after an orthographic shot lost its distance.

### Fixed - listener
- `sys.exit()` in a job escaped into Fusion and left the job `running` forever.
- A job that called `adsk.doEvents()` could have the next job run inside it.
  The second now waits.
- On Windows a second Fusion window could bind the same port and replace the
  first one's token. It now refuses to start and says why. A failed start
  cleans up after itself.
- Refused requests with a large body, and malformed ones (non-string code, null
  budget, bad `wait_s`), got a dropped connection instead of their 401/400.

### Fixed - tools that could damage or misplace work
- `run_fusion_code_safe`: Fusion may return a different token for the same
  feature later, which made existing features look new and get deleted. Items
  are now also compared as entities.
- `wrap_cut` / `project_to_surface`: a stale face id fell back to another face
  and used that; it is now an error, as is an id found on several bodies (new
  `body_index`).
- `fillet_edges_smart`: a floor of 0 never ended, a radius below the floor was
  never tried, unresolved edge ids were skipped, and a fillet that changed
  nothing was kept as RESOLVED instead of ALREADY TANGENT.
- `import_mesh` deleted the old mesh before the new file had loaded, replaced a
  same-named mesh in another component, and failed in direct-modelling designs.
- `respline` deleted the old spline before Fusion accepted the new points.
- `activate_document` took the first partial match, so "Box" could pick
  "Box lid". Exact name first, and an ambiguous one is refused.
- `cut_prisms` and `commit_tool_body` left a stray tool body when the cut failed.
- `move_component`, `copy_component` and `list_components` used
  `Occurrence.transform`, which Fusion retired for returning wrong results.

### Fixed - results that misled
- `construction_plane_tangent` went around the body's centre, not the
  cylinder's axis, and only suited vertical cylinders.
- `list_edges` / `select_edges` averaged an edge's two ends, so arcs and hole
  rims got a wrong midpoint and the z filter missed them.
- `hole_on_face` measured the root component, so every hole in another component
  warned "NO effect" (and stopped a batch). It could also cut the wrong profile.
- Fillet volume checks expected `0.1*r^2*L`; a 90-degree edge is `0.215*r^2*L`.
- `save_document` compared with the version that was opened, so saving an old
  version was CONFIRMED by versions already there.
- A refused call was reported as PROTOCOL MISMATCH without its reason.
- `job_status` could hide output, depending on the previous call.
- `list_joints` missed joints in sub-components and as-built joints; a rejected
  joint left its helper sketches behind.
- Now flagged instead of passing as success: failed `wrap_cut` profiles, skipped
  `cut_prisms` cutters, a failed `force_delete_feature`, and a path
  `sweep_tube_check` could only partly check.
- Now refused instead of ignored or guessed: `at_mm` in `cross_section` when
  `axis` equals `span_axis`, an incomplete `view_model` zoom, an unknown
  `respline` plane, and malformed `run_batch` operations.

### Tests
330 tests (was 253). New: `test_fillet_tools.py`, `test_surface_tools.py`.


## 1.10.0

From a review of a long real-world session (an organic French-cleat hook)
that ran on 1.9.1 and fell back to raw code 76 times. Five bugs, one safety
gap, and the workarounds it kept repeating, now tools. Protocol unchanged (3).

### Fixed - saving a new design failed when Fusion's active project broke
`app.data.activeProject` raised InternalValidationError for a whole session
while `app.data.activeHub.dataProjects` worked. `save_document` and
`list_recent_designs` now resolve the project by `project_name`, else the
active project, else the hub project with the most designs - and say which.
A save-as into a folder that already holds that name is refused.

### Fixed - save_document confirmed from Fusion's flags, not the cloud
Every version save printed "CONFIRMED: modified flag cleared" with the version
unchanged; the session polled the cloud itself each time. And one save-as
returned True and cleared the flags with no cloud file. CONFIRMED now needs the
cloud: the folder lists a higher version, or the new design (polled ~20 s,
`SAVE_POLL_S`). Otherwise UNCONFIRMED, with recovery steps for a missing file.

### Fixed - terse mode hid lines of failed jobs
Compaction ran on any stdout without a trouble marker, including a job whose
status was ERROR. It now applies to clean successes only.

### Fixed - view presets assumed Z-up
Fixed eye vectors made "front" look at a Y-up design from underneath (the
session abandoned view_model after one shot). Named views now set
`Camera.viewOrientation` (the ViewCube), which follows the design's up axis,
falling back to the old presets with a note. Every capture prints the
direction it actually looked.

### Fixed - rollback counted timeline items
1.9.x compared counts, so "deleted one, created three" read as +2: it removed
two of the three new features, left one, and printed ROLLED BACK. It now
snapshots entity tokens, deletes exactly the new items, re-checks, and names
any pre-existing features the call deleted (which cannot be restored).

### Added - warning when another client drives the same Fusion
Two chats edited one document at once and deleted each other's work; the only
clue was a skipped job number. The server sends `X-MCP-Client: <id> pid <n>`;
the listener logs each job's client and returns `other_clients` (jobs since
your previous one, by log position) on every response; the server prints a
`*** WARNING` (which also stops a batch). ping / get_state / heartbeat report
other clients seen in the last 10 minutes.

### Added - tools for what the session hand-wrote
- `import_mesh(filepath, name, units, replace, visible, component_name)`:
  STL/OBJ/3MF as a mesh body in a base feature `<name> (mesh)` (Fusion's mesh
  item named `<name> mesh`); re-import replaces it and keeps its visibility.
- `capture_views(views_json, ...)`: several screenshots per call - ViewCube
  views or explicit eye/target (mm), ortho or perspective, bodies shown/hidden
  and restored, camera restored, throwaway first capture (the first after a
  change can be stale). `view_model` gained `projection`, `show`, `hide`.
- `export_f3d(filepath)`; `export_stl` gained `body_name` (solids or mesh
  bodies, any component) and `binary`, and never opens the print utility.
- `run_fusion_code_safe(..., probe=True)`: dry run - roll back everything the
  code created even on success, instead of raising on purpose.
- `math` is pre-imported for raw code.
- `fusion_help('traps')`: setSymmetricExtent takes the TOTAL length;
  visibility toggles mark the document modified; activeProject vs hub
  projects; dataFile unreadable right after save-as; the silent second
  save-as; version numbers lag saves; joint order and ground-to-parent;
  raw-point construction points; Part vs Assembly; Y-up designs.

### Tests
253 tests. New: `test_save.py` (fake cloud with lagging versions, a broken
active project, a save-as that creates nothing), `test_views.py` (a fake
Y-up viewport), `test_mesh_export.py`, client tracking over real HTTP, and the
delete-then-create rollback - the bug tests fail against 1.9.1.


## 1.9.1

Six bugs found by running the tools in a live Fusion session - each written
against the wrong API behaviour or trusting the wrong success signal, all
predating 1.9.0, none visible to the simulated-API tests. All re-verified live
after the fix. Protocol unchanged (3).

### Fixed - `drill_hole` / `tapped_hole` missed bodies built upward from XY
They sketched at z = 0 and cut toward -Z, so every `create_box` body was missed
(the no-op warning fired; volume unchanged). They now sketch on a hidden
construction plane at the target body's top (`mcp_hole_plane_z<height>mm`,
looked up by name and shared by holes at the same height) and cut down.
Verified: exact expected volume removed; a hole run deeper than the target
body leaves the body below it untouched.

### Fixed - modeled threads never applied
`ThreadDataQuery` has `allSizes` / `allDesignations` / `allClasses`, returning
sequences - not the `getAll*` methods called before. Matching now follows
Fusion's real naming: inch sizes are decimal inches, some labelled
('0.19(#10)'), and inch designations drop the '#' ('10-32 UNF'). Fit defaults
to 6H / 2B. Moved into `_modeled_thread_code()`. Verified: M3x0.5 6H,
1/4-20 UNC 2B.

### Fixed - `sweep_tube_check` could never measure curvature
`getCurvature` returns (ok, direction, curvature); it was unpacked as two
values, so every sample raised and was skipped. Evaluation errors are now
reported as a WARNING, and a straight-only path gets a sharp-corner reminder.
Verified: 10.000 mm on a 10 mm arc.

### Fixed - `joint_at_point` construction points
`constructionPoints.add` with a raw Point3D raises "Environment is not
supported" in parametric designs. Now a hidden sketch point per component
(sketch `mcp_joint_point`). Verified end to end in an Assembly design.

### Fixed - joint tools CONFIRMED joints that never solved
Fusion adds an unsolvable joint and only flags `healthState`; the tools
confirmed on joint count alone. CONFIRMED now needs health 0 AND the two joint
points coincident in world space (via `transform2`); else NOT SOLVED /
UNCONFIRMED. Fusion moves component_a onto component_b ("First component to
move is grounded"): an explicitly grounded component_a is refused before any
geometry is built, and one only grounded to its parent is freed and reported.
A joint Fusion rejects has its helper sketches deleted. Verified live: rigid
and revolute joints, origin- and point-based.

### Fixed - `ground_component(grounded=False)` left parts fixed
Occurrences also carry `isGroundToParent`; a part can have it with
`isGrounded` off and still be fixed. Ungrounding clears both, and both are read
back: CONFIRMED or NOT APPLIED. `list_components` shows each part's grounding.

### Documented
- Components need an Assembly design: Fusion Part designs allow one component
  (`create_component` fails with "Part Design documents can only contain one
  component").
- `rigid_joint` moves component_a's origin onto component_b's; it was
  described as locking the parts at their current relative position.

### Tests
- `tests/test_fusion_api_shapes.py`: fakes shaped like the real API (3-value
  curvature, `all*` thread queries, Fusion's real size catalogue).
- `tests/test_joints.py`: joints that solve, stay unsolved, report healthy but
  apart, or are rejected; both grounding flags.
- Known-bad API names added to the template check. All new tests fail against
  1.9.0. 204 tests.


## 1.9.0

A full-codebase review: one security hole, plus tools that reported success they
hadn't earned or quietly did something other than asked. **Protocol 2 → 3:
update both files.**

### Security - web pages could run code through the listener
Loopback binding keeps the network out, not the browser. A page could POST
`text/plain` to `127.0.0.1:8765/exec` (no CORS preflight needed), and the
listener executed it; DNS rebinding reached it too.
- Every request must carry a `Host` of `127.0.0.1` / `localhost` (403
  otherwise).
- Every request except `/ping` must carry `X-MCP-Token` matching a random token
  the add-in writes to `~/.fusion_mcp/listener_token` at startup (401
  otherwise). The server reads the file on every request, so an add-in restart
  needs no server restart.
- Refusals carry version + protocol; the server turns them into an actionable
  AUTH ERROR.

### Fixed - `run_fusion_code_safe` rollback was a no-op that reported success
Called `TimelineObject.deleteMe()`, which does not exist, inside `except: pass`,
then printed ROLLED BACK unconditionally. Now:
- deletes via `.entity.deleteMe()`, only the features the call itself inserted
  at the marker (never ones already past a rolled-back marker);
- verifies the timeline count and prints ROLLBACK INCOMPLETE when it isn't back;
- says NO ROLLBACK on direct-modelling documents.

### Fixed - `ping_fusion` warned on every correct 1.8.x install
Listener was still `1.7.0` after server-only releases. `LISTENER_VERSION` now
tracks `SERVER_VERSION`; `tests/test_versions.py` enforces it.

### Fixed - `get_model_state` reported UNSAVED when app.data was unavailable
Now UNKNOWN, matching `document_report` - UNSAVED leads to saveAs and a
duplicate design.

### Fixed - a job that overran its budget stayed `timeout` forever
The watchdog now sets `budget_exceeded` and the status still ends ok/error, so
the caller learns whether a long operation landed.

### Fixed - exports could CONFIRM a stale file
CONFIRMED now needs the file's mtime to change during the call; `export_dxf`
checks `saveAsDXF`'s return value.

### Fixed - `tapped_hole` silently picked wrong drills
Case-insensitive parsing; metric drill = major − pitch (fine pitches correct);
unified #0-80 to 3/4-16 from a table; unknown sizes are an ERROR with nothing
cut; new `tap_drill_mm` override. Modeled threads: exact designation match, inch
thread type for unified sizes, correct `createThreadInfo` argument order, and a
WARNING with the reason when no match exists (no more `sizes[0]` fallback).

### Fixed - component lookups
Replaced 16 copies of an inline loop with injected `find_component` /
`find_occurrence`. Occurrence names (`Screw:3`) address individual copies;
misses and ambiguous component names raise with the valid names. 11 tools used
to fall back to the root component silently on a miss.

### Fixed - `run_batch(stop_on_error=True)` ignored reported failures
Each op's output is captured; ERROR / WARNING / *** / FAILED / NOT CREATED /
REFUSED / MISMATCH / UNCONFIRMED stops the batch. A tool rejecting its own
arguments now fails the batch with that tool's message.

### Fixed - hole tools ignored `body_index`
`drill_hole`, `tapped_hole` and `hole_on_face` set `participantBodies`.

### Fixed - `launch.bat` could not find `python` without the `py` launcher
`%ERRORLEVEL%` inside a `( )` block expands at parse time; now `if not
errorlevel 1`. Exit code is propagated.

### Fixed - timeout message named the previous job
`_last_job_id` is cleared before each request.

### Smaller fixes
- Code is no longer re-indented by `run_fusion_code_safe` / `run_batch` (it
  rewrote multi-line strings); each runs as a compiled string. `_indent` removed.
- Silent defaults are now errors: joint `motion`/`axis`, offset-plane `base`,
  `fillet_edges`/`fillet_edges_smart` `which`, STL `quality`, empty
  `box_in_component` name.
- `move_component` keeps rotation; `copy_component` copies keep the source's.
- `fillet_edges_smart` / `fillet_preview` gained `component_name` and build the
  fillet in the body's own component.
- Sliver threshold 0.05 mm² in `shell_body` and `get_model_state` (was 0.01).
- `fillet_edges` no-match is a WARNING (was WARN, which nothing treated as
  trouble).
- `construction_plane_tangent` names and hides its reference sketch.
- `view_model` uses a per-call temp file.
- Same-named open documents are no longer both marked active (`get_state`,
  `document_report`); an unresolvable tie shows `?`.
- The watchdog exits on Stop (it leaked a thread per Stop → Run).
- Fillet-error hint referenced a nonexistent `sweep_tube()`.
- Dead second `return` in `list_edges`.
- `launch.py`: checks protocol/version/token; finds the server path anywhere in
  the config args; `serve` uses a subprocess on Windows (execv broke MCP
  Inspector's stdio); reads the config as UTF-8; points at docs/INSTALL.md.

### Project
- `tests/` (178 tests, no Fusion needed) and a GitHub Actions workflow
  (Windows + Linux, Python 3.10 / 3.12).
- `docs/render_pdfs.py` reads the version from the server.
- Generated PDFs untracked (`docs/pdf/` ignored); attach them to releases.
- `mcp[cli]>=1.2.0,<2`.


## 1.8.1

Two regressions found by stress-testing 1.7.0/1.8.0 rather than assuming they
were sound. Both were introduced by the optimization work itself.

### Fixed - `run_batch` could fire a destructive operation during collection
`run_batch` used a DENYLIST of non-batchable tools, so anything not listed ran
for real during what should have been a dry collection pass. Verified: batching
`clear_document` actually WIPED the document and then reported the batch as
failed - data loss plus a misleading error.

Now fail-safe:
- An explicit **allowlist** (27 geometry/parameter tools). A tool omitted simply
  cannot be batched, instead of silently executing.
- Every operation is validated **before** collection mode is entered, so an
  invalid batch has no side effect at all.
- `_send_async` refuses outright while collecting, so the async path cannot fire.
- A reentrant lock around collection, so a concurrent call cannot be swallowed
  into the batch buffer and silently never executed.

### Fixed - terse mode hid the body of report tools
The 1.8.0 compaction dropped indented continuation lines, but the entire output
of `document_report` is indented - so the tool built specifically to prevent
wrong-document overwrites was reduced to its first line. `get_state`'s
open-document list, `list_faces`, `cross_section` boundaries and others were
affected the same way.

Compaction is now opt-in per call: 18 report tools pass `compact=False`, because
their body IS the detail. Action tools still compact on clean success, so the
token saving is retained where it was actually free.


## 1.8.0

The remaining measured optimizations from the 1.7.0 profiling pass.

### Claude tokens
- **Terse-on-success output (`set_verbosity`).** Detail is valuable exactly when
  something is WRONG; on a clean success it is pure token cost paid on every
  call. Indented explanatory lines are now hidden when the payload contains no
  trouble marker (***, WARNING, ERROR, FAILED, UNCONFIRMED, MISMATCH, REFUSED,
  Traceback, no-op, STALE). Any one of those disables compaction for the whole
  payload, so failures always print in full. `set_verbosity('full')` restores
  everything.

### Host compute
- **Face-iteration caps.** `get_model_state` computed the area of every face of
  every body to count slivers, and `list_faces` measured every face before
  capping the output - each area/centroid read is a kernel query. Both now bound
  at 4000 faces and say so, instead of stalling on a dense model.
- **`cross_section` refines boundaries by bisection** instead of scanning
  uniformly. A uniform scan wastes queries deep inside solid regions and still
  only resolves boundaries to span/N. Now: coarse pass, then ~8 bisections per
  transition. Measured on a hollow box with walls at 10.700/49.300 mm: reported
  10.699/49.301 mm from 47 kernel queries, versus 1.94 mm precision from the old
  31-query uniform scan - roughly 1900x better precision for 16 extra queries.
  Also reports span widths and the query count.

### Round trips
- **`job_status` documents polling backoff** (~5s, 10s, 20s, then 30s). Each
  poll is a round trip that returns the whole accumulated stdout again;
  get_state is cheaper when only liveness is needed.


## 1.7.0

Optimization pass - measured, not guessed.

### Host CPU (a regression introduced in 1.6.0)
- **The identity refresh was a 4-second heartbeat.** It queued a Fusion
  main-thread job every 4 seconds for as long as Fusion was open (~21,600
  interrupts/day), each enumerating every open document and touching dataFile -
  which raises, expensively, on builds where app.data is broken. Cost was paid
  continuously even when nobody was using the tool. It is now LAZY: /state
  requests a refresh only when its cache is actually stale, coalesced to at most
  one in flight and one per 2 s. Idle cost is now zero.

### Speed - round trips
- **`run_batch(operations_json)`** fuses N tool calls into ONE round trip and ONE
  Fusion job. Every tool call otherwise costs a full hop (model -> server ->
  HTTP -> main thread -> back), so ten holes cost ten hops. Each operation still
  prints its own output and per-step volume deltas; stop_on_error aborts at the
  first failure. Verified: a 5-operation batch used 1 round trip instead of 5.
  Not for steps whose arguments depend on an earlier step's result.

### Claude tokens
- **Tool schemas are sent on EVERY request.** Measured at ~5,488 tokens. Seven
  of the largest docstrings were trimmed to their imperative warnings, with the
  reference material moved to a new on-demand **`fusion_help(topic)`** tool
  (topics: helpers, planes, traps, workflow). Now ~4,677 tokens - a saving of
  **~811 tokens on every request**, roughly 40k over a 50-turn session.
- **`view_model` resolution is now a parameter, defaulting to 800x600 instead of
  1200x900.** An image costs about (w*h)/750 tokens, so the default drops from
  ~1,440 to ~640 - **~800 tokens saved per screenshot**, the single biggest
  per-call saving. Raise it only when judging fine detail; 640x480 (~410 tokens)
  suffices for a quick sanity look.


## 1.6.1

Audit for other instances of the bug class behind 1.6.0 (implicit target /
unverified success). Found four more, all real, all fixed.

- **40 tools assumed `app.activeProduct` IS a Design.** It is not, in the
  Drawing, CAM, Render or Simulation workspace - `.rootComponent` then fails
  obscurely or targets something unexpected. All 40 now route through an
  injected `_require_design()` that raises a clear error naming the actual
  product type and document, and telling the user to switch workspace.
- **Exports announced success without checking.** `em.execute()`'s return value
  was discarded and the tool printed "exported ..." regardless - the same
  "thinks it saved but it didn't" failure applied to files. STEP/STL/DXF now
  verify the return value AND that the file exists with non-zero size, printing
  CONFIRMED with the byte count or an explicit failure.
- **`set_parameter` never read back.** Fusion silently rejects or clamps an
  expression it does not accept, so a parameter could report as set to 50 mm
  while holding something else. It now reads the stored expression back and
  reports CONFIRMED or MISMATCH with both values.
- **Joints reported success without verifying.** `joints.add()` returning
  without error does not mean a joint exists. Now checks the joint count
  increased.
- **`clear_document` - the most destructive tool - checked nothing.** It now
  prints the target document name, lineage, and current contents before
  deleting anything.


## 1.6.0

Document identity. Claude could not reliably tell which document was open, which
produced the worst failures in the project: overwriting an unrelated design,
starting a new document instead of continuing in the open one, and reporting a
save that never happened. Four compounding root causes, all fixed.

- **`doc.dataFile` routes through `app.data`.** When app.data is dead (common on
  this build, survives a Fusion restart), lineage read as missing - and the old
  logic treated "no lineage" as "never saved", so it called `saveAs` and created
  a DUPLICATE of a document that was already saved. `save_document` now tries the
  NON-DESTRUCTIVE `doc.save()` first whenever lineage is unreadable, and refuses
  to fall back to `saveAs` without explicit `force_new_lineage=True`. Verified:
  in that scenario it now makes zero saveAs calls.
- **Identity was a stale cache.** `get_state` only refreshed after a job ran, so
  switching documents in the Fusion UI left it reporting the previous one. The
  listener now refreshes identity on a timer, and `/state` reports its own
  snapshot age and a `fresh` flag.
- **`isSaved` was the sole branch signal.** Every identity signal (`isSaved`,
  `isModified`, `dataFile`, version, folder) is now read INDEPENDENTLY and
  reported side by side, so a contradiction is visible instead of collapsed.
- **No visibility of open documents.** `document_report()` is a live,
  authoritative read listing EVERY open document and which is active, ending in
  an explicit verdict that distinguishes "never saved" from "cannot tell".
  `activate_document(name_or_index)` binds work to the user's document.
- **Saves are now verified, not assumed.** `save_document` reports version
  before/after and prints CONFIRMED only when an independent signal agrees
  (version bump / modified cleared / lineage appeared); otherwise UNCONFIRMED,
  with instructions not to report the document as saved.


## 1.5.0

Round-2 field report (organic modelling: spline surfaces of revolution, lofted
bifurcation, swept elbows, ~15 fillet campaigns).

### Added - edge selection & fillet verification (the biggest gap)
- **`select_edges(...)`** - predicate selection by adjacent **surface-type pair**,
  z range, and length, returning tempIds. `which=all/vertical/top` could not
  express what every real fillet needs, so the good search logic in
  `fillet_edges_smart` was locked behind a selector that couldn't reach it - the
  same ~30-line predicate was hand-rolled about fifteen times in one session.
- **`list_edges` now reports the surface-type pair** (e.g. `Cylinder|Cone`), so
  callers stop re-implementing the classifier.
- **`fillet_edges_smart` accepts `edge_tempids`** and now verifies **topology as
  well as volume**: it reports which faces disappeared and warns when a face
  smaller than `4r^2` was consumed. Round 1's failure was a fillet that ADDED
  geometry far away; this session's was the inverse - a 2.0 mm fillet that ate a
  1.3 mm rim annulus and rounded the tube ends away while the volume delta
  (-18 mm^3 vs ~28 expected) passed every threshold.
- **`fillet_preview(...)`** - shows the affected faces and flags any smaller than
  `4r^2` BEFORE committing.
- **A zero volume delta is now reported as a RESULT, not a failure** - it means
  the surfaces already meet tangentially and need no fillet.

### Added - escape hatches
- **`force_delete_feature(name)`** - resolves a MUTUAL-REFERENCE DEADLOCK where
  two features each blame the other and neither suppress nor `deleteMe()` works
  in any order. Rolls the marker back before deleting (what the Fusion UI does),
  then reports what else broke. This turned a blocked session into a 2-minute fix.
- **`sweep_tube_check(...)`** - measures a path's minimum curvature radius against
  the tube radius. `ASM_SELF_INTER` blames the profile/taper, but on a circular
  profile the PATH is the cause.
- **`respline(...)`** - rebuild a fitted spline with new fit points (Fusion can
  move but not add them). States honestly that downstream references break, and
  reports which features became unhealthy.

### Fixed
- **Degenerate-edge crash.** Tangentially-meeting lofts leave zero-length edges
  with <2 faces; `e.faces.item(1)` raised `Bad index parameter`. Guards are now
  inside the listener helpers (`edge_ok`, `safe_edges`, `edge_face_pair`) and
  every edge-walking tool, so callers stop rediscovering it via traceback.
- **`explain_fillet_error` knew almost none of the codes.** Added
  `ASM_ABL_NO_GEOM_EF`, `ASM_ABL_CVXTY_VIOLATION`, `ASM_BL_NO_VTX_GEOM`,
  `ASM_BL_CHG_PT_COMPLEX_VERT`, `ASM_BL_CANNOT_REORDER`, `ASM_INCONS_VERT_ATT`,
  `ASM_SELF_INTER`, `FILLET_NO_EDGE_FOUND`, `EDGE_REFERENCE_LOST`.
- **`refresh_geometry()`** - `computeAll()` does not guarantee a fresh
  `body.volume`; identical readings after a sketch edit nearly led to concluding
  a correct edit had failed.
- **`path_report(path)`** - segment count + length, so a mis-chained path (which
  silently produces a short sweep) is visible.

### Notes on "did not land" items
- **clear_document (item 5):** real, and fixed in 1.4.1 - the 1.4.0 rewrite was
  correct but kept a fallback that still bulk-deleted bodies, the exact hang path.
- **YZ docstring (item 7):** corrected in 1.4.0. The docstring now carries its
  own version stamp, because Claude Desktop caches tool schemas at startup - a
  fixed docstring can still *display* stale without a full restart.
- **app.data (item 6):** `save_document`'s fallback works and is verified.
  `open_document` / `list_recent_designs` genuinely cannot be worked around; this
  is now stated plainly rather than implied.
- **`ping_fusion` reports both server and listener versions** and warns when they
  differ (added 1.4.1) - a stale *server* previously produced no mismatch signal.


## 1.4.1

Follow-up to two field reports that turned out to be **version mismatch** - both
symptoms were v1.2.1 behaviour, and both were already fixed in 1.4.0. The real
finding was that nothing made that diagnosable, plus one genuine remaining
hazard.

- **`clear_document` fallback sweep hardened.** The 1.4.0 rewrite used
  reverse-order `entity.deleteMe()` correctly, but kept a fallback that still
  bulk-deleted `bRepBodies` - the exact path that hung for 10+ minutes on a
  parametric document. That sweep now runs ONLY when there is no timeline
  (direct-modelling docs). On a parametric doc with leftovers it reports what
  remains and points at `retire_body()` instead of grinding. Verified: zero bulk
  deletes on a parametric doc.
- **`ping_fusion` now reports BOTH server and listener versions** and warns when
  they differ. The existing protocol handshake only caught a stale *listener*;
  a stale *server* (this case) produced no mismatch signal at all, so an old
  docstring and an old code path looked like live bugs.


## 1.4.0

Fixes from a full modelling session (splitter funnel). Several of these were
silent-wrong-geometry bugs, which are the expensive kind.

### Fixed (P0 - wrong facts that produced wrong geometry)
- **The documented YZ sketch-plane mapping was WRONG.** Docs claimed
  `sketch X -> world Y, sketch Y -> world Z`; measured behaviour is
  `sketch X -> world -Z, sketch Y -> world +Y`. Building off the wrong mapping
  yields a body with a correct bounding box and correct profile area that only
  reveals itself several operations later. Docstring corrected, and new injected
  helpers `P_xy/P_xz/P_yz` (world mm in, correct sketch point out) plus
  `verify_plane_mapping(sketch)` mean nobody has to reason about it.
- **`report_volume_delta` cried wolf on every Join.** It summed ALL bodies, so a
  Join that merges two bodies is volume-neutral and got flagged as a no-op -
  training you to ignore the one warning that matters. Now takes a
  `capture_state(target_body)` snapshot and warns only when body count AND
  volume are both unchanged.
- **Nothing detected silent geometry destruction by fillets.** A tangent-chained
  1.5 mm fillet propagated ~20 mm and reverted a bore radius, reporting success
  with a valid body and no slivers. `fillet_edges` now checks the volume delta
  against `~0.1*r^2*L` and warns on an order-of-magnitude overshoot;
  `fillet_volume_sanity()` exposes the same check to raw code.

### Fixed (P1 - broken tools)
- **`export_stl` was unusable at every quality setting.** The enum names
  `*QualityTriangleMeshRefinement` do not exist on this build; the real members
  are `MeshRefinementLow/Medium/High/Custom`. Now uses those, with a graceful
  fallback that prints the available members if they change again.
- **`app.data` failures killed save/list/open for a whole session.**
  `save_document` now detects `InternalValidationError`, falls back to
  `doc.save()` for an already-saved document (the path that does work), and says
  clearly that a new lineage needs the Fusion UI. `list_recent_designs` explains
  the failure instead of returning a bare error.
- **`clear_document` hung for 10+ minutes and took Fusion down.** Reimplemented
  as reverse-order `item(i).entity.deleteMe()` (TimelineObject has no
  `deleteMe`) with `progress()` per feature, and it now runs through the async
  job system by default so the channel is never blocked.

### Fixed (P2)
- **Bodies added via `BaseFeature` return a stale reference** -
  `ALL_TOOL_BODY_REFERENCE_LOST` when reused as a Combine tool. `cut_prisms` and
  `commit_tool_body()` now re-fetch by name after `finishEdit()`. This was a real
  bug in code shipped in 1.3.0.

### Improved (P3 - observability)
- **`view_model`**: added `bottom`; an unknown orientation is now an ERROR
  instead of silently returning the previous view; added
  `zoom_x/y/z_mm` + `zoom_radius_mm` to frame a small detail instead of always
  fitting the whole model.
- **`cross_section`**: added `at_a_mm` / `at_b_mm` to pin the held axes, so you
  can scan through a specific feature rather than the bbox mid-plane.
- **`fillet_edges_smart`** - searches tangent-chain on/off x descending radii,
  verifies volume delta, rolls back overshoots, reports what worked.
  **`explain_fillet_error`** translates raw ACIS/ASM codes into fixes.
- **`smallest_faces(body)`** prints the actual smallest face areas;
  `sliver_face_count` threshold raised to 0.05 mm^2 (0.010-0.014 mm^2 faces are
  visible artifacts that the old cutoff missed).
- **Transport timeouts** now return a structured RUNNING status naming the job
  id, with an explicit "do not re-issue" note - a timed-out call had already
  completed a save in one case.
- **`retire_body()`** + docs for the replace-a-body idiom
  (`removeFeatures.add(old)`), which is strictly safer than clearing.

### Docs
- New "API traps on this build" section in TOOLS.md covering the plane mapping
  table, `TimelineObject.entity`, stale BaseFeature handles, `is`-comparison on
  sketch entities, `addByCenterStartSweep` normalisation, `setMidRadii` list
  types, `app.data` failures, and silent fillet propagation.


## 1.3.0

Security fix plus the curved-surface toolset the docs already promised.

### Fixed (P0)
- **SECURITY: argument injection.** Tool arguments were pasted directly into
  Python source text, so a filepath or name containing a quote broke out of the
  literal and executed arbitrary code inside Fusion. All ~22 interpolation sites
  now emit proper Python literals via `repr()`. Verified by executing generated
  code for 9 tools x 7 adversarial payloads (63 runs) with an injection canary:
  zero escapes.
- **P0: Windows paths raised SyntaxError.** Same root cause - `C:\parts\x.step`
  was pasted raw, so backslashes became escape sequences. Fixed by the same
  change; paths with backslashes, trailing separators and apostrophes now work.

### Added (P1)
- **`wrap_cut`** - wrap a flat sketch onto a non-planar face and cut/emboss to
  depth. Previously referenced by the docs but MISSING from the build, so
  following the instructions led straight into a wall. Uses the correct
  `EmbossFeatures.createInput(profiles, faces, depth)` signature (negative depth
  cuts), cuts per-profile with individual volume checks, and reports
  ok/no-op/failed counts with sector guidance.
- **`project_to_surface`**, **`construction_plane_offset`**,
  **`construction_plane_tangent`**, **`sketch_axis_map`** - the supporting cast
  the wrap workflow needs. The construction-plane tools replace
  `ConstructionPlaneInput.setByPlane`, which is environment-blocked here, and
  echo world position so unit slips surface immediately.
- **`cut_prisms`** + injected **`tbm()`** / **`commit_tool_body()`** helpers -
  many prism cuts in ONE timeline feature via `TemporaryBRepManager`. Depends on
  neither construction planes nor face tempIds, so it sidesteps the two most
  fragile things in this environment.

### Docs
- TOOLS.md gains a curved-surface section and a TemporaryBRepManager section
  with a worked example.


## 1.2.1

Fixes from a project-wide review triggered by a real degraded-state incident
(old listener + new server = every payload empty while status read OK).

- **CRITICAL: switched to ThreadingHTTPServer.** The v1.2.0 listener used a
  single-threaded HTTPServer, so while `/exec_sync` held the one HTTP thread
  waiting on a job (up to ~110s), `/ping` and `/state` could not answer -
  silently defeating the "separate always-responsive channel" design. Verified
  fixed: ping now answers instantly during a blocked sync call.
- **Version/protocol handshake.** The listener now reports
  `listener_version` + `protocol` in every response; the server checks it and
  returns a loud PROTOCOL MISMATCH message with exact fix steps when the add-in
  is stale - instead of silently rendering empty payloads as STATUS: OK. This
  makes the incident that prompted this release impossible to miss.
- **Fail-loud capture health.** Envelopes include `stdout_bytes`; the server
  marks ok-but-silent results with "(no output captured)".
- **Job-store pruning.** Finished jobs are capped at the 50 most recent so
  long sessions don't grow memory unboundedly.
- **Docs:** INSTALL now warns that Fusion loads the add-in from its AddIns
  folder, not from wherever the project files live - updating one does not
  update the other.


## 1.2.0

Async execution and document safety — driven by a second round of real-use
feedback. The core fix: a 4-minute timeout that told you nothing about what
actually happened in Fusion. Execution is now decoupled from the HTTP response.

### Added — async job model (the big one)
- **Listener is now async.** `POST /exec` enqueues a job and returns a `job_id`
  immediately; the operation runs on the main thread and is polled via
  `GET /job/<id>`, which returns a structured envelope
  (`status`, `stdout`, `traceback`, `elapsed_ms`) and **partial stdout while
  still running** (incremental progress).
- **`run_async(code)` + `job_status(job_id)`** tools for long operations that
  shouldn't block. Plus a `progress(msg)` helper to mark stages visible mid-run.
- **Ping/state on a separate channel.** `GET /ping` and `GET /state` are served
  from cache without the main thread, so they STAY RESPONSIVE during (or after)
  a hung operation. A hung op and a dead listener are now distinguishable.
- **`get_state()`** — cheap, guaranteed-fast document identity + counts (no
  geometry work). The safe first call for crash recovery.
- **Structured result envelope, always.** Every execution returns
  status/stdout/traceback/elapsed; no more bare "no result received". The sync
  path returns partial output and a job id if the op outlives the wait.
- **Watchdog** flags jobs that exceed their budget as `timeout` (clear signal
  rather than a dead channel).

### Added — document safety
- **Document identity surfaced everywhere.** `get_state` and `get_model_state`
  lead with the active document **name + lineage id**, preventing wrong-document
  overwrites.
- **`save_document(name, create_new=False)`** now reports **which lineage it
  versioned**, and `create_new=True` saves a brand-new lineage so a new part
  never buries an unrelated design's history.
- **`list_versions(design_id="")`** — read-only enumeration of a lineage's saved
  versions, so a bad save is recoverable and the user can be pointed to the exact
  version to promote.
- `open_document` reports the new active lineage.

### Added — documentation
- Sketch-plane / axis mapping (XY/XZ/YZ + offset planes, incl. the XZ→world-−Z
  inversion) documented in `run_fusion_code`'s docstring.

### Notes
- `run_fusion_code` uses the bounded sync path (~100s) then hands off to polling;
  no behavior change for short ops.
- Volume-delta no-op detection and the `mm()` unit helper shipped in 1.1.0 and
  already cover two earlier feedback items.

## 1.1.0

Observability, diagnostics, and stability. Injected unit/observability helpers
(`mm()`, `assert_scale()`, `report_volume_delta()`, etc.); auto volume-delta
reporting with no-op warnings on cut/shell tools; `cross_section()`,
`list_faces()`, `list_edges()`, `heartbeat()`; listener-level refusal of known
host-crashing calls; richer `get_model_state()`.

## 1.0.0

First public release. Fusion 360 add-in listener + MCP server with ~30 tools
(primitives, parameters, faces, assemblies/joints, measurement, visual feedback,
export, persistence), preflight launcher, and full docs.
