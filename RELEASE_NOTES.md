# v1.14.0 — From the design to the plate

Three real parts were modelled with 1.13.0: a box with a screw-on lid, a coat hook, and a
shelf from an older version. This release fixes what got in the way.

- **Parts come out ready to print.** `export_plate` turns every part onto the side it
  prints best on and lays them out on your bed, in one 3MF. "Four boxes and five lids"
  works too; what doesn't fit goes onto a second plate.
- **A new design starts the right way up.** `new_document` opens an empty design with Z
  up, whatever your Fusion setting is.
- **Parts stay together when you change a size.** Make the box taller, and the lid goes
  up with it (`offset="box_h"`), and so do holes drilled into its top. Before, holes
  stayed at the old height and disappeared. If a new value does break a feature, you
  are told which.
- **Less repeating.** Four posts or six vents are one step, and holes can have room for a
  screw head, countersunk or flat.
- **Print advice that fits real parts.** A lid resting on its box is no longer called a
  bad fit: you get the clearance instead. Small holes in a wall are no warning. And if a
  stem pokes out of the back of its plate, both `join_smooth` and `print_check` say where.

**Changed behaviour to know about:** `list_recent_designs` now really lists the last
changed designs first. Cuts without a name are called `Cut_Box` in the timeline instead
of `Part`. Holes that exist already stay as they are; only new ones follow the top.

Limits: `export_plate` lays parts out by the rectangle around them, so your slicer's own
arranging may pack odd shapes closer. Holes in a rounded top still don't follow it.

# What 1.13 brought

Up is up.

- **Top means top.** Fusion designs have either Z or Y pointing up. Until now only the
  screenshots followed that; the tools always took Z. In a Y-up design parts were built
  lying on their side, and "drill from the top" drilled from the front. Now every tool
  means what you see on screen. In a Z-up design nothing changes.
- **Parts stand in the slicer as they do in Fusion**, from `export_stl` and
  `export_3mf`, and `print_check` judges them that way. When it says another side up
  prints better, the export takes that too (`up="-z"`).
- **Updating is one step.** Double-click `update.bat` in the new version's folder (macOS:
  `./launch.sh update`). It copies the files where they belong, keeps the old ones as
  backups, and says what to restart.
- **Checked in a real slicer.** A melted mesh and a 3MF with several parts were loaded
  and sliced in Bambu Studio: nothing to repair, the right sizes. Parts in a 3MF are now
  named after their component instead of all being "Body1".

**If you have a Y-up design that an earlier version built, read this.** Its parts lie on
their side on screen, and are now exported that way too. Ask Claude to run
`set_up_axis("z")` once in that design: it turns the view, not the parts, and everything
stands. Or export with `up="z"`, which gives the same file as before. Ask "which way is
up in this design?" if you are not sure.

Y-up is a setting: Preferences → General → Default modeling orientation. New, empty Y-up
designs can be switched with `set_up_axis("z")` too; Claude is told to do that before it
starts to build.

# What 1.12 brought

From an outline to a checked print.

Four additions, all for parts that end up on a 3D printer:

- **`extrude_profile`** draws an outline from lines, rounded corners, arcs and smooth
  curves, and extrudes it in one call: a new body, a join or a cut.
- **Fillets land on the edges you mean.** Describe them ("outside corners that touch
  the board") and say how many you expect. If the number is different, nothing is
  rounded, and you see what was found.
- **`print_check`** looks for thin walls, slots that print shut, overhangs, parts in
  mid-air, parts too big for the bed, and parts too close together. It gives the place
  of each problem, and says when another side up would print better.
- **`melt_join`** rounds the joints Fusion can't, such as forks at narrow angles. It
  melts the parts into one watertight mesh. Your solids are kept, hidden. A mesh can't
  be edited like a solid, so do this last.

**One fix to know about:** `move_component` reported success for the first component of
a design while it stayed where it was. If you built an assembly with an earlier
version, check where its first part is.

**1.12.0 and later need one more file and one more library.** See Upgrading below.

Limits: `print_check` samples the surface, so "nothing found" is no proof; still look at
the slicer's preview. A `melt_join` of several branches can take most of a minute.

# What 1.11 brought

Organic shapes without hand-written code.

Branches, handles and vases used to need long scripts of raw Fusion code. Three
new tools build them and check their own work:

- **`tapered_tube`** sweeps a tapering tube along a smooth curve, and ends at
  exactly the radius you asked for.
- **`loft_sections`** builds a solid through stacked cross-sections: circles,
  ellipses, rectangles, fluted rings, free outlines, rounded tips.
- **`join_smooth`** joins the parts and rounds every joint with the largest radius
  that fits. The 13 branches of a real shelf bracket went together in one call,
  with all 12 forks rounded.

**`export_3mf`** is new too: units and body names included, one body or the whole
design.

**If you print from STL, read this.** Fusion's own exporter, which `export_stl`
used until now, gives the same file at every quality setting, and adds a visible
mesh body to the file of a solid. If you exported a solid while a mesh body was
visible, check that STL in your slicer. Now you choose the tolerance
(`tolerance_mm`), only the body you name is in the file, and the file is read back
before the tool says it was exported. Mesh bodies and hidden bodies export as well.

**Changed behaviour to know about:** `quality` now has an effect, so an STL may
have more or fewer triangles than before.

1.11.1 is 1.11.0 plus one fix: exporting the same STL or 3MF twice in quick
succession no longer reports a failure that did not happen.

# What 1.10.2 brought

1.10.2 removes the waiting that built up in long modelling sessions, and fixes
three tools that gave wrong answers on lofts, vases and swept tubes.

| | 1.10.1 | 1.10.2 |
|---|---|---|
| Any small call | 116 ms | 30 ms |
| Five screenshots | 2.8 s | 0.5 s |
| `cut_prisms` next to a shelled, fluted loft | 2.2 s | 0.1 s |
| `ping_fusion` during a 4 s job | 3.6 s | 0.02 s |

- **`sweep_tube_check` finds sharp corners**, and says what Fusion does with them:
  a hard mitred elbow, or a failure if the end leg is too short.
- **`construction_plane_tangent` uses the wall, not a small hole in it**, and the
  plane lies on lofted and conical walls instead of beside them.
- **`respline` reshapes the curve in place**, with more or fewer points, so the
  features built on it survive.

The volume and small-call speed-ups are in the add-in, so update **both** files.

**Changed behaviour to know about:** `construction_plane_tangent` may choose
another face than before on a body whose largest curved face is not a cylinder;
it prints the one it used. `respline` keeps the curve unless Fusion refuses.

# What 1.10.1 brought

1.10.1 is 1.10.0 plus the fixes from a line-by-line review of both files and a
live run in Fusion. Those fixes come first; everything after them is what 1.10.0 added.

A real project — an organic French-cleat hook, designed over two days — ran
on 1.9.1 and fell back to raw Fusion code 76 times. Reading back through it
turned up five bugs, one safety gap, and a set of workarounds it kept
re-writing by hand. This release fixes the bugs, closes the gap, and turns
the workarounds into tools.

## Upgrading

Double-click `update.bat` (macOS/Linux: `./launch.sh update`) in the folder of this
version. It replaces what is installed and says what to restart. Or by hand; the
versions of the server and the add-in move in lockstep:

| File | Goes to |
|---|---|
| `fusion_mcp_server.py` | your project folder (whatever `claude_desktop_config.json` points at) → restart Claude Desktop |
| `fusion_mesh.py` (new in 1.12.0) | the same folder as `fusion_mcp_server.py` |
| `MCPListener.py` | `%appdata%\Autodesk\Autodesk Fusion 360\API\AddIns\MCPListener\` → Shift+S → MCPListener → **Stop → Run** |

- **From any earlier version:** run `python -m pip install -r requirements.txt` once,
  with the Python that Claude Desktop starts. It adds `numpy`, which `print_check`,
  `export_plate` and `melt_join` need. All other tools work without it.
- **From 1.9.x or later:** same protocol (3), same auth token.
- **From 1.8.x or earlier:** 1.9.0 changed the wire protocol and added an auth
  token; see the v1.9.0 release notes.

Then run the preflight (`launch.bat` / `./launch.sh`) or ask Claude to
**"Ping Fusion."** Expect `server v1.14.0 | listener v1.14.0`.

## Fixes from the review and the live run (1.10.1)

- **`cut_prisms` and `project_to_surface` work.** Neither had ever succeeded in a
  real Fusion session: the first looked up its tool body by a name Fusion
  changes, the second projected a sketch into itself, which Fusion refuses. The
  projected curves now land in a new sketch.
- **Screenshots show the view you asked for.** A view could be captured before
  Fusion had turned the camera, so "front" could be a picture of the last angle.
  Zooms and `extent_mm` now frame exactly the size given, in both projections.
- **A failed `run_fusion_code_safe` can't delete existing features.** Fusion may
  give the same feature a different token later, which made old features look
  new to the rollback.
- **Wrong targets are refused, not guessed.** A stale face id made `wrap_cut` cut
  another face, and `activate_document("Box")` could pick "Box lid".
- **The old version goes last.** `import_mesh` and `respline` deleted the old
  mesh or curve before the new one had loaded.
- **`fillet_edges_smart` does what it says.** A minimum radius of 0 hung Fusion,
  a fillet that changed nothing was reported as resolved, and sound fillets on
  small parts were rejected as having consumed a face.
- **Holes in components no longer warn "no effect"**, tangent planes follow the
  cylinder's own axis, and arcs and hole rims report their true midpoint.
- **The add-in recovers from more.** `sys.exit()` in a script no longer blocks it,
  a second Fusion window can't take over the port, and bad requests get an
  answer instead of a dropped connection.

`CHANGELOG.md` has the full list.

**Changed behaviour to know about:** several calls that used to guess now return
an error: stale or ambiguous ids and names, zero sizes, and arguments that would
have been ignored.

## Fixes in 1.10.0

- **Saving a new design no longer depends on Fusion's "active project".**
  That lookup threw an internal error for the whole session, so
  `save_document` said NOTHING WAS SAVED, even though the hub's list of
  projects still worked. Saves and `list_recent_designs` now try
  `project_name`, then the active project, then the hub project with the most
  designs, and say which one they used.
- **Saves are confirmed by the cloud, not by Fusion's flags.** Every version
  save printed CONFIRMED with the version number unchanged, and the session
  ended up checking the cloud by hand each time. One save-as even returned
  success with no cloud file at all. Now CONFIRMED means the cloud folder
  shows the new version or the new design (waiting up to ~20 s, because
  uploads lag the save); otherwise UNCONFIRMED, with recovery steps.
- **Failures always print in full.** Terse mode was hiding lines of a job that
  had failed.
- **Views follow the design's up axis.** The named views were fixed Z-up camera
  directions, so in a Y-up design "front" showed the part from underneath. They
  now use Fusion's ViewCube, and every screenshot reports the direction it
  actually looked.
- **The rollback can't be fooled by delete-then-rebuild.**
  `run_fusion_code_safe` counted timeline items, so "deleted one feature,
  created three" looked like "+2". It removed two of the three, left one, and
  printed ROLLED BACK. It now tracks each feature's identity, removes exactly
  what the call created, and names any existing features the call deleted,
  which can't be restored.

## New: a warning when two clients share one Fusion

Two chats once edited the same document at the same time and deleted each
other's work; the only clue was a skipped job number. Every response now
carries a `*** WARNING` when another MCP client has run jobs in the same Fusion
session since your last call. `ping_fusion`, `get_state` and `heartbeat` also
report any other client seen in the last 10 minutes.

## New tools and options

- **`import_mesh`** — bring in an STL/OBJ/3MF generated outside Fusion as a
  mesh body. Re-running it replaces the earlier import and keeps its
  visibility; the session did this by hand 12 times.
- **`capture_views`** — several screenshots in one call: ViewCube views or
  explicit camera positions in mm, orthographic or perspective, chosen bodies
  shown or hidden, then camera and visibility put back. `view_model` gained
  `projection`, `show` and `hide`.
- **`export_f3d`** — a complete local `.f3d` backup, also the way to recover
  from a save-as that never reached the cloud.
- **`export_stl(body_name=...)`** — export a body by name, solid or mesh, from
  any component, as binary STL.
- **`run_fusion_code_safe(probe=True)`** — a dry run: the code runs, then
  everything it created is rolled back.
- `math` is available to raw code without an import, and `fusion_help('traps')`
  lists ten more Fusion API traps found in practice.

## Live verification

1.10.1 was run in Fusion build 2705.1.30, in scratch documents: every tool except
the ones below, plus the rollback, job ordering and the add-in's error replies.
The unit tests (330) use simulated objects.

Not run live: `save_document` (it would have created a cloud file; only its cloud
lookup was checked, read-only), `open_document` and `list_versions` with a real
design, two Fusion windows at once (a second listener was refused the port), and a
face id shared by two bodies.

## Known limitations

- **Coordinates are the model's own.** `tapered_tube`, `cut_prisms`, `move_component` and
  raw code take x, y, z, which in a Y-up design is not [right, back, up].
- **STEP files keep the model's axes**, so other CAD programs show a Y-up design lying down.
- **`open_document` / `list_versions` need `app.data` file lookups.** When
  those are broken for a session, open the design in the Fusion UI.
- **`defineAsFreeMove` and `defineAsOffset` are refused** by the listener; the
  former hard-crashes the Fusion host.
- **The tests use simulated `adsk` objects.** Treat the first run of any
  release as a shakedown and keep your work saved.

Full per-version history: `CHANGELOG.md`.
