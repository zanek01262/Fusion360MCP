#!/usr/bin/env python3
"""
fusion_mcp_server.py
====================
An MCP (Model Context Protocol) server that lets Claude drive Fusion 360.

It forwards tool calls to the MCPListener add-in running inside Fusion
(http://127.0.0.1:8765), which executes the code on Fusion's main thread
and returns stdout / tracebacks.

Run by Claude Desktop via claude_desktop_config.json (see README.md).
Requires: pip install "mcp[cli]" requests numpy
(numpy and fusion_mesh.py, the file next to this one: print_check and melt_join only)

UNIT CONVENTION
---------------
Every tool argument is in MILLIMETERS. Tools convert to Fusion's internal
unit (centimeters) by dividing by 10. When writing raw code via
run_fusion_code / run_fusion_code_safe, remember the API is in CM.
"""

import functools
import inspect
import json as _json
import os
import re
import sys
import tempfile
import textwrap
import threading
import uuid
import anyio                      # comes with mcp, which is built on it
import anyio.to_thread
import requests
from mcp.server.fastmcp import FastMCP, Image

# print_check and melt_join only; everything else works without it. Loaded here, not on
# first use: on Windows a library such as numpy never finishes loading in a tool call,
# as another thread is waiting on stdin by then (seen live: no answer, ever).
try:
    import fusion_mesh
    _MESH_ERROR = None
except ImportError as _e:
    fusion_mesh, _MESH_ERROR = None, _e

LISTENER_URL = "http://127.0.0.1:8765"
# Bounded wait for the sync path. The listener keeps RUNNING the job even if we
# stop waiting here, and the job stays pollable via job_status(). Kept under the
# HTTP client timeout so we always get a structured envelope back, never a bare
# socket timeout.
SYNC_WAIT_S = 100.0
HTTP_TIMEOUT_S = 115.0
_terse = [True]         # compact output on clean success; full detail on trouble

_TROUBLE = ("***", "WARNING", "ERROR", "FAILED", "UNCONFIRMED", "MISMATCH",
            "REFUSED", "Traceback", "NOT CREATED", "no-op", "STALE")


def _compact(text: str) -> str:
    """Drop indented continuation detail when nothing went wrong.

    Every marker in _TROUBLE disables compaction for the whole payload, so any
    failure is reported in full. On a clean run this removes the explanatory
    second/third lines that a correct result does not need."""
    if not _terse[0] or not text:
        return text
    if any(m in text for m in _TROUBLE):
        return text
    kept, dropped = [], 0
    for line in text.splitlines():
        if line[:2] == "  " and line.strip():
            dropped += 1
            continue
        kept.append(line)
    if dropped:
        kept.append("({} detail line(s) hidden - set_verbosity('full') to show)"
                    .format(dropped))
    return "\n".join(kept)
# The one version number. MCPListener.LISTENER_VERSION must match (the
# listener lives in a separate folder, so it cannot import this);
# tests/test_versions.py fails the build if any copy drifts.
SERVER_VERSION = "1.14.0"
EXPECTED_PROTOCOL = 3

# Auth token the listener writes at startup (see MCPListener.py). Read fresh on
# every request: the listener makes a new one each time the add-in starts, so a
# cached copy would go stale after a Stop -> Run.
TOKEN_PATH = os.path.join(os.path.expanduser("~"), ".fusion_mcp", "listener_token")
TOKEN_HEADER = "X-MCP-Token"

# Identifies this server process to the listener, so it can tell us when ANOTHER
# client has been running jobs in the same Fusion session. Two chats driving one
# document once deleted each other's work, noticed only by a skipped job number.
CLIENT_HEADER = "X-MCP-Client"
CLIENT_ID = uuid.uuid4().hex[:8]
CLIENT_LABEL = "pid {}".format(os.getpid())


def _headers() -> dict:
    h = {CLIENT_HEADER: "{} {}".format(CLIENT_ID, CLIENT_LABEL)}
    try:
        with open(TOKEN_PATH, encoding="utf-8") as f:
            h[TOKEN_HEADER] = f.read().strip()
    except OSError:
        pass
    return h


def _others_note(data: dict, since: str = "since your last call") -> str:
    """A loud WARNING when other clients ran jobs in this Fusion session."""
    others = data.get("other_clients") or []
    if not others:
        return ""
    parts = ["{} ran {} job(s), last one {}s ago".format(
        o.get("client"), o.get("jobs"), o.get("seconds_ago")) for o in others]
    return ("*** WARNING: another MCP client is driving this Fusion session ({}) "
            "- {}. Two clients editing one document overwrite each other's work. "
            "Stop and check with the user before changing anything. ***"
            .format(since, "; ".join(parts)))


def _refused(r) -> str:
    """Explain a 401/403 from the listener; '' if the request was accepted."""
    if r.status_code == 403:
        return ("AUTH ERROR: the listener refused this request's Host header. "
                "LISTENER_URL must point at 127.0.0.1 or localhost.")
    if r.status_code == 401:
        where = ("exists but does not match - it is from an earlier run"
                 if os.path.exists(TOKEN_PATH) else "does not exist")
        return ("AUTH ERROR: the listener rejected the auth token. The token "
                "file {} {}. FIX: in Fusion press Shift+S > Add-Ins > "
                "MCPListener > Stop > Run (that rewrites the token), and make "
                "sure Fusion and Claude Desktop run as the same OS user."
                .format(TOKEN_PATH, where))
    return ""

MISMATCH_MSG = (
    "PROTOCOL MISMATCH: the MCPListener add-in running inside Fusion is an OLD "
    "version that does not match this server (expected protocol {}). Payloads "
    "will read as empty/None until it is updated. FIX: copy the new "
    "MCPListener.py into Fusion's AddIns folder "
    "(%appdata%/Autodesk/Autodesk Fusion 360/API/AddIns/MCPListener/), then in "
    "Fusion press Shift+S > Add-Ins > MCPListener > Stop > Run."
    .format(EXPECTED_PROTOCOL))


def _check_protocol(data: dict) -> str:
    """Return a loud mismatch warning if the listener did not report the "
    "expected protocol, else empty string. An old listener omits the field "
    "entirely - that is the failure this catches."""
    if data.get("protocol") != EXPECTED_PROTOCOL:
        return MISMATCH_MSG
    return ""

# Tools that run nothing in Fusion. They answer at once, even while another
# call is waiting for a long job - which is when they are needed most.
STATUS_TOOLS = {"ping_fusion", "heartbeat", "get_state", "job_status",
                "fusion_help", "explain_fillet_error"}


class _FusionMCP(FastMCP):
    """FastMCP that runs each tool in a worker thread.

    FastMCP itself calls a plain `def` tool straight on its event loop, so one
    long Fusion job held up every other call: a ping sent during a 4 s job was
    answered after it (measured), although the add-in replies in 10 ms.

    Everything outside STATUS_TOOLS still runs strictly one at a time, in the
    order it arrived (anyio.Lock is first come, first served): two calls sent
    together, such as create_box and drill_hole, must not reach Fusion swapped."""

    def __init__(self, *args, **kwargs):
        self._in_order = anyio.Lock()
        super().__init__(*args, **kwargs)

    def tool(self, *args, **kwargs):
        register = super().tool(*args, **kwargs)

        def decorate(fn):
            @functools.wraps(fn)          # keeps the signature the schema is made from
            async def in_thread(*a, **kw):
                call = functools.partial(fn, *a, **kw)
                if fn.__name__ in STATUS_TOOLS:
                    return await anyio.to_thread.run_sync(call)
                async with self._in_order:
                    return await anyio.to_thread.run_sync(call)
            register(in_thread)
            return fn                     # run_batch and the tests call the plain function
        return decorate


mcp = _FusionMCP("fusion360")


# --------------------------------------------------------------------------
# transport
# --------------------------------------------------------------------------
def _fmt_envelope(data: dict, compact: bool = True) -> str:
    """Format the listener's structured envelope into a readable string that
    always tells the agent status, elapsed time, stdout, and any traceback.
    compact=False keeps every line: for report tools, whose body IS the detail."""
    pm = _check_protocol(data)
    if pm:
        return pm
    status = data.get("status", "ok" if data.get("ok") else "error")
    elapsed = data.get("elapsed_ms")
    jid = data.get("job_id")
    over = data.get("budget_exceeded")
    head = "STATUS: {}".format(status.upper())
    if elapsed is not None:
        head += "  ({} ms)".format(elapsed)
    if jid:
        head += "  [job {}]".format(jid)
    if status in ("ok", "error") and data.get("stdout_bytes") == 0 and not data.get("traceback"):
        head += "  (no output captured)"
    parts = [head]
    note = _others_note(data)
    if note:
        parts.append(note)
    out = data.get("stdout", "")
    tb = data.get("traceback", "")
    if out:
        # Compaction is for CLEAN successes only: it used to drop lines from a
        # failed job whose stdout happened to carry no trouble marker.
        clean = compact and status == "ok" and not tb
        parts.append((_compact(out) if clean else out).rstrip())
    if tb:
        parts.append("TRACEBACK:\n" + tb.rstrip())
    if status == "error" and not out and not tb and data.get("output") not in (None, "", "OK"):
        # refused before it became a job (stability guard, malformed request):
        # the reason is only in `output`
        parts.append(data["output"])
    if over and status == "running":
        parts.append("NOTE: this job has run past its {}s budget and is STILL "
                     "RUNNING in Fusion - it has not failed. Poll job_status('{}'):"
                     " the status changes to OK or ERROR when it ends. Do NOT "
                     "re-issue it.".format(data.get("budget_s"), jid))
    elif over:
        parts.append("NOTE: finished after running past its {}s budget. The "
                     "status above is the final result.".format(data.get("budget_s")))
    elif status == "running":
        parts.append("NOTE: still running. Poll job_status('{}') for the final "
                     "result; partial stdout shown above.".format(jid))
    return "\n".join(parts)


# While run_batch collects, _batch.buf is the list that receives the generated
# code. Per THREAD: tools run in worker threads, and a call made meanwhile on
# another one must still reach Fusion, not be swallowed into the batch.
_batch = threading.local()

# ONLY these may be batched. Allowlist, not denylist: a tool omitted here simply
# cannot be batched, whereas a tool missing from a denylist would EXECUTE FOR
# REAL during collection - which, for a destructive tool, means data loss.
BATCHABLE = {
    "create_box", "create_cylinder", "drill_hole", "hole_on_face",
    "sketch_on_face", "tapped_hole", "fillet_edges", "shell_body",
    "cut_prisms", "wrap_cut", "project_to_surface", "set_parameter",
    "create_component", "box_in_component", "move_component",
    "copy_component", "ground_component", "rigid_joint", "revolute_joint",
    "joint_at_point", "construction_plane_offset", "construction_plane_tangent",
    "export_step", "export_stl", "export_dxf", "export_f3d", "import_mesh",
    "tapered_tube", "loft_sections", "join_smooth", "export_3mf",
    "extrude_profile", "fillet_edges_smart",
    "set_view", "set_up_axis", "run_fusion_code",
}


# Output text that means an op FAILED even though it did not raise - most tools
# report failure by printing. Case-sensitive on purpose: lowercase counters
# such as "failed=0" or "no-op=0" in a clean summary must not trip it.
_BATCH_STOP_MARKERS = ("ERROR", "WARNING", "***", "FAILED", "NOT CREATED",
                       "REFUSED", "MISMATCH", "UNCONFIRMED", "Traceback")


def _send(code: str, compact: bool = True) -> str:
    """Run code via the listener's sync path (bounded wait). Returns a structured
    envelope string. If the job outlives SYNC_WAIT_S it stays pollable via
    job_status(); we still return immediately with partial output + a job id."""
    buf = getattr(_batch, "buf", None)
    if buf is not None:
        # Batch capture: collect this tool's generated code instead of sending
        # it, so N operations become ONE main-thread job / ONE round trip.
        buf.append(code)
        return "BATCHED"
    try:
        r = requests.post(LISTENER_URL + "/exec_sync",
                          json={"code": code, "wait_s": SYNC_WAIT_S},
                          headers=_headers(), timeout=HTTP_TIMEOUT_S)
        refused = _refused(r)
        if refused:
            return refused
        return _fmt_envelope(r.json(), compact)
    except requests.exceptions.ConnectionError:
        return ("CONNECTION ERROR: could not reach Fusion listener at "
                + LISTENER_URL
                + "\nIs Fusion open with the MCPListener add-in running?")
    except requests.exceptions.ReadTimeout:
        # The job is STILL RUNNING - it may even have completed (including a
        # save). Never present this as a failure, and never re-run the call.
        # Its id was in the response that did not arrive, so it cannot be named.
        return ("STATUS: RUNNING  (transport wait exceeded {}s)\n"
                "The operation is STILL EXECUTING in Fusion and may already have "
                "completed - do NOT re-issue this call (that stacks a second "
                "job).\n"
                "Call heartbeat() for the current job id, then "
                "job_status(<id>).\n"
                "get_state() and heartbeat() stay responsive during a long op."
                .format(HTTP_TIMEOUT_S))
    except Exception as e:
        return "CONNECTION ERROR: {}".format(e)


# Named camera views. They map to Fusion's own ViewCube orientations, which
# follow each design's up axis: fixed eye vectors assumed Z-up, so in a Y-up
# design "front" looked at the part from underneath (seen live).
ORIENTATIONS = ("iso", "top", "bottom", "front", "back", "left", "right")
# FastMCP: a tool returning [text, Image, ...] must opt out of structured output
# (older SDKs have no such switch and convert lists the same way by default).
_LIST_TOOL = ({"structured_output": False}
              if "structured_output" in inspect.signature(FastMCP.tool).parameters
              else {})


def _send_async(code: str) -> str:
    """Start code as an async job and return the job_id immediately. Used by
    tools that can outlive the wire (clear_document, big patterns)."""
    if getattr(_batch, "buf", None) is not None:
        # Never execute during batch collection - that would fire a real (often
        # destructive) operation while the caller believes it is only being
        # queued for later.
        raise RuntimeError("this tool uses the async path and cannot be batched")
    try:
        r = requests.post(LISTENER_URL + "/exec", json={"code": code},
                          headers=_headers(), timeout=10)
        refused = _refused(r)
        if refused:
            return refused
        d = r.json()
        pm = _check_protocol(d)
        if pm or d.get("status") != "queued":
            return pm or _fmt_envelope(d)    # refused before it became a job
        jid = d.get("job_id")
        note = _others_note(d)
        return (("{}\n".format(note) if note else "") +
                "STATUS: QUEUED  [job {}]\n"
                "Started as a background job so the channel is not blocked.\n"
                "Poll job_status('{}') for incremental progress and the final "
                "result.".format(jid, jid))
    except Exception as e:
        return "CONNECTION ERROR: {}".format(e)


# ==========================================================================
# CORE
# ==========================================================================
@mcp.tool()
def ping_fusion() -> str:
    """Check that the Fusion listener is reachable AND whether it's busy. Served
    on a separate channel from geometry execution, so it STAYS RESPONSIVE even
    while a long operation is running on Fusion's main thread (a hung op no
    longer blocks ping). Reports busy state and which job is current."""
    try:
        r = requests.get(LISTENER_URL + "/ping", headers=_headers(), timeout=5)
        refused = _refused(r)
        if refused:
            return refused
        d = r.json()
        pm = _check_protocol(d)
        if pm:
            return pm
        lv = d.get("listener_version")
        warn = ""
        if lv and lv != SERVER_VERSION:
            warn = ("\nNOTE: server v{} vs listener v{}. These are separate files "
                    "in separate folders - the listener lives in Fusion's AddIns "
                    "folder. Update whichever is older, then Stop/Run the add-in."
                    .format(SERVER_VERSION, lv))
        note = _others_note(d, "in the last 10 minutes")
        return ("SUCCESS:\nserver v{} | listener v{} | alive={} busy={} "
                "current_job={} idle_seconds={}\n{}{}{}"
                .format(SERVER_VERSION, lv, d.get("alive"), d.get("busy"),
                        d.get("current_job"), d.get("idle_seconds"),
                        d.get("output", ""), warn,
                        "\n" + note if note else ""))
    except Exception as e:
        return ("CONNECTION ERROR: {}\nOpen Fusion 360 and start the MCPListener "
                "add-in (Utilities > Add-Ins > MCPListener > Run).".format(e))


@mcp.tool()
def get_state() -> str:
    """CHEAP, always-responsive state from the listener cache: the active
    document, EVERY open document, and body/sketch/timeline counts. Served
    without the main thread, so it is safe during a heavy op or after a hang.

    IMPORTANT: this is a CACHE. It reports its own age - if `fresh=False`, the
    user may have switched documents in the Fusion UI since the snapshot. Call
    document_report() for an authoritative live read before any save or clear."""
    try:
        r = requests.get(LISTENER_URL + "/state", headers=_headers(), timeout=5)
        refused = _refused(r)
        if refused:
            return refused
        d = r.json()
        pm = _check_protocol(d)
        if pm:
            return pm
        lines = []
        age = d.get("snapshot_age_s")
        fresh = d.get("snapshot_fresh")
        lines.append("snapshot age: {}s  fresh={}".format(age, fresh))
        if fresh is False:
            lines.append("*** STALE - the active document may have changed in the "
                         "Fusion UI. Use document_report() before saving/clearing. ***")
        lines.append("active_document: {}".format(d.get("active_document")))
        if any(x.get("active") is None for x in (d.get("open_documents") or [])):
            lines.append("NOTE: several open documents share the active name (marked ?) "
                         "- run document_report() before saving or clearing.")
        lines.append("lineage_id: {}".format(d.get("lineage_id")))
        lines.append("is_saved_flag={} is_modified={} version={} data_ok={}".format(
            d.get("is_saved_flag"), d.get("is_modified"),
            d.get("version"), d.get("data_ok")))
        if d.get("data_ok") is False:
            lines.append("NOTE: app.data is unavailable, so lineage CANNOT be "
                         "read. Do not treat this document as unsaved on that "
                         "basis - it may well have a lineage.")
        docs = d.get("open_documents") or []
        if docs:
            lines.append("open documents ({}):".format(len(docs)))
            for x in docs:
                act = x.get("active")
                lines.append("  {} {}  saved_flag={} modified={} lineage={}".format(
                    "*" if act else ("?" if act is None else " "), x.get("name"),
                    x.get("is_saved_flag"), x.get("is_modified"),
                    x.get("lineage_id")))
        lines.append("bodies: {}  sketches: {}  components: {}  timeline: {}".format(
            d.get("bodies"), d.get("sketches"), d.get("components"),
            d.get("timeline_features")))
        lines.append("busy: {}  current_job: {}".format(
            d.get("busy"), d.get("current_job")))
        note = _others_note(d, "in the last 10 minutes")
        if note:
            lines.append(note)
        return "SUCCESS:\n" + "\n".join(lines)
    except Exception as e:
        return "CONNECTION ERROR: {}".format(e)


# Said of a design with parts in which another axis than Z is up.
_LYING = ("If the parts lie on their side on screen (view_model shows it), they were built for Z up, as "
          "versions before 1.13.0 did everywhere: set_up_axis(\"z\") stands them up, without moving them.")


@mcp.tool()
def document_report() -> str:
    """AUTHORITATIVE live read of document identity - run before ANY save, clear
    or destructive edit, and whenever unsure what you are working in.

    Reports, for the active document AND every other open one: name, isSaved and
    isModified read independently, lineage, version, and whether app.data was
    reachable, and which way is up in the active design. Ends with a verdict that distinguishes 'never saved' from 'cannot
    tell' - conflating those is what creates duplicate documents."""
    code = _UP_AXIS + "_LYING = {!r}\n".format(_LYING) + (
        "app_ = app\n"
        "def ident(d):\n"
        "    o = {}\n"
        "    try:\n"
        "        o['name'] = d.name\n"
        "    except Exception:\n"
        "        o['name'] = '(unreadable)'\n"
        "    for a, k in (('isSaved','saved_flag'), ('isModified','modified')):\n"
        "        try:\n"
        "            o[k] = bool(getattr(d, a))\n"
        "        except Exception:\n"
        "            o[k] = None\n"
        "    try:\n"
        "        df = d.dataFile\n"
        "        o['data_ok'] = True\n"
        "        if df is None:\n"
        "            o['lineage'] = None\n"
        "            o['version'] = None\n"
        "            o['folder'] = None\n"
        "        else:\n"
        "            o['lineage'] = df.id\n"
        "            try:\n"
        "                o['version'] = df.versionNumber\n"
        "            except Exception:\n"
        "                o['version'] = None\n"
        "            try:\n"
        "                o['folder'] = df.parentFolder.name\n"
        "            except Exception:\n"
        "                o['folder'] = None\n"
        "    except Exception as _e:\n"
        "        o['data_ok'] = False\n"
        "        o['lineage'] = 'UNKNOWN'\n"
        "        o['version'] = None\n"
        "        o['folder'] = None\n"
        "        o['data_err'] = str(_e)[:60]\n"
        "    return o\n"
        "act = app_.activeDocument\n"
        "ai = ident(act)\n"
        "print('ACTIVE DOCUMENT: ' + str(ai.get('name')))\n"
        "print('  isSaved flag : ' + str(ai.get('saved_flag')))\n"
        "print('  isModified   : ' + str(ai.get('modified')))\n"
        "print('  lineage      : ' + str(ai.get('lineage')))\n"
        "print('  version      : ' + str(ai.get('version')))\n"
        "print('  folder       : ' + str(ai.get('folder')))\n"
        "print('  app.data ok  : ' + str(ai.get('data_ok')))\n"
        "if ai.get('data_ok') is False:\n"
        "    print('  >> app.data is UNAVAILABLE (' + str(ai.get('data_err')) + ')')\n"
        "    print('     Lineage cannot be read. This document may well be SAVED;')\n"
        "    print('     do NOT infer UNSAVED from a missing lineage, and do NOT')\n"
        "    print('     saveAs on that basis - that creates a duplicate document.')\n"
        "verdict = 'UNKNOWN'\n"
        "if ai.get('data_ok') and ai.get('lineage'):\n"
        "    verdict = 'SAVED (has lineage)'\n"
        "elif ai.get('data_ok') and not ai.get('lineage'):\n"
        "    verdict = 'NEVER SAVED (no lineage, app.data readable)'\n"
        "elif ai.get('saved_flag') is True:\n"
        "    verdict = 'PROBABLY SAVED (isSaved=True; lineage unreadable)'\n"
        "elif str(ai.get('name','')).lower().startswith('untitled'):\n"
        "    verdict = 'PROBABLY NEVER SAVED (named Untitled)'\n"
        "print('  VERDICT      : ' + verdict)\n"
        "_d = adsk.fusion.Design.cast(app_.activeProduct)\n"
        "if _d:\n"
        "    _f = _mcp_plan()\n"
        "    _n = _mcp_letter(_f[2])\n"
        "    print('  up           : ' + _n.upper())\n"
        "    if _n != 'z':\n"
        "        print('  >> ' + _n.upper() + ' is up here, not Z. create_box, create_cylinder, drill_hole,')\n"
        "        print('     extrude_profile and loft_sections count [right, back, up] = model '\n"
        "              + ', '.join(_mcp_letter(v) for v in _f) + '.')\n"
        "        print('     Everything else, and your own code, takes model x, y, z.')\n"
        "        if not _d.rootComponent.bRepBodies.count and not _d.rootComponent.occurrences.count:\n"
        "            print('     Nothing is built yet: set_up_axis(\"z\") now makes the two the same.')\n"
        "        else:\n"
        "            print('     ' + _LYING)\n"
        "print('--')\n"
        "try:\n"
        "    n = app_.documents.count\n"
        "    print('OPEN DOCUMENTS (' + str(n) + '):')\n"
        "    _docs = [app_.documents.item(i) for i in range(n)]\n"
        "    _ids = [ident(d) for d in _docs]\n"
        "    # names decide when unique; object equality breaks a tie between\n"
        "    # same-named documents; otherwise say we cannot tell\n"
        "    _named = [i for i in range(n) if _ids[i].get('name') == ai.get('name')]\n"
        "    _act = _named[0] if len(_named) == 1 else None\n"
        "    if len(_named) > 1:\n"
        "        _same = []\n"
        "        for i in _named:\n"
        "            try:\n"
        "                if _docs[i] == act:\n"
        "                    _same.append(i)\n"
        "            except Exception:\n"
        "                pass\n"
        "        _act = _same[0] if len(_same) == 1 else None\n"
        "    for i in range(n):\n"
        "        o = _ids[i]\n"
        "        if _act is not None:\n"
        "            mark = '*' if i == _act else ' '\n"
        "        else:\n"
        "            mark = '?' if i in _named else ' '\n"
        "        print('  %s [%d] %s  saved=%s modified=%s lineage=%s'\n"
        "              % (mark, i, o.get('name'), o.get('saved_flag'),\n"
        "                 o.get('modified'), o.get('lineage')))\n"
        "    print('  (* = active; ? = shares the active name, cannot tell which;'\n"
        "          ' use activate_document to switch)')\n"
        "except Exception as _e:\n"
        "    print('could not enumerate open documents: ' + str(_e)[:70])\n"
    )
    return _send(code, compact=False)


@mcp.tool()
def activate_document(name_or_index: str) -> str:
    """Make a specific OPEN document active, by name (case-insensitive: the exact
    name, else a substring that only ONE open document matches) or by the index
    shown in document_report. Every other tool operates on the
    ACTIVE document, so if the user is working in one design and Fusion has
    another active, work silently lands in the wrong file. Use this to bind to
    the user's document instead of assuming. Confirms the switch by reporting the
    active document afterwards."""
    if not name_or_index.strip():
        return "ERROR: give a document name or index (see document_report)"
    code = (
        "sel = {sel!r}\n"
        "target = None\n"
        "n = app.documents.count\n"
        "if sel.strip().isdigit():\n"
        "    i = int(sel.strip())\n"
        "    if 0 <= i < n:\n"
        "        target = app.documents.item(i)\n"
        "    else:\n"
        "        print('ERROR: index %d out of range (0..%d)' % (i, n-1))\n"
        "else:\n"
        "    named = []\n"
        "    for i in range(n):\n"
        "        try:\n"
        "            named.append((i, app.documents.item(i).name))\n"
        "        except Exception:\n"
        "            pass\n"
        "    # the first substring match used to win: 'Box' could activate 'Box lid'\n"
        "    hits = ([i for i, nm in named if nm.lower() == sel.lower()]\n"
        "            or [i for i, nm in named if sel.lower() in nm.lower()])\n"
        "    if len(hits) == 1:\n"
        "        target = app.documents.item(hits[0])\n"
        "    elif hits:\n"
        "        print('ERROR: %r matches %d open documents (%s) - pass the index'\n"
        "              % (sel, len(hits), ', '.join('[%d] %s' % (i, nm)\n"
        "                 for i, nm in named if i in hits)))\n"
        "    else:\n"
        "        print('ERROR: no open document matching %r' % sel)\n"
        "        print('open: ' + ', '.join(\n"
        "            [app.documents.item(i).name for i in range(n)]))\n"
        "if target is not None:\n"
        "    try:\n"
        "        target.activate()\n"
        "    except Exception as _e:\n"
        "        print('ERROR: activate() failed: ' + str(_e)[:80])\n"
        "    print('active document is now: ' + app.activeDocument.name)\n"
    ).format(sel=name_or_index)
    return _send(code, compact=False)


@mcp.tool()
def run_async(code: str) -> str:
    """Start a long-running Fusion operation WITHOUT waiting for it. Returns a
    job_id immediately. Poll job_status(job_id) to get progress (partial stdout)
    and the final result. Use this for operations you expect to exceed ~90s
    (large patterns, heavy booleans, full-assembly rebuilds) so the call never
    blocks. Same injected helpers and units rules as run_fusion_code. Emit
    progress(msg) in your code to mark stages visible while it runs."""
    try:
        r = requests.post(LISTENER_URL + "/exec", json={"code": code},
                          headers=_headers(), timeout=10)
        refused = _refused(r)
        if refused:
            return refused
        d = r.json()
        pm = _check_protocol(d)
        if pm or d.get("status") != "queued":
            return pm or _fmt_envelope(d)    # refused before it became a job
        jid = d.get("job_id")
        note = _others_note(d)
        return (("{}\n".format(note) if note else "") +
                "SUCCESS:\nstarted job {} (status: {}). Poll job_status('{}') "
                "for progress and the final result.".format(jid, d.get("status"), jid))
    except Exception as e:
        return "CONNECTION ERROR: {}".format(e)


@mcp.tool()
def job_status(job_id: str) -> str:
    """Structured result of an async job: status (queued/running/ok/error),
    elapsed time, stdout collected SO FAR (incremental), and traceback on
    failure. Poll until status is ok or error. A job that runs past its budget
    is flagged budget_exceeded but keeps running and still ends in ok/error -
    the flag is not a failure.

    POLL WITH BACKOFF, not tightly: each poll is a round trip and returns the
    whole accumulated stdout again. Roughly 5s, 10s, 20s, then every 30s. The
    response tells you the elapsed time so you can judge. get_state() stays
    responsive meanwhile and is cheaper if you only need liveness."""
    try:
        r = requests.get(LISTENER_URL + "/job/" + str(job_id),
                         headers=_headers(), timeout=5)
        refused = _refused(r)
        if refused:
            return refused
        if r.status_code == 404:
            return "ERROR: no such job_id {}".format(job_id)
        # a polled job is always shown in full
        return _fmt_envelope(r.json(), compact=False)
    except Exception as e:
        return "CONNECTION ERROR: {}".format(e)




@mcp.tool()
def run_fusion_code(code: str) -> str:
    """Execute arbitrary Python inside the running Fusion 360 session.
    [server v1.14.0 - if this looks old, Claude Desktop is showing a CACHED tool
     schema; fully restart it.]

    `adsk`, `app`, `ui` are in scope, plus ~30 injected helpers. Fusion's API is
    in CENTIMETRES: never hand-divide by 10 - use the injected mm(x) for every
    length, and P_xy/P_xz/P_yz(world mm) for sketch points. Call
    fusion_help('helpers') for the full helper list and fusion_help('planes')
    for the measured sketch-plane mapping table.

    For any cut/join: _b = capture_state(target); ...; report_volume_delta(_b,
    'label', target). Call assert_scale() after building.

    Anything you print() is returned; tracebacks are returned on error. Prefer
    run_fusion_code_safe for multi-step work, and run_batch for several known
    operations (one round trip instead of N).

    REFUSED by the listener: defineAsFreeMove (hard-crashes the host) and
    defineAsOffset (missing on this build).
    """
    return _send(code)


# Generated-code fragment: which timeline items are new since a snapshot.
# run_fusion_code_safe DELETES what this reports, so it must never report a
# pre-existing feature. Equal entity tokens do mean the same feature, but
# Fusion documents that a token "can be different over time" and must not be
# compared to tell entities apart - so whatever the tokens leave unmatched is
# compared entity to entity before it counts as different.
_TIMELINE_DIFF = (
    "def _mcp_tl_list(tl):\n"
    "    out = []       # one entry per item, always, so indices line up\n"
    "    for i in range(tl.count):\n"
    "        ent, tok, name = None, None, '?'\n"
    "        try:\n"
    "            it = tl.item(i)\n"
    "            name = it.name\n"
    "            ent = it.entity\n"
    "            tok = ent.entityToken\n"
    "        except Exception:\n"
    "            pass\n"
    "        out.append((ent, tok or 'name:' + str(name), name))\n"
    "    return out\n"
    "def _mcp_tl_same(a, b):\n"
    "    try:\n"
    "        return a is not None and b is not None and bool(a == b)\n"
    "    except Exception:\n"
    "        return False\n"
    "def _mcp_tl_not_in(items, others):\n"
    "    # indices of `items` that have no counterpart in `others`\n"
    "    mine = set(t for _e, t, _n in items)\n"
    "    theirs = set(t for _e, t, _n in others)\n"
    "    rest = [e for e, t, _n in others if t not in mine]\n"
    "    return [i for i, (e, t, _n) in enumerate(items) if t not in theirs\n"
    "            and not any(_mcp_tl_same(e, o) for o in rest)]\n"
)


@mcp.tool()
def run_fusion_code_safe(code: str, probe: bool = False) -> str:
    """Transactional version of run_fusion_code.

    Snapshots the timeline first. If the code raises, every feature the call
    CREATED is deleted - identified as entities, not by counting, so a call
    that deletes old features and then builds new ones is still undone
    correctly - and the
    timeline is re-checked: ROLLED BACK only when none of the new features
    remain, ROLLBACK INCOMPLETE otherwise. Pre-existing features the call
    DELETED cannot be restored; they are listed by name. So build the
    replacement first and delete the old one last (or use retire_body).

    probe=True is a dry run: the code runs and its output comes back, then
    everything it created is rolled back even on success - for testing an
    operation (does this fillet fit? what would this cut remove?) without
    keeping it. Instead of raising on purpose to force a rollback.

    Parametric documents only (design history on, the default): a direct-
    modelling document has no timeline, and says so. Same injected helpers as
    run_fusion_code. Use mm() for inputs; never hand-divide.
    """
    # The user's code runs as a compiled string, not re-indented into a try:
    # block (that rewrote multi-line strings and shifted traceback lines).
    # Wrapper names are _mcp_-prefixed so the user's code cannot clobber them.
    wrapped = (
        "import traceback as _mcp_tb\n"
        "_MCP_USER_CODE = " + repr(code) + "\n"
        "_MCP_PROBE = " + repr(bool(probe)) + "\n"
        + _TIMELINE_DIFF +
        "_mcp_tl = None\n"
        "try:\n"
        "    _mcp_tl = _require_design().timeline\n"
        "    _mcp_before = _mcp_tl_list(_mcp_tl)\n"
        "except Exception:\n"
        "    _mcp_tl = None\n"
        "def _mcp_undo(reason):\n"
        "    if _mcp_tl is None:\n"
        "        print('[safe] *** NO ROLLBACK: this document has no timeline '\n"
        "              '(direct modelling) - any changes remain. ***')\n"
        "        return\n"
        "    created = _mcp_tl_not_in(_mcp_tl_list(_mcp_tl), _mcp_before)\n"
        "    fails = []\n"
        "    for i in reversed(created):\n"
        "        try:\n"
        "            ent = _mcp_tl.item(i).entity   # TimelineObject has no deleteMe\n"
        "            if ent is None:\n"
        "                fails.append('index %d: no entity' % i)\n"
        "            else:\n"
        "                ent.deleteMe()\n"
        "        except Exception as _de:\n"
        "            fails.append('index %d: %s' % (i, str(_de)[:60]))\n"
        "    now = _mcp_tl_list(_mcp_tl)\n"
        "    left = [now[i][2] for i in _mcp_tl_not_in(now, _mcp_before)]\n"
        "    gone = [_mcp_before[i][2] for i in _mcp_tl_not_in(_mcp_before, now)]\n"
        "    if not created:\n"
        "        print('[safe] nothing to roll back - the call created no features')\n"
        "    elif left:\n"
        "        print('[safe] *** ROLLBACK INCOMPLETE: %d of %d feature(s) created by '\n"
        "              'this call are still in the timeline (%s). Inspect with '\n"
        "              'get_model_state before continuing. ***'\n"
        "              % (len(left), len(created), ', '.join(left[:8])))\n"
        "        for f in fails[:5]:\n"
        "            print('       ' + f)\n"
        "    else:\n"
        "        print('[safe] %s: removed the %d feature(s) this call created'\n"
        "              % (reason, len(created)))\n"
        "    if gone:\n"
        "        print('[safe] *** this call DELETED %d pre-existing feature(s) (%s). '\n"
        "              'Rollback cannot restore deleted features. ***'\n"
        "              % (len(gone), ', '.join(gone[:8])))\n"
        "try:\n"
        "    exec(compile(_MCP_USER_CODE, '<mcp>', 'exec'), globals())\n"
        "except (Exception, SystemExit):     # sys.exit() is not an Exception\n"
        "    _mcp_msg = _mcp_tb.format_exc()\n"
        "    _mcp_undo('ROLLED BACK after error')\n"
        "    raise Exception(_mcp_msg)\n"
        "if _MCP_PROBE:\n"
        "    _mcp_undo('probe rolled back')\n"
        "    print('[safe] probe only - nothing was kept')\n"
        "else:\n"
        "    print('[safe] committed')\n"
    )
    return _send(wrapped)


@mcp.tool()
def clear_document(background: bool = True) -> str:
    """Delete all bodies, sketches and timeline features in the ACTIVE document.
    Prints the target document name and lineage before destroying anything.

    Reverse-order timeline deletion via item(i).entity.deleteMe(); background=True
    (default) returns a job_id - poll job_status. SAFER ALTERNATIVE: to replace
    one body, build the new one then retire_body(old) - it keeps history and
    cannot destroy unrelated work."""
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "# Identity FIRST - this is the most destructive tool in the toolkit and\n"
        "# it acts on whatever document is active, which may not be the one the\n"
        "# caller thinks. Always state the target before destroying anything.\n"
        "try:\n"
        "    _d = app.activeDocument\n"
        "    _lin = 'UNKNOWN (app.data unavailable)'\n"
        "    try:\n"
        "        _df = _d.dataFile\n"
        "        _lin = _df.id if _df else '(never saved)'\n"
        "    except Exception:\n"
        "        pass\n"
        "    print('CLEARING DOCUMENT: %s   lineage=%s' % (_d.name, _lin))\n"
        "    print('  bodies=%d sketches=%d timeline=%d'\n"
        "          % (root.bRepBodies.count, root.sketches.count,\n"
        "             design.timeline.count))\n"
        "except Exception as _ie:\n"
        "    print('WARNING: could not read document identity (%s) - clearing '\n"
        "          'anyway was requested.' % str(_ie)[:60])\n"
        "progress('starting reverse-order timeline clear')\n"
        "removed = 0\n"
        "try:\n"
        "    tl = design.timeline\n"
        "    n = tl.count\n"
        "    progress('timeline has %d feature(s)' % n)\n"
        "    for i in range(n - 1, -1, -1):\n"
        "        try:\n"
        "            obj = tl.item(i)\n"
        "            ent = obj.entity          # TimelineObject has no deleteMe\n"
        "            if ent is not None:\n"
        "                ent.deleteMe()\n"
        "                removed += 1\n"
        "                if removed % 10 == 0:\n"
        "                    progress('deleted %d feature(s)' % removed)\n"
        "        except Exception as _e:\n"
        "            progress('skip feature %d: %s' % (i, str(_e)[:60]))\n"
        "except Exception as _te:\n"
        "    print('no usable timeline (%s) - falling back to direct deletes'\n"
        "          % str(_te)[:60])\n"
        "# Fallback sweep ONLY for direct-modelling docs with no timeline.\n"
        "# Bulk bRepBodies.deleteMe() on a PARAMETRIC doc creates a delete\n"
        "# feature per body and is exactly the path that hung for 10+ minutes,\n"
        "# so it is never used when a timeline exists.\n"
        "_has_timeline = False\n"
        "try:\n"
        "    _has_timeline = design.timeline.count >= 0\n"
        "except Exception:\n"
        "    _has_timeline = False\n"
        "if _has_timeline and (root.bRepBodies.count or root.sketches.count):\n"
        "    print('NOTE: %d body/ies and %d sketch(es) remain after clearing the'\n"
        "          % (root.bRepBodies.count, root.sketches.count))\n"
        "    print('      timeline. NOT falling back to bulk deleteMe() - that is'\n"
        "          ' the path that hangs on parametric documents.')\n"
        "    print('      Retire individual bodies with retire_body(body), or'\n"
        "          ' delete them in the Fusion UI.')\n"
        "elif not _has_timeline:\n"
        "    progress('no timeline (direct-modelling doc) - sweeping directly')\n"
        "    guard = 0\n"
        "    while root.bRepBodies.count > 0 and guard < 200:\n"
        "        try:\n"
        "            root.bRepBodies.item(0).deleteMe()\n"
        "        except Exception:\n"
        "            break\n"
        "        guard += 1\n"
        "    while root.sketches.count > 0 and guard < 400:\n"
        "        try:\n"
        "            root.sketches.item(0).deleteMe()\n"
        "        except Exception:\n"
        "            break\n"
        "        guard += 1\n"
        "print('cleared: %d timeline feature(s) deleted; bodies=%d sketches=%d'\n"
        "      % (removed, root.bRepBodies.count, root.sketches.count))\n"
    )
    if background:
        return _send_async(code)
    return _send(code, compact=False)


@mcp.tool()
def set_parameter(name: str, value_mm: float) -> str:
    """Set (or create) a user parameter by name, in millimeters. Driving a
    model with named parameters lets the dimensions be tweaked later without
    rebuilding. Build parametric-first whenever a value might change. Warns when a
    feature stops working with the new value."""
    code = (
        "design = _require_design()\n"
        "def _sick():\n"
        "    # features with a warning or an error: a cut that misses its body is only that\n"
        "    out = {{}}\n"
        "    for i in range(design.timeline.count if design.designType else 0):\n"
        "        try:\n"
        "            t = design.timeline.item(i)\n"
        "            if t.healthState in (1, 2):\n"
        "                out[t.name] = ' '.join((t.errorOrWarningMessage or '').split())[:120]\n"
        "        except Exception:\n"
        "            pass\n"
        "    return out\n"
        "_ill = _sick()\n"
        "ups = design.userParameters\n"
        "expr = '{v} mm'\n"
        "p = ups.itemByName({n!r})\n"
        "_was = p.expression if p else None\n"
        "if p:\n"
        "    p.expression = expr\n"
        "else:\n"
        "    val = adsk.core.ValueInput.createByString(expr)\n"
        "    ups.add({n!r}, val, 'mm', '')\n"
        "# READ BACK - Fusion silently rejects or clamps an expression it does\n"
        "# not accept, so an unverified 'updated' message can be simply false.\n"
        "p2 = ups.itemByName({n!r})\n"
        "if p2 is None:\n"
        "    print('*** FAILED: parameter %r does not exist after the write. ***'\n"
        "          % {n!r})\n"
        "else:\n"
        "    got = p2.expression\n"
        "    try:\n"
        "        val_mm = p2.value * 10.0\n"
        "    except Exception:\n"
        "        val_mm = None\n"
        "    if got.replace(' ', '') == expr.replace(' ', ''):\n"
        "        print('CONFIRMED: %s = %s (%.4f mm)'\n"
        "              % ({n!r}, got, val_mm if val_mm is not None else float('nan')))\n"
        "    else:\n"
        "        print('*** MISMATCH: asked for %r, Fusion stored %r (%.4f mm). '\n"
        "              'The expression was rejected or clamped - do NOT assume '\n"
        "              'the requested value is in effect. ***'\n"
        "              % (expr, got, val_mm if val_mm is not None else float('nan')))\n"
        "    if _was is not None and _was != got:\n"
        "        print('  (was %r)' % _was)\n"
        "    _new = [(k, m) for k, m in _sick().items() if k not in _ill]\n"
        "    if _new:\n"
        "        print('*** WARNING: with this value %d feature(s) no longer work: %s. Check the part, or '\n"
        "              'set the old value again. ***' % (len(_new), '; '.join(\n"
        "              '%s (%s)' % q if q[1] else q[0] for q in _new[:6])))\n"
    ).format(v=value_mm, n=name)
    return _send(code)


@mcp.tool()
def list_parameters() -> str:
    """List all user parameters and their current expressions."""
    code = (
        "design = _require_design()\n"
        "ups = design.userParameters\n"
        "lines = []\n"
        "for i in range(ups.count):\n"
        "    p = ups.item(i)\n"
        "    lines.append(p.name + ' = ' + p.expression)\n"
        "print('\\n'.join(lines) if lines else 'no user parameters')\n"
    )
    return _send(code, compact=False)


# ==========================================================================
# WHICH WAY IS UP
# ==========================================================================
# Fusion designs are Z-up or Y-up, and the ViewCube can be turned to anything else.
# Until 1.13.0 only the views knew that: the tools took Z for up, so in a Y-up design
# parts were built lying on their side and 'top' was the front. Two rules now:
#   - words (top, front, vertical, height, ground) mean what the ViewCube shows;
#   - x, y, z and the planes xy, xz, yz are always the model's own.
# Tools that build from the ground up count [right, back, up]. That frame is
# right-handed for every up axis, so an outline never comes out mirrored; it is x, y, z
# in a Z-up design and x, -z, y in a Y-up one.
UP_AXES = ("z", "-z", "x", "-x", "y", "-y")

# Generated-code fragment (no braces: it also goes through str.format). Directions are
# tuples such as (0, -1, 0); a frame is the three directions (right, back, up).
_UP_AXIS = (
    "def _mcp_cross(a, b):\n"
    "    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])\n"
    "def _mcp_sides():\n"
    "    # the frame the ViewCube shows, each direction the nearest model axis\n"
    "    def near(v):\n"
    "        i = max(range(3), key=lambda k: abs(v[k]))\n"
    "        return tuple((1 if v[i] > 0 else -1) if k == i else 0 for k in range(3))\n"
    "    try:\n"
    "        back = near(app.activeViewport.frontEyeDirection.asArray())\n"
    "        up = near(app.activeViewport.frontUpDirection.asArray())\n"
    "        if any(_mcp_cross(back, up)):\n"
    "            return _mcp_cross(back, up), back, up\n"
    "    except Exception:\n"
    "        pass            # a Fusion build that does not tell: Z is up, as before\n"
    "    return (1, 0, 0), (0, 1, 0), (0, 0, 1)\n"
    "def _mcp_side(which):\n"
    "    r, b, u = _mcp_sides()\n"
    "    v = dict(top=u, bottom=u, back=b, front=b, right=r, left=r)[which]\n"
    "    return v if which in ('top', 'back', 'right') else tuple(-c for c in v)\n"
    "def _mcp_plan(up=''):\n"
    "    # the frame to build or print in: `up`, or the design's own up axis\n"
    "    u = (tuple((-1 if up[0] == '-' else 1) if k == up[-1] else 0 for k in 'xyz') if up\n"
    "         else _mcp_sides()[2])\n"
    "    r = (0, 1, 0) if u[0] else (1, 0, 0)\n"
    "    return r, _mcp_cross(u, r), u\n"
    "def _mcp_dot(p, v):\n"
    "    return p.x * v[0] + p.y * v[1] + p.z * v[2]\n"
    "def _mcp_axis(v):\n"
    "    return [abs(c) for c in v].index(1)\n"
    "def _mcp_letter(v):\n"
    "    return ('-' if sum(v) < 0 else '') + 'xyz'[_mcp_axis(v)]\n"
    "def _mcp_xyz(f, p):\n"
    "    # [right, back, up] -> model x, y, z, in the same unit\n"
    "    return tuple(p[0] * a + p[1] * b + p[2] * c for a, b, c in zip(*f))\n"
    "def _mcp_plane(comp, v):\n"
    "    # the principal plane across v; extrudes run along the + axis on all three\n"
    "    return (comp.yZConstructionPlane if v[0] else comp.xZConstructionPlane if v[1]\n"
    "            else comp.xYConstructionPlane)\n"
    "def _mcp_told(f):\n"
    "    if f[2] != (0, 0, 1):\n"
    "        print('NOTE: %s is up in this design: [right, back, up] = model %s, %s, %s'\n"
    "              % ((_mcp_letter(f[2]).upper(),) + tuple(_mcp_letter(v) for v in f)))\n"
    "def _mcp_spans(body):\n"
    "    lo, hi = body.boundingBox.minPoint.asArray(), body.boundingBox.maxPoint.asArray()\n"
    "    return '  '.join('%s %.2f..%.2f' % (k, a * 10, b * 10) for k, a, b in zip('xyz', lo, hi))\n"
)


# Generated-code fragment: turn the view so that UP is up. Expects _UP_AXIS.
_TURN_UP = (
    "vp = app.activeViewport\n"
    "was = _mcp_letter(_mcp_sides()[2])\n"
    "r, b, u = _mcp_plan(UP)\n"
    "if was != UP:\n"
    "    kind = vp.camera.cameraType\n"
    "    def _look(**new):\n"
    "        cam = vp.camera\n"
    "        cam.isSmoothTransition = False\n"
    "        for k, v in new.items():\n"
    "            setattr(cam, k, v)\n"
    "        vp.camera = cam\n"
    "        adsk.doEvents()\n"
    "    # a camera type set together with a new eye loses the eye (measured)\n"
    "    _look(cameraType=adsk.core.CameraTypes.OrthographicCameraType)\n"
    "    _look(target=adsk.core.Point3D.create(0, 0, 0),\n"
    "          eye=adsk.core.Point3D.create(*[-50.0 * c for c in b]),\n"
    "          upVector=adsk.core.Vector3D.create(*u))\n"
    "    vp.setCurrentAsFront()\n"
    "    adsk.doEvents()\n"
    "    _look(cameraType=kind)\n"
    "    _look(viewOrientation=adsk.core.ViewOrientations.IsoTopRightViewOrientation, isFitView=True)\n"
    "    vp.setCurrentAsHome(True)\n"
    "now = _mcp_letter(_mcp_sides()[2])\n"
    "if now != UP:\n"
    "    print('*** NOT APPLIED: %s is still up. In Fusion, right-click the ViewCube and use '\n"
    "          'Set current view as > Top. ***' % now.upper())\n"
    "elif was == UP:\n"
    "    print('%s was up already - nothing changed' % UP.upper())\n"
    "else:\n"
    "    print('%s is up now (it was %s). Nothing in the model moved.' % (UP.upper(), was.upper()))\n"
)


@mcp.tool()
def set_up_axis(up: str = "z") -> str:
    """Make z, y or x the up direction of the active design: turns the ViewCube, the
    named views and the home view. Nothing in the model moves. Fusion saves it with
    the design.

    Best called on a NEW, empty design that document_report() shows as Y-up, before
    anything is built: with Z up, model coordinates, heights, views and exports all
    agree. In a design that has parts, use it when they were built for another up
    axis than the ViewCube shows and so lie on their side."""
    up = up.strip().lower()
    if up not in UP_AXES:
        return "ERROR: up must be one of {} (got {!r})".format(", ".join(UP_AXES), up)
    return _send("UP = {!r}\n".format(up) + _UP_AXIS + "design = _require_design()\n" + _TURN_UP)


@mcp.tool()
def new_document(up: str = "z", assembly: bool = False) -> str:
    """Start a new, empty design and make it the active one. Open documents stay open
    and untouched. It gets Z up, whatever Fusion's own setting for new designs is, so
    that coordinates, views and exports all agree; or the `up` you name.

    assembly=True: a design that can hold several components (create_component,
    joints). Without it everything goes into one part, which can have many bodies.
    Nothing is saved until save_document."""
    up = up.strip().lower()
    if up not in UP_AXES:
        return "ERROR: up must be one of {} (got {!r})".format(", ".join(UP_AXES), up)
    return _send("UP, ASSEMBLY = {!r}, {!r}\n".format(up, bool(assembly)) + _UP_AXIS + (
        "n0 = app.documents.count\n"
        "doc = app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)\n"
        "doc.activate()\n"
        "adsk.doEvents()\n"
        "design = _require_design()\n"
        "if app.documents.count <= n0 or design.rootComponent.bRepBodies.count:\n"
        "    raise RuntimeError('Fusion did not open a new design - see document_report()')\n"
        "print('new design %r is active now; %d document(s) are open' % (doc.name, app.documents.count))\n"
        "if ASSEMBLY:\n"
        "    try:\n"
        "        design.designIntent = adsk.fusion.DesignIntentTypes.AssemblyDesignIntentType\n"
        "        print('it can hold several components')\n"
        "    except AttributeError:\n"
        "        pass        # an older Fusion, where every design can\n"
        "    except Exception as _e:\n"
        "        print('*** WARNING: it could not be made an assembly: %s ***' % str(_e)[:150])\n"
    ) + _TURN_UP)


def _body_line(host: str, index: int, name: str, var: str = "body") -> str:
    """Generated code that puts one body of `host` into `var`: by name if there is one."""
    if name.strip():
        pick, what = "[b for b in {}.bRepBodies if b.name == {!r}]".format(host, name.strip()), repr(name.strip())
    else:
        pick, what = "list({}.bRepBodies)[{}:{}]".format(host, max(0, int(index)), max(0, int(index)) + 1), \
            "number {}".format(int(index))
    return ("_hit = {p}\n"
            "if len(_hit) != 1:\n"
            "    raise RuntimeError('%s solid body %s in %s. Bodies: %s' % (\n"
            "        'no' if not _hit else 'more than one', {w!r}, {h}.name,\n"
            "        ', '.join('%d %r' % (i, b.name) for i, b in enumerate({h}.bRepBodies)) or 'none'))\n"
            "{v} = _hit[0]\n").format(p=pick, w=what, h=host, v=var)


# ==========================================================================
# PRIMITIVES (they stand on the ground of the design and grow upwards)
# ==========================================================================
# Generated-code fragments for a body standing on the ground: _at(right, back) is a
# point in the sketch; _GROW extrudes what was drawn by H upwards.
_GROUND_SKETCH = _UP_AXIS + (
    "design = _require_design()\n"
    "root = design.rootComponent\n"
    "_f = _mcp_plan()\n"
    "sk = root.sketches.add(_mcp_plane(root, _f[2]))\n"
    "def _at(a, b):\n"
    "    return sk.modelToSketchSpace(adsk.core.Point3D.create(*_mcp_xyz(_f, (a, b, 0))))\n"
)
_GROW = (
    "feat = root.features.extrudeFeatures.addSimple(\n"
    "    sk.profiles.item(0), adsk.core.ValueInput.createByReal(H * sum(_f[2])),\n"
    "    adsk.fusion.FeatureOperations.NewBodyFeatureOperation)\n"
    "_new = feat.bodies.item(0)\n"
    "print('created body: %s | %s' % (_new.name, _mcp_spans(_new)))\n"
    "_mcp_told(_f)\n"
)


@mcp.tool()
def create_box(length_mm: float, width_mm: float, height_mm: float,
               origin_x_mm: float = 0, origin_y_mm: float = 0) -> str:
    """Create a rectangular box standing on the ground: length to the right, width
    to the back, height up, as the design's ViewCube shows them. origin_x_mm and
    origin_y_mm: how far right and back its front left corner is. In a Z-up design
    those are X, Y and Z. Returns the new body's name and where it is."""
    code = "L, W, H, OX, OY = {!r}, {!r}, {!r}, {!r}, {!r}\n".format(
        length_mm / 10.0, width_mm / 10.0, height_mm / 10.0, origin_x_mm / 10.0,
        origin_y_mm / 10.0) + _GROUND_SKETCH + (
        "sk.sketchCurves.sketchLines.addTwoPointRectangle(_at(OX, OY), _at(OX + L, OY + W))\n"
    ) + _GROW
    return _send(code)


@mcp.tool()
def create_cylinder(diameter_mm: float, height_mm: float,
                    origin_x_mm: float = 0, origin_y_mm: float = 0) -> str:
    """Create a cylinder standing on the ground and growing upwards, as the design's
    ViewCube shows it. origin_x_mm and origin_y_mm: how far right and back its centre
    is (X and Y in a Z-up design)."""
    code = "R, H, OX, OY = {!r}, {!r}, {!r}, {!r}\n".format(
        diameter_mm / 20.0, height_mm / 10.0, origin_x_mm / 10.0, origin_y_mm / 10.0
    ) + _GROUND_SKETCH + (
        "sk.sketchCurves.sketchCircles.addByCenterRadius(_at(OX, OY), R)\n"
    ) + _GROW
    return _send(code)


# Generated-code fragment shared by the hole tools. Expects `root` and `body`; leaves
# `sk` (a sketch on a plane at the body's top), `_top` (its height, cm), `_where` ('z=20.00 mm'),
# `_at(right, back)` for points in the sketch and `_down`, which way an extrude goes down.
_TOP_DOWN_SKETCH = _UP_AXIS + (
    "# Sketch at the TARGET body's top and cut DOWN from there. These tools\n"
    "# used to sketch at z=0 and cut toward -Z, which missed every body built\n"
    "# upward from XY - e.g. by create_box (verified live against 1.9.0).\n"
    "_f = _mcp_plan()\n"
    "_u, _down = _f[2], -sum(_f[2])\n"
    "_top = max(_mcp_dot(body.boundingBox.minPoint, _u), _mcp_dot(body.boundingBox.maxPoint, _u))\n"
    "_level = -_top * _down      # the same height as a coordinate on that axis\n"
    "_where = '%s=%.2f mm' % ('xyz'[_mcp_axis(_u)], _level * 10)\n"
    "_pname = 'mcp_hole_plane_%s_%s%gmm' % (body.name, 'xyz'[_mcp_axis(_u)], round(_level * 10, 4))\n"
    "_pl = root.constructionPlanes.itemByName(_pname)\n"
    "if _pl and abs(_mcp_dot(_pl.geometry.origin, _u) - _top) > 1e-5:\n"
    "    _pl = None          # a changed parameter has moved it since\n"
    "if _pl is None:\n"
    "    # on the body's flat top, so that the hole goes along when a parameter moves it:\n"
    "    # at a fixed height it stayed behind, and the hole was gone without a word\n"
    "    _flat = [f for f in body.faces if adsk.core.Plane.cast(f.geometry)\n"
    "             and abs(_mcp_dot(f.boundingBox.minPoint, _u) - _top) < 1e-5\n"
    "             and abs(_mcp_dot(f.boundingBox.maxPoint, _u) - _top) < 1e-5]\n"
    "    _ci = root.constructionPlanes.createInput()\n"
    "    if _flat:\n"
    "        _ci.setByOffset(max(_flat, key=lambda f: f.area), adsk.core.ValueInput.createByReal(0))\n"
    "    else:\n"
    "        _ci.setByOffset(_mcp_plane(root, _u), adsk.core.ValueInput.createByReal(_level))\n"
    "    _pl = root.constructionPlanes.add(_ci)\n"
    "    _pl.name = _pname\n"
    "    _pl.isLightBulbOn = False   # a drilling reference, not geometry\n"
    "sk = root.sketches.add(_pl)\n"
    "_down = -1 if _mcp_dot(_pl.geometry.normal, _u) > 0 else 1    # an extrude runs along the normal\n"
    "def _at(a, b):\n"
    "    return sk.modelToSketchSpace(adsk.core.Point3D.create(*_mcp_xyz(_f, (a, b, _top))))\n"
)


@mcp.tool()
def drill_hole(diameter_mm: float, x_mm: float, y_mm: float,
               depth_mm: float, body_index: int = 0, body_name: str = "",
               head_diameter_mm: float = 0.0, head_depth_mm: float = 0.0) -> str:
    """Cut a circular hole straight down at (x, y), depth_mm deep measured from
    the TOP of the body (its highest point; body_name is safer than body_index). Down
    is down in the design's ViewCube; x_mm and y_mm count right and back from the
    origin, which is model X and Y in a Z-up design and X and -Z in a Y-up one. Only
    that body is cut - other bodies the hole passes through are left alone.

    head_diameter_mm: room for a screw head at the top, a 90-degree countersink; with
    head_depth_mm a flat-bottomed counterbore that deep.

    The drilling plane is a hidden construction plane, mcp_hole_plane_<body>_z<height>mm,
    on the body's flat top: the hole goes along when a parameter moves that. For holes
    on other faces use sketch_on_face + hole_on_face."""
    if head_diameter_mm and head_diameter_mm <= diameter_mm or head_depth_mm < 0 or (
            head_depth_mm and not head_diameter_mm):
        return ("ERROR: head_diameter_mm must be larger than diameter_mm, and head_depth_mm needs "
                "head_diameter_mm")
    R, D = diameter_mm / 20.0, depth_mm / 10.0
    x, y = x_mm / 10.0, y_mm / 10.0
    head = "" if not head_diameter_mm else (
        "HEAD, SUNK, HOLE = {!r}, {!r}, {!r}\n".format(head_diameter_mm / 20.0, head_depth_mm / 10.0, R) + (
            "sk = root.sketches.add(_pl)\n"
            "sk.sketchCurves.sketchCircles.addByCenterRadius(_at(X, Y), HEAD)\n"
            "inp = ext.createInput(sk.profiles.item(0), adsk.fusion.FeatureOperations.CutFeatureOperation)\n"
            "_real = adsk.core.ValueInput.createByReal\n"
            "inp.setOneSideExtent(\n"
            "    adsk.fusion.DistanceExtentDefinition.create(_real(SUNK or HEAD - HOLE)),\n"
            "    adsk.fusion.ExtentDirections.PositiveExtentDirection if _down > 0\n"
            "    else adsk.fusion.ExtentDirections.NegativeExtentDirection,\n"
            "    adsk.core.ValueInput.createByString('0 deg' if SUNK else '-45 deg'))\n"
            "inp.participantBodies = [body]\n"
            "_v = volume_of(body)\n"
            "ext.add(inp).name = 'ScrewHead'\n"
            "print('%s for the head: %g mm wide, %g mm deep | volume delta: %+.4f cm^3' % (\n"
            "      'counterbore' if SUNK else 'countersink', HEAD * 20, (SUNK or HEAD - HOLE) * 10,\n"
            "      volume_of(body) - _v))\n"))
    code = "X, Y = {!r}, {!r}\n".format(x, y) + (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "{body}"
        "_before = sum(volume_of(b) for b in root.bRepBodies)\n"
        + _TOP_DOWN_SKETCH +
        "sk.sketchCurves.sketchCircles.addByCenterRadius(_at(X, Y), {R})\n"
        "prof = sk.profiles.item(0)\n"
        "ext = root.features.extrudeFeatures\n"
        "inp = ext.createInput(prof, adsk.fusion.FeatureOperations.CutFeatureOperation)\n"
        "inp.setDistanceExtent(False, adsk.core.ValueInput.createByReal(_down * {D}))\n"
        "# Without this Fusion cuts EVERY body the hole crosses (lid and\n"
        "# enclosure together), and body_index was silently ignored.\n"
        "inp.participantBodies = [body]\n"
        "ext.add(inp)\n"
        "_after = sum(volume_of(b) for b in root.bRepBodies)\n"
        "_delta = _after - _before\n"
        "print('hole cut at ({xm}, {ym}) mm, {dpm} mm deep from the top of %s (%s) | volume delta: %+.4f cm^3'\n"
        "      % (body.name, _where, _delta))\n"
        "_mcp_told(_f)\n"
        "if abs(_delta) < 1e-7:\n"
        "    print('WARNING: volume delta ~ZERO - the cut had NO effect (missed the body or wrong depth/location).')\n"
    ).format(body=_body_line("root", body_index, body_name), R=R, D=D, xm=x_mm, ym=y_mm, dpm=depth_mm) + head
    return _send(code)


@mcp.tool()
def fillet_edges(radius_mm: float, body_index: int = 0, which: str = "all") -> str:
    """Round edges of a body. which='all' fillets every edge; 'vertical' only
    edges with vertical run; 'top' only edges lying on the top face plane - up and
    down as the design's ViewCube shows them."""
    if which not in ("all", "vertical", "top"):
        return "ERROR: which must be 'all', 'vertical' or 'top' (got {!r})".format(which)
    R = radius_mm / 10.0
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "body = root.bRepBodies.item({bi})\n"
        + _UP_AXIS +
        "_u = _mcp_sides()[2]\n"
        "_high = max(_mcp_dot(body.boundingBox.minPoint, _u), _mcp_dot(body.boundingBox.maxPoint, _u))\n"
        "edges = adsk.core.ObjectCollection.create()\n"
        "for e in body.edges:\n"
        "    sp = _mcp_dot(e.startVertex.geometry, _u)\n"
        "    ep = _mcp_dot(e.endVertex.geometry, _u)\n"
        "    is_vertical = abs(sp - ep) > 1e-6\n"
        "    on_top = (abs(sp - _high) < 1e-6) and (abs(ep - _high) < 1e-6)\n"
        "    if {w!r} == 'all':\n"
        "        edges.add(e)\n"
        "    elif {w!r} == 'vertical' and is_vertical:\n"
        "        edges.add(e)\n"
        "    elif {w!r} == 'top' and on_top:\n"
        "        edges.add(e)\n"
        "if edges.count == 0:\n"
        "    print('WARNING: no edges matched which={w} - nothing was filleted')\n"
        "else:\n"
        "    _len_mm = 0.0\n"
        "    for _e in edges:\n"
        "        try:\n"
        "            _len_mm += _e.length * 10.0\n"
        "        except Exception:\n"
        "            pass\n"
        "    _before = sum(volume_of(b) for b in root.bRepBodies)\n"
        "    fil = root.features.filletFeatures\n"
        "    inp = fil.createInput()\n"
        "    inp.addConstantRadiusEdgeSet(edges, adsk.core.ValueInput.createByReal({R}), True)\n"
        "    fil.add(inp)\n"
        "    _after = sum(volume_of(b) for b in root.bRepBodies)\n"
        "    _delta = _after - _before\n"
        "    print('filleted ' + str(edges.count) + ' edges (which={w}, r={rmm}mm)')\n"
        "    # A fillet of radius r along a 90-degree edge of length L changes\n"
        "    # volume by (1 - pi/4)*r^2*L = 0.215*r^2*L. A 5x overshoot means the\n"
        "    # blend propagated past the intended edges (tangent chain running\n"
        "    # into adjacent geometry) - or an edge sharper than ~48 degrees.\n"
        "    # Fusion reports SUCCESS and the body stays valid, so this is the\n"
        "    # only cheap detector.\n"
        "    _exp = 0.215 * ({rmm} ** 2) * _len_mm\n"
        "    _act = abs(_delta) * 1000.0\n"
        "    print('  volume delta %.2f mm^3 (expected ~%.2f for r=%s, L=%.1fmm at 90 degrees)'\n"
        "          % (_act, _exp, {rmm}, _len_mm))\n"
        "    if _exp > 0 and _act > 5.0 * _exp:\n"
        "        print('  *** WARNING: %.1fx the expected amount - the fillet '\n"
        "              'likely propagated BEYOND the selected edges and may have '\n"
        "              'filled in geometry elsewhere. Verify with cross_section.'\n"
        "              % (_act / _exp))\n"
    ).format(bi=body_index, w=which, R=R, rmm=radius_mm)
    return _send(code)


@mcp.tool()
def shell_body(thickness_mm: float, body_index: int = 0, open_top: bool = True,
               body_name: str = "") -> str:
    """Hollow a body to a wall thickness. open_top=True removes the top face to
    make an open enclosure (top as the ViewCube shows it); False makes a fully closed hollow body."""
    T = thickness_mm / 10.0
    code = (_UP_AXIS +
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "{body}"
        "_before = volume_of(body)\n"
        "shells = root.features.shellFeatures\n"
        "faces = adsk.core.ObjectCollection.create()\n"
        "if {ot}:\n"
        "    _u = _mcp_sides()[2]\n"
        "    faces.add(max(body.faces, key=lambda f: _mcp_dot(f.centroid, _u)))\n"
        "else:\n"
        "    faces.add(body)\n"
        "inp = shells.createInput(faces)\n"
        "inp.insideThickness = adsk.core.ValueInput.createByReal({T})\n"
        "shells.add(inp)\n"
        "{body2}"
        "_after = volume_of(_body2)\n"
        "_delta = _after - _before\n"
        "_sliv = 0\n"
        "for f in _body2.faces:\n"
        "    try:\n"
        "        if f.area < 0.0005:   # 0.05 mm^2, as sliver_face_count()\n"
        "            _sliv += 1\n"
        "    except Exception:\n"
        "        pass\n"
        "print('shelled to {tmm}mm (open_top={ot}) | volume delta: {{:+.4f}} cm^3 | slivers: {{}}'.format(_delta, _sliv))\n"
        "if abs(_delta) < 1e-7:\n"
        "    print('WARNING: volume delta ~ZERO - shell had NO effect (thickness too large for the body?).')\n"
        "if _sliv:\n"
        "    print('WARNING: ' + str(_sliv) + ' sliver face(s) - shell may have produced bad geometry.')\n"
    ).format(body=_body_line("root", body_index, body_name), ot=open_top, T=T, tmm=thickness_mm,
             body2=_body_line("root", body_index, body_name, "_body2"))
    return _send(code)


# Metric coarse pitches (ISO 261), and the standard coarse tap drills. A size
# or pitch not in the drill table uses major - pitch, the standard formula -
# which is what makes fine pitches come out right (M8x1 -> 7.0, not 6.8).
_METRIC_COARSE_PITCH = {
    1.6: 0.35, 2: 0.4, 2.5: 0.45, 3: 0.5, 3.5: 0.6, 4: 0.7, 5: 0.8, 6: 1.0,
    7: 1.0, 8: 1.25, 10: 1.5, 12: 1.75, 14: 2.0, 16: 2.0, 18: 2.5, 20: 2.5,
    22: 2.5, 24: 3.0, 27: 3.0, 30: 3.5,
}
_METRIC_COARSE_DRILL = {
    1.6: 1.25, 2: 1.6, 2.5: 2.05, 3: 2.5, 3.5: 2.9, 4: 3.3, 5: 4.2, 6: 5.0,
    8: 6.8, 10: 8.5, 12: 10.2,
}
# Unified (UNC/UNF) tap drills in mm, ~75% thread (standard number/letter/
# fractional drills). #8-32, #10-24 and #10-32 keep the metric-drill
# substitutes earlier releases used, so existing designs do not change.
_UNIFIED_DRILL = {
    "#0-80": 1.19, "#1-64": 1.51, "#1-72": 1.51, "#2-56": 1.78, "#2-64": 1.78,
    "#3-48": 1.99, "#3-56": 2.08, "#4-40": 2.26, "#4-48": 2.37, "#5-40": 2.58,
    "#5-44": 2.64, "#6-32": 2.7, "#6-40": 2.87, "#8-32": 3.4, "#8-36": 3.45,
    "#10-24": 3.9, "#10-32": 4.1, "#12-24": 4.5, "#12-28": 4.62,
    "1/4-20": 5.1, "1/4-28": 5.4, "5/16-18": 6.53, "5/16-24": 6.91,
    "3/8-16": 7.94, "3/8-24": 8.43, "7/16-14": 9.35, "7/16-20": 9.92,
    "1/2-13": 10.72, "1/2-20": 11.51, "5/8-11": 13.49, "5/8-18": 14.68,
    "3/4-10": 16.67, "3/4-16": 17.46,
}


def _tap_drill(thread_size: str):
    """Parse a thread designation -> (drill_mm, canonical, kind, size, pitch).

    Case-insensitive; accepts 'M3', 'm4', 'M4X0.7', 'M8 x 1', '#10-32',
    '10-32', '1/4-20', '1/4-20 UNC'. For metric, `pitch` is in mm; for
    unified it is threads per inch. Raises ValueError for anything it cannot
    size - it never guesses. (It used to fall back to M3's 2.5 mm drill, so
    an M20 or a lowercase 'm4' silently got a 2.5 mm hole.)"""
    s = thread_size.strip().upper().replace(" ", "").replace('"', "")
    for suffix in ("UNEF", "UNC", "UNF"):
        if s.endswith(suffix):
            s = s[:-len(suffix)]
            break
    m = re.fullmatch(r"M(\d+(?:\.\d+)?)(?:[X\u00d7](\d+(?:\.\d+)?))?", s)
    if m:
        d = float(m.group(1))
        coarse = _METRIC_COARSE_PITCH.get(d)
        p = float(m.group(2)) if m.group(2) else coarse
        if p is None:
            raise ValueError("M{:g} has no standard coarse pitch in the table - "
                             "give the pitch, e.g. 'M{:g}x1.5'".format(d, d))
        if not 0 < p < d / 2:
            raise ValueError("pitch {:g} mm is implausible for M{:g}".format(p, d))
        if coarse is not None and abs(p - coarse) < 1e-9 and d in _METRIC_COARSE_DRILL:
            drill = _METRIC_COARSE_DRILL[d]
        else:
            drill = round(d - p, 3)
        return drill, "M{:g}x{:g}".format(d, p), "metric", d, p
    m = re.fullmatch(r"(#?\d+|\d+/\d+)-(\d+)", s)
    if m:
        size = m.group(1)
        if "/" not in size and not size.startswith("#"):
            size = "#" + size
        key = "{}-{}".format(size, m.group(2))
        if key in _UNIFIED_DRILL:
            return _UNIFIED_DRILL[key], key, "unified", size, int(m.group(2))
        raise ValueError("unified size {} is not in the tap-drill table".format(key))
    raise ValueError("unrecognised thread size {!r}".format(thread_size))


@mcp.tool()
def tapped_hole(thread_size: str, x_mm: float, y_mm: float, depth_mm: float,
                body_index: int = 0, tap_drill_only: bool = True,
                tap_drill_mm: float = None, body_name: str = "") -> str:
    """Create a tapped hole at (x, y), cutting straight down from the TOP of
    the body (its highest point; body_name is safer than body_index); only that body is cut. x_mm and y_mm
    count right and back from the origin, as in drill_hole.

    thread_size: e.g. 'M3', 'M4x0.7', 'M8x1' (fine pitch), '#6-32', '10-32',
    '1/4-20' - case-insensitive. Metric drills are major minus pitch, so any
    pitch works; unified sizes come from a table. An unrecognised size is an
    ERROR and nothing is cut - never a guess. Pass tap_drill_mm to size the
    hole yourself. tap_drill_only=True (default) cuts only the tap-drill hole,
    for threading with a real tap (best for 3D-printed and hand-tapped parts).
    False also applies a MODELED thread (visualization / CNC), and prints a
    WARNING, with the reason, if Fusion has no matching designation.
    """
    try:
        drill_mm, canon, kind, size, pitch = _tap_drill(thread_size)
    except ValueError as e:
        if tap_drill_mm is None:
            return ("ERROR: {}. Nothing was cut. Supported: metric 'M<d>' or "
                    "'M<d>x<pitch>' (any pitch), and unified: {}. Or pass "
                    "tap_drill_mm to size the hole yourself."
                    .format(e, ", ".join(sorted(_UNIFIED_DRILL))))
        drill_mm, canon, kind, size, pitch = None, thread_size, None, None, None
    if tap_drill_mm is not None:
        drill_mm = float(tap_drill_mm)
    drill = drill_mm / 20.0  # radius in cm
    D = depth_mm / 10.0
    x, y = x_mm / 10.0, y_mm / 10.0
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "{body}"
        "_ts = {ts!r}\n"
        "_before = sum(volume_of(b) for b in root.bRepBodies)\n"
        + _TOP_DOWN_SKETCH +
        "sk.sketchCurves.sketchCircles.addByCenterRadius(_at({x}, {y}), {R})\n"
        "prof = sk.profiles.item(0)\n"
        "ext = root.features.extrudeFeatures\n"
        "inp = ext.createInput(prof, adsk.fusion.FeatureOperations.CutFeatureOperation)\n"
        "inp.setDistanceExtent(False, adsk.core.ValueInput.createByReal(_down * {D}))\n"
        "inp.participantBodies = [body]   # only the chosen body\n"
        "hole = ext.add(inp)\n"
        "_after = sum(volume_of(b) for b in root.bRepBodies)\n"
        "_delta = _after - _before\n"
        "print('tap-drill hole (%s, dia {dmm}mm) cut at ({xm},{ym})mm, {dpm}mm deep from the top of %s (%s) | volume delta: %+.4f cm^3'\n"
        "      % (_ts, body.name, _where, _delta))\n"
        "_mcp_told(_f)\n"
        "if abs(_delta) < 1e-7:\n"
        "    print('WARNING: volume delta ~ZERO - tap-drill cut had NO effect (missed body / wrong location / depth).')\n"
    ).format(body=_body_line("root", body_index, body_name), x=x, y=y, R=drill, D=D, ts=canon, dmm=drill_mm,
             xm=x_mm, ym=y_mm, dpm=depth_mm)
    if not tap_drill_only:
        code += _modeled_thread_code(canon, kind, size, pitch)
    return _send(code)


def _modeled_thread_code(canon, kind, size, pitch) -> str:
    """Generated code that puts a modeled internal thread on the side face of
    `hole` (an ExtrudeFeature in `root`).

    Written against the ThreadDataQuery API as it actually behaves (checked
    live): allSizes / allDesignations / allClasses return sequences directly.
    The getAll* methods called before 1.9.1 do not exist, so modeled threads
    never worked. Fusion lists inch sizes as decimal inches, some labelled
    ('0.19(#10)', '0.25'), and inch designations drop the '#' ('10-32 UNF')."""
    return (
        "_ts = " + repr(canon) + "\n"
        "KIND = " + repr(kind) + "\n"
        "MAJOR = " + repr(size) + "\n"
        "PITCH = " + repr(pitch) + "\n"
        "_applied = None\n"
        "_why = 'unknown'\n"
        "try:\n"
        "    import re as _re\n"
        "    threads = root.features.threadFeatures\n"
        "    q = threads.threadDataQuery\n"
        "    tclass = None\n"
        "    if KIND == 'metric':\n"
        "        tclass = q.defaultMetricThreadType\n"
        "        want_d = MAJOR\n"
        "    elif KIND == 'unified':\n"
        "        tclass = q.defaultInchThreadType\n"
        "        # nominal diameter in inches: #n -> 0.060 + 0.013n; a/b -> a/b\n"
        "        if MAJOR.startswith('#'):\n"
        "            want_d = 0.060 + 0.013 * int(MAJOR[1:])\n"
        "        else:\n"
        "            _n, _dn = MAJOR.split('/')\n"
        "            want_d = float(_n) / float(_dn)\n"
        "    else:\n"
        "        _why = 'designation %r cannot be matched to a Fusion thread' % _ts\n"
        "    size = None\n"
        "    if tclass:\n"
        "        for s in q.allSizes(tclass):\n"
        "            _m = _re.match(r'[\\d.]+', s)\n"
        "            if _m and abs(float(_m.group(0)) - want_d) < 1e-3:\n"
        "                size = s\n"
        "                break\n"
        "        if size is None:\n"
        "            _why = 'thread type %r has no size for %s' % (tclass, _ts)\n"
        "    desig = None\n"
        "    if size is not None:\n"
        "        desigs = list(q.allDesignations(tclass, size))\n"
        "        for dsg in desigs:\n"
        "            du = dsg.replace(' ', '').upper()\n"
        "            if KIND == 'metric':\n"
        "                _m = _re.match(r'M([\\d.]+)X([\\d.]+)', du)\n"
        "                if _m and abs(float(_m.group(2)) - PITCH) < 1e-6:\n"
        "                    desig = dsg\n"
        "                    break\n"
        "            else:\n"
        "                want = '%s-%d' % (MAJOR.lstrip('#'), PITCH)\n"
        "                if du.startswith(want) and not du[len(want):len(want) + 1].isdigit():\n"
        "                    desig = dsg\n"
        "                    break\n"
        "        if desig is None:\n"
        "            _why = 'none of %s matches %s' % (desigs, _ts)\n"
        "    side = None\n"
        "    for f in hole.sideFaces:\n"
        "        side = f\n"
        "        break\n"
        "    if desig and side is None:\n"
        "        _why = 'the cut produced no side face to thread'\n"
        "    if desig and side is not None:\n"
        "        classes = list(q.allClasses(True, tclass, desig))\n"
        "        # the usual default fit: 6H metric, 2B unified\n"
        "        cls = next((c for c in classes if c in ('6H', '2B')),\n"
        "                   classes[0] if classes else '')\n"
        "        # createThreadInfo(isInternal, threadType, designation, class)\n"
        "        tinfo = threads.createThreadInfo(True, tclass, desig, cls)\n"
        "        tin = threads.createInput(side, tinfo)\n"
        "        tin.isModeled = True\n"
        "        threads.add(tin)\n"
        "        _applied = '%s %s' % (desig, cls)\n"
        "except Exception as _te:\n"
        "    _why = str(_te)[:120]\n"
        "if _applied:\n"
        "    print('modeled thread applied: ' + _applied)\n"
        "else:\n"
        "    print('WARNING: modeled thread NOT applied (%s). The tap-drill hole '\n"
        "          'above was cut.' % _why)\n"
    )


# ==========================================================================
# FACE-REFERENCED FEATURES
# ==========================================================================
_SIDES = ("top", "bottom", "front", "back", "left", "right")


@mcp.tool()
def sketch_on_face(component_name: str = "", which: str = "top",
                   body_index: int = 0, body_name: str = "") -> str:
    """Select an existing face (by orientation) and stash it for the next
    face-referenced operation. which: top/bottom/front/back/left/right, as the
    design's ViewCube shows them: the face whose centre lies furthest that way.
    Leave component_name empty for the root component. Call hole_on_face immediately after (single-slot selection;
    don't interleave other operations). Verify with view_model on complex parts."""
    if which not in _SIDES:
        return "ERROR: which must be one of {} (got {!r})".format(", ".join(_SIDES), which)
    code = (_UP_AXIS +
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "cn = {cn!r}\n"
        "host = find_component(cn)   # raises on a miss; never falls back to root\n"
        "{body}"
        "_v = _mcp_side({w!r})\n"
        "best = max(body.faces, key=lambda f: _mcp_dot(f.centroid, _v))\n"
        "import __main__ as _m\n"
        "_m._mcp_face = best\n"
        "c = best.centroid\n"
        "print('selected ' + str({w!r}) + ' face: centroid=({{:.2f}},{{:.2f}},{{:.2f}})cm area={{:.3f}}'.format(c.x,c.y,c.z,best.area))\n"
    ).format(cn=component_name, body=_body_line("host", body_index, body_name), w=which)
    return _send(code)


@mcp.tool()
def hole_on_face(diameter_mm: float, u_mm: float, v_mm: float,
                 depth_mm: float, through: bool = False) -> str:
    """Drill a hole into the face most recently selected by sketch_on_face.
    (u, v) are mm offsets from that face's centroid along the face's own axes.
    through=True cuts all the way; otherwise cuts to depth. Run sketch_on_face first."""
    R, D = diameter_mm / 20.0, depth_mm / 10.0
    u, v = u_mm / 10.0, v_mm / 10.0
    code = (
        "import __main__ as _m\n"
        "face = getattr(_m, '_mcp_face', None)\n"
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "if face is None:\n"
        "    print('ERROR: no face selected - call sketch_on_face first')\n"
        "elif not face.isValid:\n"
        "    print('ERROR: the selected face no longer exists (the body changed, or '\n"
        "          'its document was closed) - call sketch_on_face again')\n"
        "else:\n"
        "    comp = face.body.parentComponent\n"
        "    # measured in the face's OWN component: the root's bodies do not\n"
        "    # change when a component's do, so every such hole read as a no-op\n"
        "    def _vol():\n"
        "        return sum(volume_of(b) for b in comp.bRepBodies)\n"
        "    _before = _vol()\n"
        "    # sketches.add(face) also projects the face's edges, making a second\n"
        "    # profile (the face around the hole) that item(0) could pick instead\n"
        "    sk = comp.sketches.addWithoutEdges(face)\n"
        "    ctr2d = sk.modelToSketchSpace(face.centroid)\n"
        "    cpt = adsk.core.Point3D.create(ctr2d.x + {u}, ctr2d.y + {v}, 0)\n"
        "    sk.sketchCurves.sketchCircles.addByCenterRadius(cpt, {R})\n"
        "    prof = sk.profiles.item(0)\n"
        "    ext = comp.features.extrudeFeatures\n"
        "    inp = ext.createInput(prof, adsk.fusion.FeatureOperations.CutFeatureOperation)\n"
        "    inp.participantBodies = [face.body]   # only the body that owns the face\n"
        "    if {thru}:\n"
        "        ext_dir = adsk.fusion.ExtentDirections.NegativeExtentDirection\n"
        "        inp.setAllExtent(ext_dir)\n"
        "    else:\n"
        "        inp.setDistanceExtent(False, adsk.core.ValueInput.createByReal(-{D}))\n"
        "    ext.add(inp)\n"
        "    _delta = _vol() - _before\n"
        "    print('hole on face at u={um} v={vm} mm | volume delta: {{:+.4f}} cm^3'.format(_delta))\n"
        "    if abs(_delta) < 1e-7:\n"
        "        print('WARNING: volume delta ~ZERO - cut had NO effect (missed body / wrong face / depth).')\n"
    ).format(u=u, v=v, R=R, D=D, thru=through, um=u_mm, vm=v_mm)
    return _send(code)


# ==========================================================================
# MEASUREMENT & STATE
# ==========================================================================
@mcp.tool()
def get_model_state() -> str:
    """Comprehensive design state in ONE call - replaces hand-rolled introspection
    and makes crash recovery a single query. ALWAYS leads with the active
    DOCUMENT identity (name + lineage id + saved/unsaved) so you know which
    document you're about to clear/save/overwrite. Then per body: name, validity,
    volume (cm^3), bbox (mm, along x, y and z), face/edge counts, and sub-threshold ("sliver") face
    count. Plus sketch count and timeline feature names."""
    code = _UP_AXIS + (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "lines = []\n"
        "# --- document identity FIRST (prevents wrong-doc overwrites) ---\n"
        "try:\n"
        "    doc = app.activeDocument\n"
        "    dname = doc.name\n"
        "    try:\n"
        "        if doc.dataFile:\n"
        "            lineage = doc.dataFile.id\n"
        "            saved = 'SAVED'\n"
        "        else:\n"
        "            lineage = '(none)'\n"
        "            saved = 'UNSAVED'\n"
        "    except Exception:\n"
        "        # app.data unavailable: the lineage CANNOT be read. Saying\n"
        "        # UNSAVED here is what leads to saveAs -> a duplicate design.\n"
        "        lineage = 'UNKNOWN (app.data unavailable)'\n"
        "        saved = 'UNKNOWN - run document_report() before saving'\n"
        "    lines.append('ACTIVE DOCUMENT: ' + dname + '  [' + saved + ']  lineage=' + str(lineage))\n"
        "except Exception:\n"
        "    lines.append('ACTIVE DOCUMENT: (could not read)')\n"
        "lines.append('up axis: ' + _mcp_letter(_mcp_sides()[2]).upper())\n"
        "lines.append('--')\n"
        "for b in root.bRepBodies:\n"
        "    bb = b.boundingBox\n"
        "    dx = (bb.maxPoint.x-bb.minPoint.x)*10\n"
        "    dy = (bb.maxPoint.y-bb.minPoint.y)*10\n"
        "    dz = (bb.maxPoint.z-bb.minPoint.z)*10\n"
        "    try:\n"
        "        valid = b.isValid\n"
        "    except Exception:\n"
        "        valid = '?'\n"
        "    slivers = 0\n"
        "    _fcount = b.faces.count\n"
        "    _scan = b.faces if _fcount <= 4000 else []\n"
        "    for f in _scan:\n"
        "        try:\n"
        "            if f.area < 0.0005:   # 0.05 mm^2, as sliver_face_count()\n"
        "                slivers += 1\n"
        "        except Exception:\n"
        "            pass\n"
        "    _sl = str(slivers) if _fcount <= 4000 else 'skipped(>4000 faces)'\n"
        "    lines.append('{}: valid={} vol={:.3f}cm^3 bbox={:.1f}x{:.1f}x{:.1f}mm faces={} edges={} slivers={}'.format(\n"
        "        b.name, valid, volume_of(b), dx, dy, dz, _fcount, b.edges.count, _sl))\n"
        "lines.append('--')\n"
        "lines.append('bodies: ' + str(root.bRepBodies.count) + '   sketches: ' + str(root.sketches.count))\n"
        "try:\n"
        "    tl = design.timeline\n"
        "    feats = []\n"
        "    for i in range(tl.count):\n"
        "        try:\n"
        "            feats.append(tl.item(i).name)\n"
        "        except Exception:\n"
        "            feats.append('<?>')\n"
        "    lines.append('timeline (' + str(tl.count) + '): ' + ', '.join(feats))\n"
        "except Exception:\n"
        "    lines.append('timeline: (none / direct-modeling doc)')\n"
        "print('\\n'.join(lines))\n"
    )
    return _send(code, compact=False)


@mcp.tool()
def measure_distance(which_a: str, which_b: str, body_index: int = 0,
                     body_name: str = "") -> str:
    """Measure true distance (mm) between two reference faces of a body, each
    selected by orientation: top/bottom/front/back/left/right, as the ViewCube
    shows them. Centroid to centroid. More trustworthy than the bounding box for verifying features."""
    for w in (which_a, which_b):
        if w not in _SIDES:
            return "ERROR: {!r} is not one of {}".format(w, ", ".join(_SIDES))
    code = (_UP_AXIS +
        "import math\n"
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "{body}"
        "def pick(which):\n"
        "    v = _mcp_side(which)\n"
        "    return max(body.faces, key=lambda f: _mcp_dot(f.centroid, v))\n"
        "fa=pick({a!r}); fb=pick({b!r})\n"
        "ca,cb=fa.centroid,fb.centroid\n"
        "d=math.sqrt((ca.x-cb.x)**2+(ca.y-cb.y)**2+(ca.z-cb.z)**2)*10\n"
        "print('distance ' + str({a!r}) + '<->' + str({b!r}) + ' = {{:.3f}} mm'.format(d))\n"
    ).format(body=_body_line("root", body_index, body_name), a=which_a, b=which_b)
    return _send(code, compact=False)


@mcp.tool()
def cross_section(body_index: int = 0, axis: str = "z", at_mm: float = None,
                  span_axis: str = "x", samples: int = 41,
                  at_a_mm: float = None, at_b_mm: float = None, body_name: str = "") -> str:
    """Scan a line of points through a body, printing an ASCII solid/void row
    (#=solid .=void) plus the mm coordinates of every boundary. The fastest way
    to check wall thickness, trapped voids or a missed cut without a screenshot.

    Sweeps `span_axis` across the bbox, holding the other two axes at their mid
    value (or at `at_mm` along `axis`). Pin the held axes with at_a_mm/at_b_mm
    to scan through a specific feature, e.g. span_axis='y', at_a_mm=3.8."""
    if axis not in ("x", "y", "z") or span_axis not in ("x", "y", "z"):
        return "ERROR: axis and span_axis must be 'x', 'y' or 'z' (got {!r}, {!r})".format(
            axis, span_axis)
    if at_mm is not None and axis == span_axis:
        return ("ERROR: at_mm fixes `axis`, but the scan runs along that same axis "
                "({0}), so it would be ignored. Pass a different axis or span_axis, "
                "or pin the held axes with at_a_mm / at_b_mm.".format(axis))
    at_expr = "None" if at_mm is None else str(at_mm / 10.0)
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "{body}"
        "bb = body.boundingBox\n"
        "mn, mx = bb.minPoint, bb.maxPoint\n"
        "ax = {ax!r}\n"
        "span = {sp!r}\n"
        "at = {at}\n"
        "N = {n}\n"
        "def axval(p, a):\n"
        "    return getattr(p, a)\n"
        "# fixed coords for the two non-span axes\n"
        "all_axes = ['x','y','z']\n"
        "others = [a for a in all_axes if a != span]\n"
        "fixed = {{}}\n"
        "PINS = {pins!r}\n"
        "for idx, a in enumerate(others):\n"
        "    if PINS[idx] is not None:\n"
        "        fixed[a] = PINS[idx] / 10.0     # mm -> cm\n"
        "    elif a == ax and at is not None:\n"
        "        fixed[a] = at\n"
        "    else:\n"
        "        fixed[a] = (axval(mn,a)+axval(mx,a))/2.0\n"
        "lo = axval(mn, span); hi = axval(mx, span)\n"
        "_INSIDE = adsk.fusion.PointContainment.PointInsidePointContainment\n"
        "_queries = [0]\n"
        "def probe(t):\n"
        "    coord = {{span:t}}\n"
        "    coord.update(fixed)\n"
        "    pt = adsk.core.Point3D.create(coord['x'],coord['y'],coord['z'])\n"
        "    _queries[0] += 1\n"
        "    return body.pointContainment(pt) == _INSIDE\n"
        "row = []\n"
        "states = []\n"
        "for i in range(N):\n"
        "    t = lo + (hi-lo)*i/(N-1)\n"
        "    solid = probe(t)\n"
        "    row.append('#' if solid else '.')\n"
        "    states.append((t, solid))\n"
        "print('cross-section of ' + body.name + ' along ' + span + ' (#=solid .=void):')\n"
        "print(''.join(row))\n"
        "print('span ' + span + ': {{:.1f}}mm .. {{:.1f}}mm at '.format(lo*10,hi*10) + \n"
        "      ', '.join(a+'={{:.1f}}mm'.format(fixed[a]*10) for a in others))\n"
        "# boundaries\n"
        "# Refine ONLY at transitions by bisection. A uniform scan wastes kernel\n"
        "# queries deep inside solid regions while giving boundary precision of\n"
        "# only span/N; ~8 bisections per transition costs a handful of extra\n"
        "# queries and improves precision by ~256x.\n"
        "bounds = []\n"
        "for i in range(1,len(states)):\n"
        "    if states[i][1] != states[i-1][1]:\n"
        "        a, b_ = states[i-1][0], states[i][0]\n"
        "        a_solid = states[i-1][1]\n"
        "        for _ in range(8):\n"
        "            mid = (a + b_) / 2.0\n"
        "            if probe(mid) == a_solid:\n"
        "                a = mid\n"
        "            else:\n"
        "                b_ = mid\n"
        "        edge_mm = (a + b_) / 2.0 * 10\n"
        "        kind = 'solid->void' if a_solid else 'void->solid'\n"
        "        bounds.append('{{:.3f}}mm {{}}'.format(edge_mm, kind))\n"
        "print('boundaries: ' + ('; '.join(bounds) if bounds else 'none (uniform)'))\n"
        "if len(bounds) >= 2:\n"
        "    try:\n"
        "        _w = []\n"
        "        for _k in range(0, len(bounds)-1, 2):\n"
        "            _a = float(bounds[_k].split('mm')[0])\n"
        "            _b = float(bounds[_k+1].split('mm')[0])\n"
        "            _w.append(abs(_b-_a))\n"
        "        if _w:\n"
        "            print('spans: ' + ', '.join('%.3fmm' % x for x in _w))\n"
        "    except Exception:\n"
        "        pass\n"
        "print('(%d kernel queries)' % _queries[0])\n"
    ).format(body=_body_line("root", body_index, body_name), ax=axis, sp=span_axis, at=at_expr, n=max(5, samples),
             pins=[at_a_mm, at_b_mm])
    return _send(code, compact=False)


@mcp.tool()
def list_faces(body_index: int = 0, max_faces: int = 40, body_name: str = "") -> str:
    """List a body's faces with a stable tempId, centroid (mm), area (mm^2), and
    surface type. The tempId lets you re-select the same face on a later call
    (pass it to face-targeted raw code via body.findByTempId). Essential for
    multi-step face work; sorted largest-area first."""
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "%s"
        "rows = []\n"
        "_cap = 4000   # bound kernel area/centroid queries on dense bodies\n"
        "_seen = 0\n"
        "for f in body.faces:\n"
        "    _seen += 1\n"
        "    if _seen > _cap:\n"
        "        break\n"
        "    try:\n"
        "        c = f.centroid\n"
        "        st = type(f.geometry).__name__\n"
        "        rows.append((f.area, f.tempId, c.x*10, c.y*10, c.z*10, st))\n"
        "    except Exception:\n"
        "        pass\n"
        "rows.sort(key=lambda r: -r[0])\n"
        "lines = []\n"
        "for r in rows[:%d]:\n"
        "    lines.append('tempId={} area={:.2f}mm^2 centroid=({:.1f},{:.1f},{:.1f})mm {}'.format(\n"
        "        r[1], r[0]*100, r[2], r[3], r[4], r[5]))\n"
        "print('faces of ' + body.name + ' (' + str(body.faces.count) + ' total'\n"
        "      + (', measured first ' + str(_cap) if _seen > _cap else '') + '):')\n"
        "print('\\n'.join(lines))\n"
    ) % (_body_line("root", body_index, body_name), max_faces)
    return _send(code, compact=False)


# Generated-code fragment: the point half-way ALONG an edge (cm). Averaging the
# end points gave the middle of the chord, which is off the curve for an arc -
# an arch from z=0 up to z=20 and back read as z=0, so select_edges' z filter
# picked the wrong edges. A closed edge (a hole's rim) gives its centre.
_EDGE_MID = (
    "def _mcp_edge_mid(e):\n"
    "    ev = e.evaluator\n"
    "    _ok, t0, t1 = ev.getParameterExtents()\n"
    "    _ok, m = ev.getPointAtParameter((t0 + t1) / 2.0)\n"
    "    _ok, a, b = ev.getEndPoints()\n"
    "    if a.distanceTo(b) < 1e-6:\n"
    "        return ((a.x + m.x) / 2.0, (a.y + m.y) / 2.0, (a.z + m.z) / 2.0)\n"
    "    return (m.x, m.y, m.z)\n"
)


@mcp.tool()
def list_edges(body_index: int = 0, max_edges: int = 40, body_name: str = "") -> str:
    """List a body's edges with a stable tempId, length (mm), midpoint (mm; the
    centre, for a closed edge such as a hole's rim), and the ADJACENT SURFACE-TYPE PAIR (e.g. Cylinder|Cone) - which is how you
    actually target a fillet. Sorted longest first. Degenerate edges (zero
    length or <2 faces) are skipped and counted, so iteration never raises
    'Bad index parameter'. Feed the tempIds to select_edges/fillet_edges_smart."""
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "%s"
        + _EDGE_MID +
        "rows = []\n"
        "skipped = 0\n"
        "for e in body.edges:\n"
        "    try:\n"
        "        # guard: tangential lofts can leave zero-length edges with <2\n"
        "        # faces; e.faces.item(1) then raises 'Bad index parameter'\n"
        "        if e.faces.count < 2 or e.length*10 < 1e-4:\n"
        "            skipped += 1\n"
        "            continue\n"
        "        mid = tuple(v * 10 for v in _mcp_edge_mid(e))\n"
        "        L = e.length*10\n"
        "        fa = type(e.faces.item(0).geometry).__name__\n"
        "        fb = type(e.faces.item(1).geometry).__name__\n"
        "        pair = '|'.join(sorted((fa, fb)))\n"
        "        rows.append((L, e.tempId, mid, pair))\n"
        "    except Exception:\n"
        "        skipped += 1\n"
        "rows.sort(key=lambda r: -r[0])\n"
        "lines = []\n"
        "for r in rows[:%d]:\n"
        "    lines.append('tempId={} len={:.2f}mm mid=({:.1f},{:.1f},{:.1f})mm  {}'.format(\n"
        "        r[1], r[0], r[2][0], r[2][1], r[2][2], r[3]))\n"
        "print('edges of ' + body.name + ' (' + str(body.edges.count) + ' total, '\n"
        "      + str(skipped) + ' degenerate skipped):')\n"
        "print('\\n'.join(lines))\n"
    ) % (_body_line("root", body_index, body_name), max_edges)
    return _send(code, compact=False)


@mcp.tool()
def heartbeat() -> str:
    """Crash-vs-busy check with explicit recovery guidance. Reads the listener's
    /ping channel (separate from geometry execution, so it answers even during a
    hung op). If it responds: Fusion is alive - check busy/current_job to see if
    an op is still running. If it errors/times out: Fusion likely crashed -
    restart the MCPListener add-in. (ping_fusion returns the same liveness data;
    this adds the recovery instructions.)"""
    try:
        r = requests.get(LISTENER_URL + "/ping", headers=_headers(), timeout=5)
        refused = _refused(r)
        if refused:
            return refused
        d = r.json()
        pm = _check_protocol(d)
        if pm:
            return pm
        note = _others_note(d, "in the last 10 minutes")
        return ("SUCCESS (Fusion ALIVE):\nbusy={} current_job={} idle_seconds={}\n"
                "If busy=True a job is still running - poll job_status. If you "
                "expected a result and busy=False, the op finished; call "
                "get_state() or get_model_state().".format(
                    d.get('busy'), d.get('current_job'), d.get('idle_seconds'))
                + ("\n" + note if note else ""))
    except Exception as e:
        return ("LISTENER NOT RESPONDING ({}).\nFusion likely crashed or the "
                "add-in stopped. Restart it: Shift+S > Add-Ins > MCPListener > "
                "Run. Then call get_state() to see what survived.".format(e))


# ==========================================================================
# VISUAL FEEDBACK
# ==========================================================================
def _capture_program(shots, width, height, projection, show, hide,
                     restore_camera, warmup_path):
    """Generated code that takes one screenshot per shot.

    Each shot is a dict (lengths in cm): {'orientation': name} or
    {'eye': (x,y,z), 'target': (x,y,z), 'up': (x,y,z) or None}, plus optional
    'zoom': (cx, cy, cz, radius) or 'extent' (visible width), 'path' and
    'label'. Named orientations go through Fusion's ViewCube, so they follow
    the design's up axis; an explicit view with no 'up' uses that axis too.
    Bodies are shown/hidden for the shots and always restored."""
    head = ("SHOTS = {!r}\nW, H = {!r}, {!r}\nORTHO = {!r}\nSHOW = {!r}\n"
            "HIDE = {!r}\nRESTORE_CAMERA = {!r}\nWARMUP = {!r}\n").format(
                shots, int(width), int(height), projection == "ortho",
                list(show), list(hide), bool(restore_camera), warmup_path)
    return head + (
        "import math\n"
        "vp = app.activeViewport\n"
        "design = _require_design()\n"
        "_bodies = []\n"
        "for _c in design.allComponents:\n"
        "    _bodies.extend(list(_c.bRepBodies) + list(_c.meshBodies))\n"
        "_names = sorted(set(b.name for b in _bodies))\n"
        "_missing = [n for n in SHOW + HIDE if n not in _names]\n"
        "if _missing:\n"
        "    raise RuntimeError('no body named %s. Bodies: %s'\n"
        "                       % (', '.join(repr(n) for n in _missing), ', '.join(_names)))\n"
        "_vis0 = [(b, b.isLightBulbOn) for b in _bodies]\n"
        "_cam0 = vp.camera\n"
        "_cam0.isSmoothTransition = False   # no animation into the next capture\n"
        "_VC = dict(iso='IsoTopRightViewOrientation', top='TopViewOrientation',\n"
        "           bottom='BottomViewOrientation', front='FrontViewOrientation',\n"
        "           back='BackViewOrientation', left='LeftViewOrientation',\n"
        "           right='RightViewOrientation')\n"
        "def _set_type(t):\n"
        "    # always on its own: extents or an eye distance assigned together\n"
        "    # with a new camera type are lost (measured live)\n"
        "    cam = vp.camera\n"
        "    if cam.cameraType != t:\n"
        "        cam.isSmoothTransition = False\n"
        "        cam.cameraType = t\n"
        "        vp.camera = cam\n"
        "def _orient(name):\n"
        "    cam = vp.camera\n"
        "    cam.isSmoothTransition = False\n"
        "    try:\n"
        "        cam.viewOrientation = getattr(adsk.core.ViewOrientations, _VC[name])\n"
        "        # isFitView makes the turn take effect at once. Without it the\n"
        "        # viewport turns an event cycle or two LATER, so the camera read\n"
        "        # back below was still the old one - and setting that again undid\n"
        "        # the turn: 'front' came out as whatever was on screen before.\n"
        "        cam.isFitView = True\n"
        "        vp.camera = cam\n"
        "        adsk.doEvents()\n"
        "        return vp.camera, 'ViewCube ' + name\n"
        "    except Exception as _oe:\n"
        "        # fixed Z-up presets, used only if the ViewCube route fails\n"
        "        eyes = dict(iso=(1, -1, 1), top=(0, 0, 1), bottom=(0, 0, -1), front=(0, -1, 0),\n"
        "                    back=(0, 1, 0), right=(1, 0, 0), left=(-1, 0, 0))\n"
        "        ups = dict(iso=(0, 0, 1), top=(0, 1, 0), bottom=(0, -1, 0), front=(0, 0, 1),\n"
        "                   back=(0, 0, 1), right=(0, 0, 1), left=(0, 0, 1))\n"
        "        e, u = eyes[name], ups[name]\n"
        "        cam.target = adsk.core.Point3D.create(0, 0, 0)\n"
        "        cam.eye = adsk.core.Point3D.create(e[0] * 10, e[1] * 10, e[2] * 10)\n"
        "        cam.upVector = adsk.core.Vector3D.create(*u)\n"
        "        vp.camera = cam\n"
        "        return vp.camera, ('fixed Z-up preset - the ViewCube orientation '\n"
        "                           'failed: %s' % str(_oe)[:60])\n"
        "_design_up = []\n"
        "def _up():\n"
        "    # the design's own up axis = the camera's up in Fusion's front view\n"
        "    if not _design_up:\n"
        "        cam, _how = _orient('front')\n"
        "        _design_up.append(cam.upVector)\n"
        "    return _design_up[0]\n"
        "_changed = False\n"
        "try:\n"
        "    _set_type(adsk.core.CameraTypes.OrthographicCameraType if ORTHO\n"
        "              else adsk.core.CameraTypes.PerspectiveCameraType)\n"
        "    for b, v in _vis0:\n"
        "        want = (b.name in SHOW) if SHOW else v\n"
        "        if b.name in HIDE:\n"
        "            want = False\n"
        "        if b.isLightBulbOn != want:\n"
        "            b.isLightBulbOn = want\n"
        "            _changed = True\n"
        "    # the first capture after a camera or visibility change can come out\n"
        "    # stale - take a small throwaway one first (seen live)\n"
        "    vp.saveAsImageFile(WARMUP, 160, 120)\n"
        "    for s in SHOTS:\n"
        "        if 'orientation' in s:\n"
        "            cam, how = _orient(s['orientation'])\n"
        "        else:\n"
        "            up = adsk.core.Vector3D.create(*s['up']) if s.get('up') else _up()\n"
        "            cam = vp.camera\n"
        "            cam.target = adsk.core.Point3D.create(*s['target'])\n"
        "            cam.eye = adsk.core.Point3D.create(*s['eye'])\n"
        "            cam.upVector = up\n"
        "            how = 'explicit eye/target'\n"
        "        cam.isSmoothTransition = False\n"
        "        extent = s.get('extent')\n"
        "        if s.get('zoom'):\n"
        "            cx, cy, cz, rad = s['zoom']\n"
        "            d = cam.target.vectorTo(cam.eye)\n"
        "            d.normalize()\n"
        "            dist = max(rad * 4.0, 0.1)\n"
        "            cam.target = adsk.core.Point3D.create(cx, cy, cz)\n"
        "            cam.eye = adsk.core.Point3D.create(cx + d.x * dist, cy + d.y * dist, cz + d.z * dist)\n"
        "            # the whole radius has to fit across the SHORTER side\n"
        "            extent = rad * 2.2 * max(1.0, W / float(H))\n"
        "        if extent:\n"
        "            tall = extent * H / float(W)\n"
        "            if ORTHO:\n"
        "                cam.setExtents(extent, tall)\n"
        "            else:\n"
        "                # a perspective camera has no extents: what it shows\n"
        "                # follows from how far away the eye is\n"
        "                d = cam.target.vectorTo(cam.eye)\n"
        "                d.normalize()\n"
        "                dist = tall / 2.0 / math.tan(cam.perspectiveAngle / 2.0)\n"
        "                t = cam.target\n"
        "                cam.eye = adsk.core.Point3D.create(t.x + d.x * dist, t.y + d.y * dist, t.z + d.z * dist)\n"
        "        if not extent:\n"
        "            # not vp.fit(): it animates for 0.55 s to reach the same view\n"
        "            cam.isFitView = True\n"
        "        vp.camera = cam\n"
        "        adsk.doEvents()\n"
        "        vp.refresh()\n"
        "        adsk.doEvents()\n"
        "        ok = vp.saveAsImageFile(s['path'], W, H)\n"
        "        c = vp.camera\n"
        "        d = c.eye.vectorTo(c.target)\n"
        "        d.normalize()\n"
        "        print('%s: %s | looking along (%.2f, %.2f, %.2f), up (%.2f, %.2f, %.2f) | %s'\n"
        "              % (s['label'], 'screenshot ok' if ok else 'screenshot FAILED', d.x, d.y,\n"
        "                 d.z, c.upVector.x, c.upVector.y, c.upVector.z, how))\n"
        "finally:\n"
        "    for b, v in _vis0:\n"
        "        try:\n"
        "            if b.isLightBulbOn != v:\n"
        "                b.isLightBulbOn = v\n"
        "        except Exception:\n"
        "            pass\n"
        "    if RESTORE_CAMERA:\n"
        "        _set_type(_cam0.cameraType)\n"
        "        vp.camera = _cam0\n"
        "    if _changed:\n"
        "        print('note: bodies were shown/hidden for the shots and then restored; '\n"
        "              'Fusion still marks the document modified')\n"
    )


def _names(csv: str) -> list:
    return [n.strip() for n in (csv or "").split(",") if n.strip()]


def _run_capture(shots, width, height, projection, show, hide, restore_camera):
    """Run a capture program; return (output text, [(label, png bytes or None)])."""
    fd, warm = tempfile.mkstemp(prefix="fusion_view_", suffix=".png")
    os.close(fd)
    paths = []
    for s in shots:
        fd, p = tempfile.mkstemp(prefix="fusion_view_", suffix=".png")
        os.close(fd)
        s["path"] = p
        paths.append(p)
    try:
        out = _send(_capture_program(shots, width, height, projection, show, hide,
                                     restore_camera, warm), compact=False)
        images = []
        for s in shots:
            data = None
            if os.path.exists(s["path"]) and os.path.getsize(s["path"]) > 0:
                with open(s["path"], "rb") as f:
                    data = f.read()
            images.append((s["label"], data))
        return out, images
    finally:
        for p in paths + [warm]:
            try:
                os.remove(p)
            except OSError:
                pass


def _shot_from_spec(spec: dict, i: int) -> dict:
    """Validate one capture_views entry (mm) and convert it to cm."""
    label = str(spec.get("label") or "view %d" % (i + 1))
    shot = {"label": label}
    if "orientation" in spec:
        o = spec["orientation"]
        if o not in ORIENTATIONS:
            raise ValueError("{}: unknown orientation {!r} (valid: {})".format(
                label, o, ", ".join(ORIENTATIONS)))
        shot["orientation"] = o
    elif "eye" in spec and "target" in spec:
        shot["eye"] = tuple(float(v) / 10.0 for v in spec["eye"])
        shot["target"] = tuple(float(v) / 10.0 for v in spec["target"])
        if any(len(shot[k]) != 3 for k in ("eye", "target")):
            raise ValueError("{}: eye and target need 3 numbers each".format(label))
        if shot["eye"] == shot["target"]:
            raise ValueError("{}: eye and target are the same point".format(label))
        if spec.get("up"):
            shot["up"] = tuple(float(v) for v in spec["up"])
    else:
        raise ValueError("{}: give an 'orientation', or 'eye' and 'target'".format(label))
    if spec.get("extent_mm"):
        shot["extent"] = float(spec["extent_mm"]) / 10.0
    return shot


@mcp.tool()
def view_model(orientation: str = "iso",
               zoom_x_mm: float = None, zoom_y_mm: float = None,
               zoom_z_mm: float = None, zoom_radius_mm: float = None,
               width: int = 800, height: int = 600, projection: str = "perspective",
               show: str = "", hide: str = "") -> Image:
    """Orient the camera, fit, screenshot the viewport, and RETURN the image.

    orientation: iso / top / bottom / front / back / left / right - Fusion's
    own ViewCube views, so they follow the design's up axis (Y-up or Z-up).
    The output says which direction the camera looked. Unknown -> ERROR.

    ZOOM: pass zoom_x_mm/zoom_y_mm/zoom_z_mm plus zoom_radius_mm to frame a
    small detail instead of fitting the whole model.

    projection: 'perspective' (default) or 'ortho' (true side views, no
    foreshortening). show / hide: comma-separated body names - show isolates
    those bodies, hide hides them; visibility is restored afterwards (Fusion
    still marks the document modified). For several views in one call, use
    capture_views.

    COST: an image costs roughly (width*height)/750 tokens - 800x600 is ~640.
    Raise it only to judge a fine detail; 640x480 (~410) for a quick look.
    """
    if orientation not in ORIENTATIONS:
        raise RuntimeError("unknown orientation {!r}. Valid: {}".format(
            orientation, ", ".join(ORIENTATIONS)))
    if projection not in ("perspective", "ortho"):
        raise RuntimeError("projection must be 'perspective' or 'ortho'")
    shot = {"orientation": orientation, "label": orientation}
    zoom = (zoom_x_mm, zoom_y_mm, zoom_z_mm, zoom_radius_mm)
    if any(v is not None for v in zoom):
        if None in zoom or zoom_radius_mm <= 0:
            # used to be dropped silently, returning the fitted view instead
            raise RuntimeError("zoom needs all of zoom_x_mm, zoom_y_mm, zoom_z_mm "
                               "and a zoom_radius_mm > 0")
        shot["zoom"] = (zoom_x_mm / 10.0, zoom_y_mm / 10.0, zoom_z_mm / 10.0,
                        zoom_radius_mm / 10.0)
    out, images = _run_capture([shot], max(320, int(width)), max(240, int(height)),
                               projection, _names(show), _names(hide),
                               restore_camera=False)
    data = images[0][1]
    if "screenshot ok" not in out or not data:
        raise RuntimeError("view_model failed: " + out)
    return Image(data=data, format="png")


@mcp.tool(**_LIST_TOOL)
def capture_views(views_json: str, width: int = 800, height: int = 600,
                  projection: str = "ortho", show: str = "", hide: str = "") -> list:
    """Several screenshots in ONE call - e.g. side, close-up, underside - each
    returned as an image, then the camera is put back as it was.

    views_json: JSON list; each entry is either
      {"orientation": "front"}                  (Fusion ViewCube view, fitted)
      {"eye": [x,y,z], "target": [x,y,z]}       (mm; "up": [x,y,z] optional -
                                                 defaults to the design's up axis)
    plus optional "extent_mm" (visible width at the target; omit to fit the
    model; in perspective the eye moves along its line of sight to give it) and
    "label". Example: '[{"orientation":"front","label":"side"},
    {"eye":[80,40,200],"target":[80,40,0],"extent_mm":60,"label":"arm"}]'

    projection: 'ortho' (default - measurable side views) or 'perspective'.
    show / hide: comma-separated body names, applied to every view and
    restored afterwards (Fusion still marks the document modified).
    COST: each image ~ (width*height)/750 tokens."""
    try:
        specs = _json.loads(views_json)
        if not isinstance(specs, list) or not specs:
            return "ERROR: views_json must be a non-empty JSON list"
        shots = [_shot_from_spec(sp, i) for i, sp in enumerate(specs)]
    except (ValueError, TypeError, AttributeError) as e:
        return "ERROR: {}".format(e)
    if projection not in ("perspective", "ortho"):
        return "ERROR: projection must be 'perspective' or 'ortho'"
    out, images = _run_capture(shots, max(320, int(width)), max(240, int(height)),
                               projection, _names(show), _names(hide),
                               restore_camera=True)
    result = [out]
    for label, data in images:
        if data:
            result.append(Image(data=data, format="png"))
        else:
            result.append("({}: no image was produced)".format(label))
    return result


@mcp.tool()
def set_view(orientation: str = "iso") -> str:
    """Orient the camera without returning an image (iso/top/bottom/front/back/
    right/left - Fusion ViewCube views, following the design's up axis), then
    fit. Unknown orientations are reported as an ERROR."""
    if orientation not in ORIENTATIONS:
        return "ERROR: unknown orientation {!r}. Valid: {}".format(
            orientation, ", ".join(ORIENTATIONS))
    code = ("_o = {!r}\n".format(orientation) +
        "vp = app.activeViewport\n"
        "cam = vp.camera\n"
        "cam.isSmoothTransition = False\n"
        "_VC = dict(iso='IsoTopRightViewOrientation', top='TopViewOrientation',\n"
        "           bottom='BottomViewOrientation', front='FrontViewOrientation',\n"
        "           back='BackViewOrientation', left='LeftViewOrientation',\n"
        "           right='RightViewOrientation')\n"
        "cam.viewOrientation = getattr(adsk.core.ViewOrientations, _VC[_o])\n"
        "cam.isFitView = True     # fit, and turn now, not an event cycle later\n"
        "vp.camera = cam\n"
        "c = vp.camera\n"
        "d = c.eye.vectorTo(c.target)\n"
        "d.normalize()\n"
        "print('view set to %s | looking along (%.2f, %.2f, %.2f)' % (_o, d.x, d.y, d.z))\n"
    )
    return _send(code)


@mcp.tool()
def create_component(name: str) -> str:
    """Create a new empty component placed as an occurrence at the assembly
    origin. Returns its fullPathName. One component per distinct part.
    Needs an Assembly design: Fusion refuses a second component in a Part
    design ("add this Part to an Assembly"). new_document(assembly=True) starts one."""
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "m = adsk.core.Matrix3D.create()\n"
        "occ = root.occurrences.addNewComponent(m)\n"
        "occ.component.name = {n!r}\n"
        "print('created component occurrence: ' + occ.fullPathName)\n"
    ).format(n=name)
    return _send(code)


@mcp.tool()
def list_components() -> str:
    """List all occurrences with component name, origin position (mm) and
    grounding: grounded / grounded to parent / free. Only a free part can be
    moved by a joint."""
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "lines = []\n"
        "for occ in root.allOccurrences:\n"
        "    t = occ.transform2.translation\n"
        "    if occ.isGrounded:\n"
        "        _g = 'grounded'\n"
        "    elif getattr(occ, 'isGroundToParent', False):\n"
        "        _g = 'grounded to parent'\n"
        "    else:\n"
        "        _g = 'free'\n"
        "    lines.append(occ.fullPathName + '  [' + occ.component.name + ']  pos=(' +\n"
        "        '{:.1f},{:.1f},{:.1f}'.format(t.x*10,t.y*10,t.z*10) + ')mm  ' + _g)\n"
        "print('\\n'.join(lines) if lines else 'no components (geometry is in root)')\n"
    )
    return _send(code, compact=False)


@mcp.tool()
def box_in_component(component_name: str, length_mm: float, width_mm: float,
                     height_mm: float, ox_mm: float = 0, oy_mm: float = 0,
                     oz_mm: float = 0) -> str:
    """Create a box INSIDE a named component. This is how an assembly part gets its
    geometry. ox/oy/oz_mm: its front, left, bottom corner, in the component's own
    coordinates; from there length runs to the right, width to the back and height
    up, as the ViewCube shows them (X, Y and Z in a Z-up design).
    component_name: the component, or any occurrence of it ('Screw:3')."""
    if not component_name:
        return "ERROR: component_name is required (use create_box for the root component)"
    code = "CN = {!r}\nL, W, H = {!r}, {!r}, {!r}\nCORNER = {!r}\n".format(
        component_name, length_mm / 10.0, width_mm / 10.0, height_mm / 10.0,
        (ox_mm / 10.0, oy_mm / 10.0, oz_mm / 10.0)) + _UP_AXIS + (
        "design = _require_design()\n"
        "comp = find_component(CN)   # raises, listing what exists\n"
        "_f = _mcp_plan()\n"
        "sk = comp.sketches.add(_mcp_plane(comp, _f[2]))\n"
        "def _at(a, b):\n"
        "    return sk.modelToSketchSpace(adsk.core.Point3D.create(\n"
        "        *[c + d for c, d in zip(CORNER, _mcp_xyz(_f, (a, b, 0)))]))\n"
        "sk.sketchCurves.sketchLines.addTwoPointRectangle(_at(0, 0), _at(L, W))\n"
        "feat = comp.features.extrudeFeatures.addSimple(\n"
        "    sk.profiles.item(0), adsk.core.ValueInput.createByReal(H * sum(_f[2])),\n"
        "    adsk.fusion.FeatureOperations.NewBodyFeatureOperation)\n"
        "_new = feat.bodies.item(0)\n"
        "print('added box to %s: %s | %s' % (CN, _new.name, _mcp_spans(_new)))\n"
        "_mcp_told(_f)\n"
    )
    return _send(code)


@mcp.tool()
def move_component(component_name: str, x_mm: float, y_mm: float, z_mm: float) -> str:
    """Set an occurrence's position (origin translated to x,y,z in mm), keeping
    its rotation. component_name: an occurrence name ('Screw:3') to pick one
    copy, or a component name used by exactly one occurrence - an ambiguous
    name is an ERROR listing the occurrence names. Position parts BEFORE
    jointing; joints override transforms afterward. Fusion pins the first
    component of a design to its parent; it is released first, and the new
    position is read back."""
    x, y, z = x_mm / 10.0, y_mm / 10.0, z_mm / 10.0
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "# an occurrence name ('Screw:3') picks one copy; a bare component\n"
        "# name is accepted only if exactly one occurrence uses it\n"
        "target = find_occurrence({cn!r})\n"
        "if target is not None:\n"
        "    # Change ONLY the translation. Building a fresh identity matrix\n"
        "    # silently dropped any rotation the occurrence had.\n"
        "    # transform2: Fusion retired `transform` for returning wrong results.\n"
        "    # A pinned occurrence ignores its new position without a word: this\n"
        "    # tool said 'moved' while the part stayed at 0,0,0 (seen live).\n"
        "    pinned = getattr(target, 'isGroundToParent', False)\n"
        "    if pinned:\n"
        "        target.isGroundToParent = False\n"
        "    m = target.transform2\n"
        "    m.translation = adsk.core.Vector3D.create({x}, {y}, {z})\n"
        "    target.transform2 = m\n"
        "    try:\n"
        "        if design.snapshots.hasPendingSnapshot:\n"
        "            design.snapshots.add()\n"
        "    except Exception:\n"
        "        pass\n"
        "    now = [v * 10 for v in target.transform2.translation.asArray()]\n"
        "    if max(abs(a - b) for a, b in zip(now, ({xm}, {ym}, {zm}))) > 1e-4:\n"
        "        print('*** NOT APPLIED: %s is at (%g, %g, %g) mm - is it held by a joint? ***'\n"
        "              % ((target.name,) + tuple(now)))\n"
        "    else:\n"
        "        print('moved ' + str({cn!r}) + ' to ({xm},{ym},{zm})mm')\n"
        "        if pinned:\n"
        "            print('NOTE: it was pinned to its parent, as Fusion does with the first '\n"
        "                  'component, and is now free; ground_component holds it where it is')\n"
    ).format(cn=component_name, x=x, y=y, z=z, xm=x_mm, ym=y_mm, zm=z_mm)
    return _send(code)


@mcp.tool()
def copy_component(component_name: str, count: int, dx_mm: float = 0,
                   dy_mm: float = 0, dz_mm: float = 0) -> str:
    """Place `count` additional occurrences of an existing component in a linear
    pattern, each offset (dx,dy,dz) mm from the previous, with the source's
    rotation. Reuses one definition (edit once, all update) - ideal for
    repeated hardware. The copies are occurrences named like 'Screw:2',
    'Screw:3' (see list_components); pass those names to move_component,
    ground_component and the joint tools to address one copy. Once copied, the
    bare component name is ambiguous there, so pass an occurrence name here
    too if you copy again."""
    dx, dy, dz = dx_mm / 10.0, dy_mm / 10.0, dz_mm / 10.0
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "src = find_occurrence({cn!r})   # the copy to pattern from\n"
        "if src is not None:\n"
        "    base = src.transform2.translation\n"
        "    made = 0\n"
        "    for i in range(1, {cnt}+1):\n"
        "        m = src.transform2   # copies keep the source's rotation\n"
        "        m.translation = adsk.core.Vector3D.create(base.x+{dx}*i, base.y+{dy}*i, base.z+{dz}*i)\n"
        "        root.occurrences.addExistingComponent(src.component, m)\n"
        "        made += 1\n"
        "    print('placed ' + str(made) + ' more occurrences of ' + str({cn!r}))\n"
    ).format(cn=component_name, cnt=count, dx=dx, dy=dy, dz=dz)
    return _send(code)


@mcp.tool()
def ground_component(component_name: str, grounded: bool = True) -> str:
    """Ground (lock in space) or unground an occurrence. An assembly needs
    exactly one grounded base so other parts joint relative to it. Ground base
    first. Accepts an occurrence name ('Base:1') or an unambiguous component
    name. Ungrounding also clears Fusion's separate 'ground to parent' flag,
    which otherwise keeps the part fixed. Reads both flags back and prints
    CONFIRMED only if the part really is in the requested state."""
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "# an occurrence name ('Screw:3') picks one copy; a bare component\n"
        "# name is accepted only if exactly one occurrence uses it\n"
        "target = find_occurrence({cn!r})\n"
        "want = {g}\n"
        "target.isGrounded = want\n"
        "# Fusion also has a separate 'ground to parent' flag. A part can carry\n"
        "# it with isGrounded False and still be fixed: this tool used to clear\n"
        "# isGrounded only and print grounded=False (observed live).\n"
        "if not want and hasattr(target, 'isGroundToParent'):\n"
        "    target.isGroundToParent = False\n"
        "g = target.isGrounded\n"
        "gp = getattr(target, 'isGroundToParent', False)\n"
        "fixed = bool(g or gp)\n"
        "if fixed == want:\n"
        "    print('CONFIRMED: %s is %s (isGrounded=%s, isGroundToParent=%s)'\n"
        "          % (target.name, 'grounded' if fixed else 'free to move', g, gp))\n"
        "else:\n"
        "    print('*** NOT APPLIED: asked for grounded=%s, but %s reads '\n"
        "          'isGrounded=%s, isGroundToParent=%s. ***' % (want, target.name, g, gp))\n"
    ).format(cn=component_name, g=grounded)
    return _send(code)


# ==========================================================================
# JOINTS
# ==========================================================================
_JOINT_AXES = {"x": "XAxisJointDirection", "y": "YAxisJointDirection",
               "z": "ZAxisJointDirection"}


def _joint_args_error(motion: str, axis: str) -> str:
    """'' if valid. Unknown values used to be replaced silently - 'slider'
    built a RIGID joint and still printed 'CONFIRMED: slider joint created'."""
    if motion not in ("rigid", "revolute"):
        return ("ERROR: motion must be 'rigid' or 'revolute' (got {!r}). Other "
                "joint types need run_fusion_code.".format(motion))
    if axis not in _JOINT_AXES:
        return "ERROR: axis must be 'x', 'y' or 'z' (got {!r})".format(axis)
    return ""


@mcp.tool()
def rigid_joint(component_a: str, component_b: str) -> str:
    """Create a RIGID joint between two components' origin points. Fusion moves
    component_a onto component_b - pass the grounded base as component_b.
    CONFIRMED only when the joint solves and its points coincide."""
    code = _joint_code(component_a, component_b, "rigid", "z",
                       use_origin=True, ax=0, ay=0, az=0, bx=0, by=0, bz=0)
    return _send(code)


@mcp.tool()
def revolute_joint(component_a: str, component_b: str, axis: str = "z") -> str:
    """Create a REVOLUTE joint (one rotational DOF) about axis (x/y/z) at the
    components' origins. For hinges, lids, swinging arms. Fusion moves
    component_a onto component_b - pass the grounded base as component_b."""
    err = _joint_args_error("revolute", axis)
    if err:
        return err
    code = _joint_code(component_a, component_b, "revolute", axis,
                       use_origin=True, ax=0, ay=0, az=0, bx=0, by=0, bz=0)
    return _send(code)


@mcp.tool()
def joint_at_point(component_a: str, ax_mm: float, ay_mm: float, az_mm: float,
                   component_b: str, bx_mm: float, by_mm: float, bz_mm: float,
                   motion: str = "rigid", axis: str = "z") -> str:
    """Joint two components at explicit LOCAL points (each component's own
    coordinate space, mm) rather than their origins. Creates a hidden sketch
    point (sketch 'mcp_joint_point') in each component, then joins. motion:
    'rigid' or 'revolute'; axis for revolute. Fusion moves component_a onto
    component_b - pass the grounded base as component_b. Needs an Assembly
    design - a Part design can hold only one component."""
    err = _joint_args_error(motion, axis)
    if err:
        return err
    code = _joint_code(component_a, component_b, motion, axis, use_origin=False,
                       ax=ax_mm / 10.0, ay=ay_mm / 10.0, az=az_mm / 10.0,
                       bx=bx_mm / 10.0, by=by_mm / 10.0, bz=bz_mm / 10.0)
    return _send(code)


@mcp.tool()
def list_joints() -> str:
    """List all joints with their motion type - including as-built joints and
    those inside sub-components."""
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "types = {0:'rigid',1:'revolute',2:'slider',3:'cylindrical',4:'pin-slot',5:'planar',6:'ball'}\n"
        "lines = []\n"
        "for kind, js in (('', root.allJoints), (' (as-built)', root.allAsBuiltJoints)):\n"
        "    for j in js:\n"
        "        try:\n"
        "            jt = types.get(j.jointMotion.jointType, '?')\n"
        "        except Exception:\n"
        "            jt = '?'\n"
        "        lines.append(j.name + ': ' + jt + kind)\n"
        "print('\\n'.join(lines) if lines else 'no joints')\n"
    )
    return _send(code, compact=False)


def _joint_code(ca, cb, motion, axis, use_origin, ax, ay, az, bx, by, bz):
    """Shared joint builder. Not a tool (no decorator) - internal helper.

    Fusion moves component_a onto component_b (verified live: "First
    component to move is grounded, it can not move"). So:
    - an explicitly grounded component_a is refused - it cannot move;
    - a component_a that is only 'grounded to parent' (a separate Fusion flag,
      observed live on a part whose isGrounded was False) is freed, and the
      output says so - otherwise the joint is created but can never solve;
    - CONFIRMED requires the joint to be healthy AND its two points to
      coincide in world space. A joint count going up is not enough: Fusion
      adds an unsolvable joint and only flags its health."""
    axdir = _JOINT_AXES[axis]   # validated by the calling tool
    if use_origin:
        geo_setup = (
            "_pa_local = (0.0, 0.0, 0.0)\n"
            "_pb_local = (0.0, 0.0, 0.0)\n"
            "ga = adsk.fusion.JointGeometry.createByPoint(\n"
            "    a.component.originConstructionPoint.createForAssemblyContext(a))\n"
            "gb = adsk.fusion.JointGeometry.createByPoint(\n"
            "    b.component.originConstructionPoint.createForAssemblyContext(b))\n"
        )
    else:
        geo_setup = (
            "# A construction point built from a raw coordinate raises\n"
            "# 'Environment is not supported' in parametric designs (verified\n"
            "# live). A sketch point works, and JointGeometry takes it directly.\n"
            "def addpt(comp, x, y, z):\n"
            "    sk = comp.sketches.add(comp.xYConstructionPlane)\n"
            "    sk.name = 'mcp_joint_point'\n"
            "    _helpers.append(sk)\n"
            "    sp = sk.sketchPoints.add(adsk.core.Point3D.create(x, y, z))\n"
            "    sk.isVisible = False\n"
            "    return sp\n"
            "_pa_local = ({ax}, {ay}, {az})\n"
            "_pb_local = ({bx}, {by}, {bz})\n"
            "pa = addpt(a.component, *_pa_local)\n"
            "pb = addpt(b.component, *_pb_local)\n"
            "ga = adsk.fusion.JointGeometry.createByPoint(pa.createForAssemblyContext(a))\n"
            "gb = adsk.fusion.JointGeometry.createByPoint(pb.createForAssemblyContext(b))\n"
        ).format(ax=ax, ay=ay, az=az, bx=bx, by=by, bz=bz)

    motion_setup = (
        "ji.setAsRevoluteJointMotion(adsk.fusion.JointDirections.{ad})\n".format(ad=axdir)
        if motion == "revolute" else
        "ji.setAsRigidJointMotion()\n"
    )

    return (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "# occurrence names ('Screw:3') or unambiguous component names; a miss\n"
        "# or an ambiguous name raises with the list of valid names\n"
        "a = find_occurrence({ca!r})\n"
        "b = find_occurrence({cb!r})\n"
        "if a.isGrounded:\n"
        "    raise RuntimeError(\n"
        "        '%s is grounded, so it cannot move - and a joint moves component_a '\n"
        "        'onto component_b. Pass the grounded base as component_b, or '\n"
        "        'unground this part first.' % a.name)\n"
        "if getattr(a, 'isGroundToParent', False):\n"
        "    a.isGroundToParent = False\n"
        "    print('note: %s was grounded to its parent; freed it so the joint can '\n"
        "          'move it' % a.name)\n"
        "_helpers = []\n"
        "_jbefore = root.joints.count\n"
        "try:\n"
        + textwrap.indent(
            geo_setup
            + "ji = root.joints.createInput(ga, gb)\n"
            + motion_setup
            + "j = root.joints.add(ji)\n", "    ") +
        "except Exception:\n"
        "    for _s in _helpers:        # leave no helper sketches behind\n"
        "        try:\n"
        "            _s.deleteMe()\n"
        "        except Exception:\n"
        "            pass\n"
        "    raise\n"
        "def _world(occ, p):\n"
        "    q = adsk.core.Point3D.create(*p)\n"
        "    q.transformBy(occ.transform2)\n"
        "    return q\n"
        "_gap = _world(a, _pa_local).distanceTo(_world(b, _pb_local)) * 10.0\n"
        "if root.joints.count <= _jbefore:\n"
        "    print('*** JOINT NOT CREATED: add() returned without error but the '\n"
        "          'joint count did not change (%d). Do NOT report these parts as '\n"
        "          'jointed. ***' % _jbefore)\n"
        "elif j.healthState != 0:\n"
        "    _msg = (getattr(j, 'errorOrWarningMessage', '') or '').split('\\n')[0]\n"
        "    print('*** JOINT CREATED BUT NOT SOLVED (health %s): %s Do NOT report '\n"
        "          'these parts as jointed. ***' % (j.healthState, _msg))\n"
        "elif _gap > 1e-3:\n"
        "    print('*** JOINT UNCONFIRMED: %s reports healthy, but its two points are '\n"
        "          '%.4f mm apart. ***' % (j.name, _gap))\n"
        "else:\n"
        "    print('CONFIRMED: {motion} joint %s solved - %s <-> %s, joint points '\n"
        "          'coincide (%.4f mm)' % (j.name, a.name, b.name, _gap))\n"
    ).format(ca=ca, cb=cb, motion=motion)


# ==========================================================================
# EXPORT
# ==========================================================================
def _export_verify(kind: str, indent: int = 0, read_back: bool = False) -> str:
    """Generated-code tail shared by the export tools; expects _os, _p, _m0 and
    _ok to be set. CONFIRMED needs the call to succeed AND the file to have
    been written by THIS call: a file left at the same path by an earlier
    export used to pass the size check even when this export failed.

    read_back: the tool wrote the file itself and _ok says that it was read back
    complete. That proves more than the time stamp, which stays the same when two
    exports fall into one tick of the clock (2 s on a USB stick)."""
    lines = [
        "_sz = _os.path.getsize(_p) if _os.path.exists(_p) else -1",
        "_m0, _fresh = None, _ok",
    ] if read_back else [
        "_sz = _os.path.getsize(_p) if _os.path.exists(_p) else -1",
        "_m1 = _os.stat(_p).st_mtime_ns if _os.path.exists(_p) else None",
        "_fresh = _m1 is not None and _m1 != _m0",
    ]
    lines += [
        "if _ok and _sz > 0 and _fresh:",
        "    print('CONFIRMED: exported " + kind + " to %s (%d bytes)' % (_p, _sz))",
        "else:",
        "    if _m0 is not None and not _fresh:",
        "        _state = 'NOT rewritten - what is there is from an earlier export'",
        "    elif _sz >= 0:",
        "        _state = '%d bytes' % _sz",
        "    else:",
        "        _state = 'does not exist'",
        "    print('*** EXPORT FAILED: the call returned %s; file %s. Do NOT report '",
        "          'this as exported. Check the folder exists and is writable. ***'",
        "          % (_ok, _state))",
    ]
    pad = " " * indent
    return "".join(pad + ln + "\n" for ln in lines)


_EXPORT_HEAD = (
    "import os as _os\n"
    "_p = {fp!r}\n"
    "_m0 = _os.stat(_p).st_mtime_ns if _os.path.exists(_p) else None\n"
)


@mcp.tool()
def export_step(filepath: str) -> str:
    """Export the active design to a STEP file at an absolute path (.step).
    It keeps the model's own axes: other CAD programs show a Y-up design lying down.
    CONFIRMED only if the export succeeded AND wrote the file."""
    code = (_EXPORT_HEAD + (
        "design = _require_design()\n"
        "em = design.exportManager\n"
        "opts = em.createSTEPExportOptions(_p)\n"
        "_ok = em.execute(opts)\n"
    )).format(fp=filepath) + _export_verify("STEP")
    return _send(code)


# Shared by export_stl and export_3mf, which write their files themselves from
# Fusion's own triangles. Fusion's exporter cannot be trusted with single bodies
# (measured, build 2707.1.38). It returned True every time, while it
#   - wrote the same STL for every quality and tolerance setting,
#   - put a visible mesh body into the file of the solid that was asked for,
#   - wrote no file for a mesh body, and an empty or no file for a hidden solid.
# The mesh calculator keeps to its tolerance and needs nothing to be visible.
_MESH_EXPORT_HEAD = _UP_AXIS + (
    "import os as _os\n"
    "import struct as _struct\n"
    "import zipfile as _zipfile\n"
    "_ok = False\n"
    "design = _require_design()\n"
    "def _body_called(name):\n"
    "    every = [b for c in design.allComponents for b in list(c.bRepBodies) + list(c.meshBodies)]\n"
    "    hit = [b for b in every if b.name == name]\n"
    "    if not hit:\n"
    "        raise RuntimeError('no body named %r. Bodies: %s'\n"
    "                           % (name, ', '.join(sorted(set(b.name for b in every)))))\n"
    "    if len(hit) > 1:\n"
    "        print('NOTE: %d bodies are named %r - exporting the one in %s'\n"
    "              % (len(hit), name, hit[0].parentComponent.name))\n"
    "    return hit[0]\n"
    "def _is_mesh(b):\n"
    "    return adsk.fusion.MeshBody.cast(b) is not None\n"
    "def _facets(b):\n"
    "    # -> points in mm, each once, and triangles as three point numbers\n"
    "    if _is_mesh(b):\n"
    "        m = b.mesh\n"
    "        k = list(m.triangleNodeIndices)\n"
    "        tri = list(zip(k[0::3], k[1::3], k[2::3]))\n"
    "        if m.quadCount:\n"
    "            k = list(m.quadNodeIndices)\n"
    "            for q in zip(k[0::4], k[1::4], k[2::4], k[3::4]):\n"
    "                tri += [(q[0], q[1], q[2]), (q[0], q[2], q[3])]\n"
    "        if m.polygonCount:\n"
    "            k, at = list(m.polygonNodeIndices), 0\n"
    "            for n in m.nodeCountPerPolygon:\n"
    "                tri += [(k[at], k[at + j], k[at + j + 1]) for j in range(1, n - 1)]\n"
    "                at += n\n"
    "    else:\n"
    "        calc = b.meshManager.createMeshCalculator()\n"
    "        calc.surfaceTolerance = TOL / 10.0\n"
    "        calc.maxNormalDeviation = ANGLE    # in DEGREES, whatever the API docs say\n"
    "        m = calc.calculate()\n"
    "        if m is None:\n"
    "            raise RuntimeError('Fusion could not mesh %r' % b.name)\n"
    "        k = list(m.nodeIndices)\n"
    "        tri = list(zip(k[0::3], k[1::3], k[2::3]))\n"
    "    c = [round(v * 10.0, 6) + 0.0 for v in m.nodeCoordinatesAsDouble]\n"
    "    # faces of a solid each bring their own copy of the points they share\n"
    "    number, same = {}, []\n"
    "    for q in zip(c[0::3], c[1::3], c[2::3]):\n"
    "        same.append(number.setdefault(q, len(number)))\n"
    "    tri = [(same[i], same[j], same[l]) for i, j, l in tri]\n"
    "    return list(number), [f for f in tri if f[0] != f[1] and f[1] != f[2] and f[2] != f[0]]\n"
    "# slicers and printers have Z up: write the parts standing, with `UP` or the\n"
    "# design's own up axis as Z\n"
    "_f = _mcp_plan(UP)\n"
    "def _stood(pts):\n"
    "    if _f[2] == (0, 0, 1):\n"
    "        return pts\n"
    "    (i, a), (j, b), (k, c) = [(_mcp_axis(v), sum(v)) for v in _f]\n"
    "    return [(p[i] * a + 0.0, p[j] * b + 0.0, p[k] * c + 0.0) for p in pts]\n"
    "def _tell_up():\n"
    "    if _f[2] != (0, 0, 1):\n"
    "        print('standing: %s%s is Z (up) in the file. up=\"z\" keeps the model\\'s own axes.'\n"
    "              % (_mcp_letter(_f[2]).upper(), '' if UP else ', up in this design,'))\n"
    "def _holes(tri):\n"
    "    # edges without exactly one neighbour running the other way\n"
    "    if len(tri) > 600000:\n"
    "        return None             # seconds of work; Fusion waits meanwhile\n"
    "    seen = {}\n"
    "    for i, j, l in tri:\n"
    "        for e in ((i, j), (j, l), (l, i)):\n"
    "            seen[e] = seen.get(e, 0) + 1\n"
    "    return sum(1 for (i, j), n in seen.items() if seen.get((j, i), 0) != n)\n"
    "def _tell(b, tri):\n"
    "    print('%s body %r: %d triangles' % ('mesh' if _is_mesh(b) else 'solid', b.name, len(tri)))\n"
    "    gaps = _holes(tri)\n"
    "    if gaps:\n"
    "        print('*** WARNING: %r is not watertight - %d open edge(s). A slicer may repair or '\n"
    "              'misread it. ***' % (b.name, gaps))\n"
    "def _count(path):\n"
    "    # triangles in the finished file\n"
    "    if path.lower().endswith('.3mf'):\n"
    "        with _zipfile.ZipFile(path) as z:\n"
    "            return z.read('3D/3dmodel.model').count(b'<triangle ')\n"
    "    with open(path, 'rb') as f:\n"
    "        head = f.read(84)\n"
    "        n = _struct.unpack('<I', head[80:84])[0] if len(head) == 84 else 0\n"
    "        if _os.path.getsize(path) == 84 + 50 * n:\n"
    "            return n\n"
    "        f.seek(0)\n"
    "        return sum(ln.startswith(b'facet') for ln in f)\n"
    "def _finish(want):\n"
    "    # read it back: 'exported' has to mean the triangles are in the file\n"
    "    got = _count(_p)\n"
    "    if got != want or not want:\n"
    "        print('the file holds %d triangles, expected %d' % (got, want))\n"
    "        return False\n"
    "    return True\n"
)
# quality: (largest gap to the true surface in mm, largest turn between facets)
_REFINEMENTS = {"low": (0.1, 30.0), "medium": (0.03, 15.0), "high": (0.01, 10.0)}


def _mesh_settings(filepath: str, ext: str, quality: str, tolerance_mm, up: str):
    """(error text, generated-code lines setting TOL, ANGLE and UP)"""
    if up and up not in UP_AXES:
        return "ERROR: up must be one of {}, or empty (got {!r})".format(", ".join(UP_AXES), up), ""
    if not filepath.lower().endswith(ext):
        return "ERROR: filepath must end in {} (got {!r})".format(ext, filepath), ""
    if quality not in _REFINEMENTS:
        return "ERROR: quality must be 'low', 'medium' or 'high' (got {!r})".format(quality), ""
    tol, angle = _REFINEMENTS[quality]
    if tolerance_mm is not None:
        if not 0.001 <= tolerance_mm <= 5:
            return "ERROR: tolerance_mm must be from 0.001 to 5 (got {!r})".format(tolerance_mm), ""
        tol, angle = float(tolerance_mm), 15.0
    return "", "TOL, ANGLE, UP = {!r}, {!r}, {!r}\n".format(tol, angle, up)


@mcp.tool()
def export_stl(filepath: str, body_index: int = 0, quality: str = "medium",
               body_name: str = "", binary: bool = True,
               tolerance_mm: float = None, up: str = "") -> str:
    """Export ONE body to STL for 3D printing, visible or not, from its component's
    own coordinates. body_name picks the body by name in any component - a solid
    or a mesh body - and is safer than body_index, which shifts as bodies come
    and go.

    quality: low / medium / high keep the flat facets within 0.1 / 0.03 / 0.01 mm
    of the true surface; tolerance_mm sets that distance yourself. A mesh body
    keeps its own triangles. binary=True writes binary STL (smaller). CONFIRMED
    only if this call wrote the file and every triangle is in it; warns when the
    body is not watertight. 3MF (export_3mf) also carries units and names.

    up: slicers have Z up, so the design's own up axis becomes Z in the file and the
    part stands there as it does on screen. Give the side to print upwards instead,
    e.g. '-z', if print_check says it prints better; 'z' keeps the model's own axes,
    which a file for import_mesh or a script should have."""
    bad, settings = _mesh_settings(filepath, ".stl", quality, tolerance_mm, up)
    if bad:
        return bad
    code = "_p = {!r}\nNAME = {!r}\nBI = {!r}\nBINARY = {!r}\n".format(
        filepath, body_name, body_index, bool(binary)) + settings + _MESH_EXPORT_HEAD + (
        "body = _body_called(NAME) if NAME else design.rootComponent.bRepBodies.item(BI)\n"
        "if body is None:\n"
        "    raise RuntimeError('the root component has no body %d' % BI)\n"
        "pts, tri = _facets(body)\n"
        "_tell(body, tri)\n"
        "_tell_up()\n"
        "pts = _stood(pts)\n"
        "def _normal(f):\n"
        "    (ax, ay, az), (bx, by, bz), (cx, cy, cz) = [pts[i] for i in f]\n"
        "    ux, uy, uz, vx, vy, vz = bx - ax, by - ay, bz - az, cx - ax, cy - ay, cz - az\n"
        "    n = (uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx)\n"
        "    s = (n[0] ** 2 + n[1] ** 2 + n[2] ** 2) ** 0.5 or 1.0\n"
        "    return (n[0] / s, n[1] / s, n[2] / s)\n"
        "if BINARY:\n"
        "    pack = _struct.Struct('<12fH').pack\n"
        "    with open(_p, 'wb') as f:\n"
        "        f.write(b'fusion-mcp'.ljust(80, b' ') + _struct.pack('<I', len(tri)))\n"
        "        f.write(b''.join(pack(*_normal(q), *pts[q[0]], *pts[q[1]], *pts[q[2]], 0)\n"
        "                         for q in tri))\n"
        "else:\n"
        "    with open(_p, 'w') as f:\n"
        "        f.write('solid mesh\\n')\n"
        "        for q in tri:\n"
        "            f.write('facet normal %g %g %g\\nouter loop\\n' % _normal(q))\n"
        "            f.write(''.join('vertex %.6f %.6f %.6f\\n' % pts[i] for i in q))\n"
        "            f.write('endloop\\nendfacet\\n')\n"
        "        f.write('endsolid mesh\\n')\n"
        "_ok = _finish(len(tri))\n"
    ) + _export_verify("STL", read_back=True)
    return _send(code)


@mcp.tool()
def export_3mf(filepath: str, body_name: str = "", quality: str = "high",
               tolerance_mm: float = None, up: str = "") -> str:
    """Export to 3MF for a slicer. Unlike STL it carries the units and the body
    names, and the file is much smaller. body_name exports one body from any
    component - solid or mesh, visible or not, from its component's own coordinates.
    Without it every VISIBLE body of the design goes into the file, each as an
    object of its own, where it stands in the design. Bodies that share a name get
    their component's in front.

    quality: low / medium / high keep the flat facets within 0.1 / 0.03 / 0.01 mm
    of the true surface; tolerance_mm sets that distance yourself. A mesh body
    keeps its own triangles. CONFIRMED only if this call wrote the file and every
    triangle is in it; warns when a body is not watertight.

    up: as in export_stl - by default the parts stand in the file as they do on
    screen; or name the side to print upwards; 'z' keeps the model's own axes."""
    bad, settings = _mesh_settings(filepath, ".3mf", quality, tolerance_mm, up)
    if bad:
        return bad
    code = "_p = {!r}\nNAME = {!r}\n".format(filepath, body_name) + settings + _MESH_EXPORT_HEAD + (
        "from xml.sax.saxutils import quoteattr as _quoted\n"
        "def _visible():\n"
        "    # (body, placement in the design or None for the root component, its component)\n"
        "    root = design.rootComponent\n"
        "    out = [(b, None, '') for b in list(root.bRepBodies) + list(root.meshBodies) if b.isVisible]\n"
        "    for occ in root.allOccurrences:\n"
        "        if occ.isVisible:\n"
        "            for b in list(occ.component.bRepBodies) + list(occ.component.meshBodies):\n"
        "                if b.createForAssemblyContext(occ).isVisible:\n"
        "                    out.append((b, occ.transform2.asArray(), occ.name))\n"
        "    return out\n"
        "def _placed(pts, m):\n"
        "    # m: 4x4, row by row, its shift in cm\n"
        "    return [tuple(m[r] * x + m[r + 1] * y + m[r + 2] * z + m[r + 3] * 10.0\n"
        "                  for r in (0, 4, 8)) for x, y, z in pts]\n"
        "every = [(_body_called(NAME), None, '')] if NAME else _visible()\n"
        "if not every:\n"
        "    raise RuntimeError('no body of the design is visible - nothing to export')\n"
        "parts, items, total = [], [], 0\n"
        "names = [b.name for b, _m, _c in every]\n"
        "for i, (body, m, comp) in enumerate(every, 1):\n"
        "    pts, tri = _facets(body)\n"
        "    _tell(body, tri)\n"
        "    if not tri:\n"
        "        continue\n"
        "    total += len(tri)\n"
        "    # every part starts as 'Body1': say which component a shared name is from\n"
        "    label = comp + ' ' + body.name if comp and names.count(body.name) > 1 else body.name\n"
        "    parts += ['<object id=\"%d\" type=\"model\" name=%s><mesh><vertices>\\n' % (i, _quoted(label)),\n"
        "              ''.join('<vertex x=\"%.6f\" y=\"%.6f\" z=\"%.6f\"/>\\n' % q\n"
        "                      for q in _stood(_placed(pts, m) if m else pts)),\n"
        "              '</vertices><triangles>\\n',\n"
        "              ''.join('<triangle v1=\"%d\" v2=\"%d\" v3=\"%d\"/>\\n' % f for f in tri),\n"
        "              '</triangles></mesh></object>\\n']\n"
        "    items.append('<item objectid=\"%d\"/>' % i)\n"
        "_xml = '<?xml version=\"1.0\" encoding=\"UTF-8\"?>\\n'\n"
        "_ms = 'http://schemas.microsoft.com/3dmanufacturing/'\n"
        "_ox = 'http://schemas.openxmlformats.org/package/2006/'\n"
        "with _zipfile.ZipFile(_p, 'w', _zipfile.ZIP_DEFLATED) as z:\n"
        "    z.writestr('[Content_Types].xml', _xml + '<Types xmlns=\"%scontent-types\"><Default '\n"
        "               'Extension=\"rels\" ContentType=\"application/vnd.openxmlformats-package.'\n"
        "               'relationships+xml\"/><Default Extension=\"model\" ContentType=\"application/'\n"
        "               'vnd.ms-package.3dmanufacturing-3dmodel+xml\"/></Types>' % _ox)\n"
        "    z.writestr('_rels/.rels', _xml + '<Relationships xmlns=\"%srelationships\"><Relationship '\n"
        "               'Target=\"/3D/3dmodel.model\" Id=\"rel0\" Type=\"%s2013/01/3dmodel\"/>'\n"
        "               '</Relationships>' % (_ox, _ms))\n"
        "    z.writestr('3D/3dmodel.model', ''.join(\n"
        "        [_xml, '<model unit=\"millimeter\" xml:lang=\"en-US\" xmlns=\"%score/2015/02\">'\n"
        "         '<resources>\\n' % _ms] + parts + ['</resources><build>'] + items\n"
        "        + ['</build></model>']).encode('utf-8'))\n"
        "_tell_up()\n"
        "if not NAME:\n"
        "    print('%d object(s), %d triangles' % (len(items), total))\n"
        "_ok = _finish(total)\n"
    ) + _export_verify("3MF", read_back=True)
    return _send(code)


@mcp.tool()
def export_dxf(filepath: str, sketch_index: int = 0,
               component_name: str = "") -> str:
    """Export a sketch's profile to DXF (flat-stock / laser / waterjet). Selects
    sketch by index within the root (or a named component). filepath absolute
    (.dxf). CONFIRMED only if saveAsDXF succeeded AND wrote the file."""
    code = (_EXPORT_HEAD + (
        "design = _require_design()\n"
        "host = find_component({cn!r})   # raises on a miss; never falls back to root\n"
        "if host.sketches.count == 0:\n"
        "    raise RuntimeError('no sketches to export in component ' + host.name)\n"
        "sk = host.sketches.item({si})\n"
        "_ok = sk.saveAsDXF(_p)   # this return value used to be ignored\n"
    )).format(cn=component_name, si=sketch_index, fp=filepath) + _export_verify("DXF")
    return _send(code)


@mcp.tool()
def export_f3d(filepath: str) -> str:
    """Export the active design as a Fusion archive (.f3d) at an absolute path -
    a complete, re-importable local backup, independent of the cloud. Also the
    recovery route when a save-as leaves a design with no cloud file: export
    it, then upload the .f3d in the Fusion UI. CONFIRMED only if the export
    succeeded AND wrote the file."""
    code = (_EXPORT_HEAD + (
        "design = _require_design()\n"
        "em = design.exportManager\n"
        "_ok = em.execute(em.createFusionArchiveExportOptions(_p))\n"
    )).format(fp=filepath) + _export_verify("F3D")
    return _send(code)


# ==========================================================================
# MESH
# ==========================================================================
_MESH_UNITS = {"mm": "MillimeterMeshUnit", "cm": "CentimeterMeshUnit",
               "m": "MeterMeshUnit", "in": "InchMeshUnit", "ft": "FootMeshUnit"}


@mcp.tool()
def import_mesh(filepath: str, name: str, units: str = "mm", replace: bool = True,
                visible: bool = None, component_name: str = "") -> str:
    """Import an STL / OBJ / 3MF file as a mesh body named `name` - e.g. a shape
    generated outside Fusion. units: mm / cm / m / in / ft (the file's units).

    replace=True (default) first removes the mesh this tool imported earlier
    under the same name in that component - its two timeline items, '<name>
    (mesh)' and '<name> mesh' - and keeps that mesh's visibility unless
    `visible` is given. The old mesh goes only once the new one has loaded, so
    an unreadable file changes nothing.
    In a parametric design the mesh lands in a base feature named
    '<name> (mesh)'. Reports triangle count and bounding box (mm)."""
    if units not in _MESH_UNITS:
        return "ERROR: units must be one of {} (got {!r})".format(
            ", ".join(_MESH_UNITS), units)
    if not name:
        return "ERROR: name is required - it is how replace=True finds the old mesh"
    code = ("import os\nPATH = {!r}\nNAME = {!r}\nUNITS = {!r}\nREPLACE = {!r}\n"
            "VISIBLE = {!r}\nCN = {!r}\n").format(
                filepath, name, _MESH_UNITS[units], bool(replace), visible,
                component_name) + _TIMELINE_DIFF + (
        "if not os.path.isfile(PATH):\n"
        "    raise RuntimeError('mesh file not found: %r' % PATH)\n"
        "design = _require_design()\n"
        "host = find_component(CN)\n"
        "PARAMETRIC = design.designType == adsk.fusion.DesignTypes.ParametricDesignType\n"
        "# a direct-modelling design has no timeline: reading it raises\n"
        "tl = design.timeline if PARAMETRIC else None\n"
        "def _here(ent):\n"
        "    # timeline names are matched design-wide, so without this check a\n"
        "    # 'Lid' imported into one component deleted another component's 'Lid'\n"
        "    try:\n"
        "        return bool(ent.parentComponent == host)\n"
        "    except Exception:\n"
        "        return True      # item type that does not report its component\n"
        "old_vis, removed, old_items = None, [], []\n"
        "if REPLACE:\n"
        "    olds = [m for m in host.meshBodies if m.name == NAME]\n"
        "    if olds:\n"
        "        old_vis = olds[0].isLightBulbOn\n"
        "if REPLACE and tl is not None:\n"
        "    # mesh feature first, then the base feature that holds it\n"
        "    before = _mcp_tl_list(tl)\n"
        "    for nm in (NAME + ' mesh', NAME + ' (mesh)'):\n"
        "        old_items += [(nm, e) for e, _t, n in before\n"
        "                      if n == nm and e is not None and _here(e)]\n"
        "units = getattr(adsk.fusion.MeshUnits, UNITS)\n"
        "n0 = host.meshBodies.count\n"
        "bf = None\n"
        "if tl is not None:\n"
        "    before = _mcp_tl_list(tl)\n"
        "    bf = host.features.baseFeatures.add()\n"
        "    try:\n"
        "        bf.startEdit()\n"
        "        try:\n"
        "            host.meshBodies.add(PATH, units, bf)\n"
        "        finally:\n"
        "            bf.finishEdit()\n"
        "    except Exception:\n"
        "        bf.deleteMe()     # no empty base feature left behind\n"
        "        raise\n"
        "else:\n"
        "    host.meshBodies.add(PATH, units)\n"
        "added = host.meshBodies.count - n0\n"
        "if added < 1:\n"
        "    if bf is not None:\n"
        "        bf.deleteMe()\n"
        "    raise RuntimeError('the import produced no mesh body - is %r a valid mesh '\n"
        "                       'file? Nothing was replaced.' % PATH)\n"
        "if tl is not None:\n"
        "    # the new mesh is in - only now is it safe to drop the old one\n"
        "    for nm, e in old_items:\n"
        "        if getattr(e, 'isValid', True):     # may have gone with the first\n"
        "            e.deleteMe()\n"
        "        removed.append(nm)\n"
        "    bf.name = NAME + ' (mesh)'\n"
        "    # the import also adds a 'Base Mesh Feature' item: name it to match\n"
        "    for i in _mcp_tl_not_in(_mcp_tl_list(tl), before):\n"
        "        it = tl.item(i)\n"
        "        if it.name != bf.name:\n"
        "            it.name = NAME + ' mesh'\n"
        "# the new bodies are the last `added`; re-fetched, as deleting shifted them\n"
        "n1 = host.meshBodies.count\n"
        "new = [host.meshBodies.item(i) for i in range(n1 - added, n1)]\n"
        "if REPLACE:\n"
        "    stale = [host.meshBodies.item(i) for i in range(n1 - added)\n"
        "             if host.meshBodies.item(i).name == NAME]\n"
        "    if stale:\n"
        "        print('note: %d older mesh body/ies named %r were not imported by this '\n"
        "              'tool (no %r timeline item) and were kept - delete them in the '\n"
        "              'Fusion UI if they are stale' % (len(stale), NAME, NAME + ' (mesh)'))\n"
        "for k, mb in enumerate(new):\n"
        "    mb.name = NAME if k == 0 else '%s %d' % (NAME, k + 1)\n"
        "    mb.isLightBulbOn = VISIBLE if VISIBLE is not None else (old_vis if old_vis is not None else True)\n"
        "mb = new[0]\n"
        "bb = mb.boundingBox\n"
        "try:\n"
        "    tris = mb.displayMesh.triangleCount\n"
        "except Exception:\n"
        "    tris = -1\n"
        "print('imported %r: %d triangle(s) | %.1f x %.1f x %.1f mm (x %.1f..%.1f, y %.1f..%.1f, '\n"
        "      'z %.1f..%.1f) | visible %s' % (mb.name, tris,\n"
        "      (bb.maxPoint.x - bb.minPoint.x) * 10, (bb.maxPoint.y - bb.minPoint.y) * 10,\n"
        "      (bb.maxPoint.z - bb.minPoint.z) * 10, bb.minPoint.x * 10, bb.maxPoint.x * 10,\n"
        "      bb.minPoint.y * 10, bb.maxPoint.y * 10, bb.minPoint.z * 10, bb.maxPoint.z * 10,\n"
        "      mb.isLightBulbOn))\n"
        "if len(new) > 1:\n"
        "    print('note: the file held %d meshes; the others are named %r, %r...' % (len(new), NAME + ' 2', NAME + ' 3'))\n"
        "if removed:\n"
        "    print('replaced the previous import (%s)' % ', '.join(removed))\n"
    )
    return _send(code)


# ==========================================================================
# MESH WORK IN THE SERVER (print_check, melt_join): fusion_mesh.py + numpy
# ==========================================================================
def _mesh_math():
    """fusion_mesh.py, or a RuntimeError that says what is missing."""
    if fusion_mesh:
        return fusion_mesh
    if "fusion_mesh" in str(_MESH_ERROR):
        raise RuntimeError("fusion_mesh.py is missing - it belongs next to fusion_mcp_server.py in {}. "
                           "Restart Claude Desktop once it is there"
                           .format(os.path.dirname(os.path.abspath(__file__))))
    raise RuntimeError("this tool needs numpy, which is not installed for {} ({}). Install it with: "
                       "python -m pip install numpy - then restart Claude Desktop"
                       .format(sys.executable, _MESH_ERROR))


# Generated-code fragment. _mcp_dump(path, [(label, body)], extra): triangles of solid
# and mesh bodies into one file, for fusion_mesh.read_dump(). 300,000 triangles take
# well under a second this way; as text they would not fit in an answer.
_DUMP_MESHES = (
    "import array as _array\n"
    "import json as _json\n"
    "def _mcp_dump(path, bodies, extra, tol=0.02, angle=10):\n"
    "    heads, data = [], []\n"
    "    for label, b in bodies:\n"
    "        mesh = adsk.fusion.MeshBody.cast(b)\n"
    "        if mesh:\n"
    "            m = b.mesh\n"
    "            tri = list(m.triangleNodeIndices)\n"
    "            k = m.quadNodeIndices if m.quadCount else ()\n"
    "            for i in range(0, len(k), 4):\n"
    "                tri += [k[i], k[i + 1], k[i + 2], k[i], k[i + 2], k[i + 3]]\n"
    "            if m.polygonCount:\n"
    "                k, at = m.polygonNodeIndices, 0\n"
    "                for n in m.nodeCountPerPolygon:\n"
    "                    for j in range(1, n - 1):\n"
    "                        tri += [k[at], k[at + j], k[at + j + 1]]\n"
    "                    at += n\n"
    "            normals = None\n"
    "        else:\n"
    "            calc = b.meshManager.createMeshCalculator()\n"
    "            calc.surfaceTolerance = tol / 10.0\n"
    "            calc.maxNormalDeviation = angle    # in DEGREES, whatever the API docs say\n"
    "            m = calc.calculate()\n"
    "            if m is None:\n"
    "                raise RuntimeError('Fusion could not mesh %r' % label)\n"
    "            tri, normals = m.nodeIndices, m.normalVectorsAsDouble\n"
    "        xyz = m.nodeCoordinatesAsDouble\n"
    "        heads.append({'name': label, 'body': b.name, 'kind': 'mesh' if mesh else 'solid', 'normals': bool(normals),\n"
    "                      'nodes': len(xyz) // 3, 'tris': len(tri) // 3})\n"
    "        data += [_array.array('d', xyz)] + ([_array.array('d', normals)] if normals else [])\n"
    "        data.append(_array.array('i', tri))\n"
    "    with open(path, 'wb') as f:\n"
    "        f.write(_json.dumps(dict(extra, bodies=heads)).encode('utf-8') + b'\\n')\n"
    "        for d in data:\n"
    "            d.tofile(f)\n"
)


# Generated-code fragment: pick = [(label, body)], the bodies NAMES lists or, without
# names, every visible one, where they stand in the design. Labels are unique.
_PICK_BODIES = (
    "root = design.rootComponent\n"
    "found = [(b.name, b) for b in list(root.bRepBodies) + list(root.meshBodies)]\n"
    "for occ in root.allOccurrences:\n"
    "    inside = list(occ.bRepBodies)          # where they are in the design\n"
    "    for m in occ.component.meshBodies:\n"
    "        inside.append(m.createForAssemblyContext(occ))\n"
    "    found += [(occ.fullPathName.replace('+', '/') + '/' + b.name, b) for b in inside]\n"
    "if NAMES:\n"
    "    pick = []\n"
    "    for n in NAMES:\n"
    "        hit = [q for q in found if n in (q[0], q[1].name)]\n"
    "        if len(hit) != 1:\n"
    "            raise RuntimeError('%s body is named %r. Bodies: %s' % (\n"
    "                'more than one' if hit else 'no', n, ', '.join(q[0] for q in (hit or found)[:60])))\n"
    "        pick += hit\n"
    "else:\n"
    "    pick = [q for q in found if q[1].isVisible]\n"
    "if not 0 < len(pick) <= 60:\n"
    "    raise RuntimeError('%d visible bodies - name the ones to check in body_names (60 at most)' % len(pick))\n"
    "number = {}\n"
    "for n, _b in pick:\n"
    "    number[n] = number.get(n, 0) + 1\n"
    "pick = [(n if number[n] == 1 else '%s #%d' % (n, i + 1), b) for i, (n, b) in enumerate(pick)]\n"
)


def _bed(text: str) -> list:
    """Width, depth and height from '220x220x250'."""
    try:
        bed = [_finite(float(v)) for v in text.lower().replace(" ", "").split("x")]
        if len(bed) == 3 and min(bed) > 0:
            return bed
    except ValueError:
        pass
    raise ValueError("bed_mm must be 'width x depth x height' in mm, e.g. '220x220x250'")


def _fetch_meshes(code: str, path: str):
    """Run code that ends in _mcp_dump(PATH, ...): (error text, None) or ("", dump)."""
    answer = _send(code, compact=False)
    if not answer.startswith("STATUS: OK"):
        return answer, None
    try:
        return "", _mesh_math().read_dump(path)
    except (OSError, ValueError) as e:
        return "ERROR: could not read the meshes back from Fusion: {}\n{}".format(e, answer), None


@mcp.tool()
def print_check(body_names: str = "", up: str = "", bed_mm: str = "220x220x250",
                max_overhang_deg: float = 45.0, min_wall_mm: float = 0.8,
                min_gap_mm: float = 0.2) -> str:
    """Will it print? Checks bodies for a filament printer before anything is
    exported, and says where each problem is: walls thinner than min_wall_mm, slots
    that would print shut, overhangs beyond max_overhang_deg from upright (with how
    far they reach out from what carries them), parts that start in mid-air, too
    little contact with the bed or a part that tips over, bodies that are too big for
    the bed (also turned on it), loose pieces and open meshes, and bodies that
    overlap, touch or are closer than min_gap_mm to each other, with the clearance
    between parts that rest on each other. If another side up prints better, it says
    which. Changes nothing.

    body_names: comma-separated; empty = every visible body. Each is judged on its
    own, set down on the bed as it stands in the design, which is how export_stl and
    export_3mf write it, or with `up` upwards ('z', '-z', 'x', '-x', 'y', '-y');
    gaps are measured where the bodies are now. Solids and meshes both work."""
    try:
        bed = _bed(bed_mm)
    except ValueError as e:
        return "ERROR: {}".format(e)
    if up and up not in UP_AXES:
        return "ERROR: up must be 'z', '-z', 'x', '-x', 'y' or '-y', or empty"
    if not 0 < max_overhang_deg < 90 or not 0 <= min_wall_mm <= 20 or not 0 <= min_gap_mm <= 20:
        return ("ERROR: max_overhang_deg must be between 0 and 90, and min_wall_mm and min_gap_mm "
                "from 0 to 20")
    names = [n.strip() for n in body_names.split(",") if n.strip()]
    path = os.path.join(tempfile.gettempdir(), "fusion_mcp_{}.bin".format(uuid.uuid4().hex))
    code = "PATH = {!r}\nNAMES = {!r}\nGAP = {!r}\n".format(path, names, float(min_gap_mm)) + (
        "design = _require_design()\n"
    ) + _DUMP_MESHES + _UP_AXIS + _PICK_BODIES + (
        "temp, pairs = adsk.fusion.TemporaryBRepManager.get(), []\n"
        "solids = [(n, b, b.boundingBox.minPoint.asArray(), b.boundingBox.maxPoint.asArray())\n"
        "          for n, b in pick if not adsk.fusion.MeshBody.cast(b)]\n"
        "for i, (n, b, lo, hi) in enumerate(solids):\n"
        "    for m, c, lo2, hi2 in solids[i + 1:]:\n"
        "        if max(max(p - q for p, q in zip(lo, hi2)), max(p - q for p, q in zip(lo2, hi))) * 10 >= GAP + 0.01:\n"
        "            continue\n"
        "        r = app.measureManager.measureMinimumDistance(b, c)\n"
        "        shared, at = 0.0, [(p + q) * 5 for p, q in zip(r.positionOne.asArray(), r.positionTwo.asArray())]\n"
        "        if r.value < 1e-6:\n"
        "            both = temp.copy(b)\n"
        "            try:\n"
        "                temp.booleanOperation(both, temp.copy(c), adsk.fusion.BooleanTypes.IntersectionBooleanType)\n"
        "                shared = volume_of(both) * 1000 if both.faces.count else 0.0\n"
        "                if shared:\n"
        "                    # (a temporary body reports its centre of mass as 0, 0, 0)\n"
        "                    at = [(p + q) * 5 for p, q in zip(both.boundingBox.minPoint.asArray(),\n"
        "                                                      both.boundingBox.maxPoint.asArray())]\n"
        "            except Exception:\n"
        "                shared = 0.0        # they touch; how much they overlap is not known\n"
        "        pairs.append({'a': n, 'b': m, 'gap': r.value * 10, 'at': at,\n"
        "                      'overlap': shared if shared > 0.001 else 0.0})\n"
        "_mcp_dump(PATH, pick, {'pairs': pairs, 'up': _mcp_letter(_mcp_sides()[2])})\n"
        "print('%d body/ies read' % len(pick))\n"
    )
    try:
        mm = _mesh_math()
        error, dump = _fetch_meshes(code, path)
        if error:
            return error
        return "STATUS: OK\n" + mm.print_check(dump, bed, up or dump["up"], float(max_overhang_deg),
                                               float(min_wall_mm), float(min_gap_mm))
    except (RuntimeError, ArithmeticError, ValueError) as e:
        return "ERROR: {}".format(e)
    finally:
        if os.path.exists(path):
            os.remove(path)


@mcp.tool()
def export_plate(filepath: str, body_names: str = "", parts_json: str = "",
                 bed_mm: str = "220x220x250", gap_mm: float = 5.0, quality: str = "high") -> str:
    """Write a 3MF that is ready to slice: every part turned onto the side it prints
    best on (by print_check's rule), set down on the bed and laid out with gap_mm in
    between, wherever the parts are in the design. What does not fit on one plate goes
    into more files: name_1.3mf, name_2.3mf... Nothing in the design moves. Use this for
    a box and its lid, or for many parts; export_3mf keeps the parts where they are.

    body_names: comma-separated; empty = every visible body.
    parts_json: for some parts, the side to print upwards and how many, e.g.
      '{"Lid": {"up": "-z"}, "Key": {"copies": 8}}'.
    quality: as in export_3mf. Says for each part which side is up; CONFIRMED for each
    file that was written whole."""
    bad, _settings = _mesh_settings(filepath, ".3mf", quality, None, "")
    if bad:
        return bad
    try:
        bed = _bed(bed_mm)
        parts = _json.loads(parts_json) if parts_json.strip() else {}
        if not isinstance(parts, dict):
            raise ValueError("parts_json must be an object: {\"Lid\": {\"up\": \"-z\"}}")
        for n, q in parts.items():
            if not isinstance(q, dict) or not q or set(q) - {"up", "copies"}:
                raise ValueError("parts_json: {!r} takes \"up\" and \"copies\"".format(n))
            if q.get("up", "z") not in UP_AXES:
                raise ValueError("parts_json: up of {!r} must be one of {}".format(n, ", ".join(UP_AXES)))
            c = q.get("copies", 1)
            if isinstance(c, bool) or not isinstance(c, int) or not 1 <= c <= 150:
                raise ValueError("parts_json: copies of {!r} must be 1 to 150".format(n))
    except ValueError as e:
        return "ERROR: {}".format(e)
    if not 0 <= gap_mm <= 100:
        return "ERROR: gap_mm must be from 0 to 100"
    if not os.path.isdir(os.path.dirname(filepath)):
        return "ERROR: filepath must be absolute, in a folder that exists (got {!r})".format(filepath)
    names = [n.strip() for n in body_names.split(",") if n.strip()]
    path = os.path.join(tempfile.gettempdir(), "fusion_mcp_{}.bin".format(uuid.uuid4().hex))
    code = "PATH = {!r}\nNAMES = {!r}\nTOL, ANGLE = {!r}\n".format(path, names, _REFINEMENTS[quality]) + (
        "design = _require_design()\n"
    ) + _DUMP_MESHES + _UP_AXIS + _PICK_BODIES + (
        "_mcp_dump(PATH, pick, {'up': _mcp_letter(_mcp_sides()[2])}, TOL, ANGLE)\n"
        "print('%d body/ies read' % len(pick))\n"
    )
    try:
        mm = _mesh_math()
        error, dump = _fetch_meshes(code, path)
        if error:
            return error
        return "STATUS: OK\n" + mm.export_plates(dump, filepath, bed, 45.0, float(gap_mm), parts)
    except (RuntimeError, ArithmeticError, ValueError, OSError) as e:
        return "ERROR: {}".format(e)
    finally:
        if os.path.exists(path):
            os.remove(path)


@mcp.tool()
def melt_join(target_body: str, tool_bodies: str, blend_mm: float, name: str = "Melted",
              detail_mm: float = 0.0, cut_bodies: str = "", hide_originals: bool = True,
              component_name: str = "") -> str:
    """Melt bodies into ONE mesh body whose joints are rounded with radius blend_mm.
    Works where Fusion cannot round a joint: forks at narrow angles, many branches
    meeting in one place, surfaces that only just touch. Use join_smooth first - it
    keeps an editable solid; this result is a mesh for printing.

    Bodies are named (tool_bodies and cut_bodies comma-separated), all in one
    component, solids or meshes. Away from the joints every surface stays as it is;
    faces that lie flush, such as undersides, stay flat; a body's own corners and
    holes are not filled. cut_bodies are cut out after the melting and keep sharp
    edges - use them for holes that run through a joint.

    detail_mm: size of the mesh cells; 0 picks it (finer = slower: a few seconds to a
    minute). The originals are kept and hidden, so change them and call this again
    with the same name to replace the mesh."""
    target = target_body.strip()
    tools, cuts = ([b.strip() for b in s.split(",") if b.strip()] for s in (tool_bodies, cut_bodies))
    everyone = [target] + tools + cuts
    if not target or not tools:
        return "ERROR: name the target_body and at least one of tool_bodies"
    if len(set(everyone)) != len(everyone):
        return "ERROR: each body can be named only once"
    if not name.strip() or name.strip() in everyone:
        return "ERROR: name the result differently from the bodies it is made of"
    name = name.strip()
    if not 0 <= blend_mm <= 200:
        return "ERROR: blend_mm must be from 0 to 200"
    if detail_mm and not 0.1 <= detail_mm <= 10:
        return "ERROR: detail_mm must be from 0.1 to 10, or 0 to have it picked"
    stem = os.path.join(tempfile.gettempdir(), "fusion_mcp_{}".format(uuid.uuid4().hex))
    head = "CN = {!r}\nNAMES = {!r}\n".format(component_name, everyone) + (
        "design = _require_design()\n"
        "host = find_component(CN)   # raises on a miss; never falls back to root\n"
        "every = list(host.bRepBodies) + list(host.meshBodies)\n"
        "pick = []\n"
        "for n in NAMES:\n"
        "    hit = [b for b in every if b.name == n]\n"
        "    if len(hit) != 1:\n"
        "        raise RuntimeError('%s body is named %r in %s. Bodies: %s' % (\n"
        "            'more than one' if hit else 'no', n, host.name, ', '.join(sorted(b.name for b in every))))\n"
        "    pick.append((n, hit[0]))\n")
    try:
        mm = _mesh_math()
        error, dump = _fetch_meshes("PATH = {!r}\n".format(stem + ".bin") + head + _DUMP_MESHES + (
            "_mcp_dump(PATH, pick, {})\nprint('%d bodies read' % len(pick))\n"), stem + ".bin")
        if error:
            return error
        report, stl = mm.melt_report(dump, len(cuts), float(blend_mm), float(detail_mm), stem + ".stl")
        if not stl:
            return "ERROR: " + report
        done = import_mesh(stem + ".stl", name, component_name=component_name)
        if not done.startswith("STATUS: OK"):
            return done
        lines = ["STATUS: OK", report, done.split("\n", 1)[-1].strip()]
        if hide_originals:
            hid = _send(head + "for n, b in pick:\n    b.isLightBulbOn = False\n"
                               "print('hidden')\n")
            lines.append("the originals are hidden, not deleted" if hid.startswith("STATUS: OK") else
                         "WARNING: could not hide the originals:\n" + hid)
        return "\n".join(lines)
    except (RuntimeError, ArithmeticError, ValueError, MemoryError) as e:
        return "ERROR: {}".format(str(e) or type(e).__name__)
    finally:
        for ext in (".bin", ".stl"):
            if os.path.exists(stem + ext):
                os.remove(stem + ext)


# ==========================================================================
# DOCUMENT PERSISTENCE
# ==========================================================================
# How long a save waits for the cloud to show it. Fusion uploads
# asynchronously, so the version number lags the save call by seconds.
# Module-level so tests can shrink it.
SAVE_POLL_S = 20.0
SAVE_POLL_STEP_S = 1.0

# Generated-code fragment: resolve the cloud project for a new design.
# Expects WANT_PROJECT; defines _mcp_project(want) -> (project, how).
_PROJECT_RESOLVER = (
    "def _mcp_project(want):\n"
    "    # app.data.activeProject can raise InternalValidationError for a whole\n"
    "    # session (seen after a crash) while the hub's project list still\n"
    "    # works - so it is the first choice, not the only one.\n"
    "    data = app.data\n"
    "    try:\n"
    "        hub = data.activeHub\n"
    "        projs = [hub.dataProjects.item(i) for i in range(hub.dataProjects.count)]\n"
    "    except Exception:\n"
    "        projs = []\n"
    "    if want:\n"
    "        for p in projs:\n"
    "            if p.name == want:\n"
    "                return p, 'project %r (by name)' % want\n"
    "        raise RuntimeError('no project named %r. Projects: %s'\n"
    "                           % (want, ', '.join(p.name for p in projs) or '(none readable)'))\n"
    "    try:\n"
    "        p = data.activeProject\n"
    "        p.rootFolder\n"
    "        return p, 'active project %r' % p.name\n"
    "    except Exception as _pe:\n"
    "        why = str(_pe)[:80]\n"
    "    if not projs:\n"
    "        raise RuntimeError('the active-project lookup failed (%s) and the hub '\n"
    "                           'project list is unavailable' % why)\n"
    "    def _ndesigns(p):\n"
    "        try:\n"
    "            return p.rootFolder.dataFiles.count\n"
    "        except Exception:\n"
    "            return -1\n"
    "    best = max(projs, key=_ndesigns)\n"
    "    how = ('the active-project lookup failed (%s); using hub project %r'\n"
    "           % (why, best.name))\n"
    "    if len(projs) > 1:\n"
    "        how += (', the one with the most designs of %d (%s). Pass project_name '\n"
    "                'to choose another.' % (len(projs), ', '.join(p.name for p in projs)))\n"
    "    return best, how\n"
)

# Generated-code fragment: cloud lookups for confirming a save.
# Expects POLL_S / POLL_STEP.
_CLOUD_HELPERS = (
    "import time as _mcp_time\n"
    "def _mcp_find_in_folder(folder, name, lineage=None):\n"
    "    # list the folder FRESH each call - a cached listing never sees the save\n"
    "    try:\n"
    "        fs = folder.dataFiles\n"
    "        items = [fs.item(i) for i in range(fs.count)]\n"
    "        for f in items:\n"
    "            if lineage and f.id == lineage:\n"
    "                return f\n"
    "        for f in items:\n"
    "            if f.name == name:\n"
    "                return f\n"
    "    except Exception:\n"
    "        pass\n"
    "    return None\n"
    "def _mcp_poll(fetch, done):\n"
    "    deadline = _mcp_time.time() + POLL_S\n"
    "    v = fetch()\n"
    "    while not done(v) and _mcp_time.time() < deadline:\n"
    "        adsk.doEvents()\n"
    "        _mcp_time.sleep(POLL_STEP)\n"
    "        v = fetch()\n"
    "    return v\n"
)

_SAVE_BODY = (
    "doc = app.activeDocument\n"
    "def ident():\n"
    "    o = dict(folder=None, version=None)\n"
    "    try:\n"
    "        o['name'] = doc.name\n"
    "    except Exception:\n"
    "        o['name'] = '(unreadable)'\n"
    "    for a, k in (('isSaved', 'saved_flag'), ('isModified', 'modified')):\n"
    "        try:\n"
    "            o[k] = bool(getattr(doc, a))\n"
    "        except Exception:\n"
    "            o[k] = None\n"
    "    try:\n"
    "        df = doc.dataFile\n"
    "        o['data_ok'] = True\n"
    "        o['lineage'] = df.id if df else None\n"
    "        if df:\n"
    "            try:\n"
    "                o['version'] = o['latest'] = df.versionNumber\n"
    "                o['folder'] = df.parentFolder\n"
    "                o['file'] = df.name     # doc.name can carry a ' v5' suffix\n"
    "                o['latest'] = max(df.versionNumber, df.latestVersionNumber)\n"
    "            except Exception:\n"
    "                pass\n"
    "    except Exception:\n"
    "        o['data_ok'] = False\n"
    "        o['lineage'] = 'UNKNOWN'\n"
    "    return o\n"
    "def _show(label, o):\n"
    "    print('%s: name=%s saved_flag=%s modified=%s lineage=%s version=%s data_ok=%s'\n"
    "          % (label, o['name'], o.get('saved_flag'), o.get('modified'),\n"
    "             o.get('lineage'), o.get('version'), o.get('data_ok')))\n"
    "def _save_as(label):\n"
    "    # returns (action, folder) or (None, None); prints what happened\n"
    "    try:\n"
    "        proj, how = _mcp_project(WANT_PROJECT)\n"
    "        folder = proj.rootFolder\n"
    "        print('target: ' + how)\n"
    "        if _mcp_find_in_folder(folder, want_name) is not None:\n"
    "            print('ERROR: a design named %r already exists in project %r - '\n"
    "                  'choose another name.' % (want_name, proj.name))\n"
    "            return None, None\n"
    "        ok = doc.saveAs(want_name, folder, 'saved via MCP', '')\n"
    "        print('saveAs returned: %s' % ok)\n"
    "        return label, folder\n"
    "    except Exception as _e:\n"
    "        print('saveAs FAILED: ' + str(_e)[:160])\n"
    "        return None, None\n"
    "before = ident()\n"
    "_show('BEFORE', before)\n"
    "action, target = None, None\n"
    "if create_new:\n"
    "    if not want_name:\n"
    "        print('ERROR: create_new=True requires a name')\n"
    "    else:\n"
    "        action, target = _save_as('saveAs (new lineage)')\n"
    "elif before.get('data_ok') and before.get('lineage'):\n"
    "    try:\n"
    "        doc.save('saved via MCP')\n"
    "        action = 'save (new version of OPEN document)'\n"
    "    except Exception as _e:\n"
    "        print('save FAILED: ' + str(_e)[:120])\n"
    "elif before.get('data_ok') and not before.get('lineage'):\n"
    "    if not want_name:\n"
    "        print('ERROR: this document has never been saved - provide a name')\n"
    "    else:\n"
    "        action, target = _save_as('saveAs (first save)')\n"
    "else:\n"
    "    # lineage UNKNOWN: try the non-destructive path first\n"
    "    print('lineage is UNREADABLE (app.data unavailable).')\n"
    "    print('Trying doc.save() first - it versions the OPEN document and')\n"
    "    print('cannot create a duplicate.')\n"
    "    try:\n"
    "        doc.save('saved via MCP (lineage unreadable)')\n"
    "        action = 'save (new version of OPEN document)'\n"
    "    except Exception as _e:\n"
    "        print('doc.save() failed: ' + str(_e)[:120])\n"
    "        if force_new and want_name:\n"
    "            action, target = _save_as('saveAs (FORCED new lineage)')\n"
    "        else:\n"
    "            print('NOT falling back to saveAs. If this document already had')\n"
    "            print('a lineage, saveAs would create a DUPLICATE design - the')\n"
    "            print('exact failure this guard exists to prevent.')\n"
    "            print('Ask the user to save in the Fusion UI, or re-call with')\n"
    "            print('force_new_lineage=True if a new document is truly wanted.')\n"
    "after = ident()\n"
    "print('--')\n"
    "_show('AFTER ', after)\n"
    "print('action: %s' % (action or 'NONE'))\n"
    "# CONFIRMED only from the CLOUD. Fusion's flags are not proof: a save-as\n"
    "# once returned True and cleared them without creating any cloud file.\n"
    "if action and target is None:\n"
    "    # Compare with the LATEST version, not the open one: with v3 of 7 open,\n"
    "    # the cloud already 'shows a higher version' before anything is saved.\n"
    "    bv, folder = before.get('latest'), before.get('folder')\n"
    "    fname = before.get('file') or before['name']\n"
    "    if bv is None or folder is None:\n"
    "        print('*** UNCONFIRMED: the previous version could not be read, so the '\n"
    "              'cloud cannot confirm this save. Do NOT report it as saved - ask '\n"
    "              'the user to check the Fusion title bar. ***')\n"
    "    else:\n"
    "        f = _mcp_poll(lambda: _mcp_find_in_folder(folder, fname, before.get('lineage')),\n"
    "                      lambda f: f is not None and f.latestVersionNumber > bv)\n"
    "        cv = f.latestVersionNumber if f is not None else None\n"
    "        if cv is not None and cv > bv:\n"
    "            print('CONFIRMED: the cloud shows version %s -> %s' % (bv, cv))\n"
    "        else:\n"
    "            print('*** UNCONFIRMED: the cloud still shows version %s after %ds. '\n"
    "                  'The upload may still be running - check list_versions() '\n"
    "                  'shortly; do NOT report this as saved yet. ***' % (cv, POLL_S))\n"
    "            if before.get('modified') is False:\n"
    "                print('    Fusion reported NO unsaved changes before this call; it '\n"
    "                      'makes no new version then, so there may be nothing to save.')\n"
    "elif action:\n"
    "    f = _mcp_poll(lambda: _mcp_find_in_folder(target, want_name),\n"
    "                  lambda f: f is not None)\n"
    "    if f is not None:\n"
    "        print('CONFIRMED: %r is in the cloud (version %s)'\n"
    "              % (want_name, f.latestVersionNumber))\n"
    "    else:\n"
    "        print('*** UNCONFIRMED: saveAs returned, but no design named %r appeared '\n"
    "              'in the target folder within %ds. Do NOT report it as saved. ***'\n"
    "              % (want_name, POLL_S))\n"
    "        print('    A save-as on a document that was itself just save-as\\'d has '\n"
    "              'failed exactly this way. Recover: export_f3d(<file>.f3d), upload '\n"
    "              'it in the Fusion UI, open it, and close this copy without saving.')\n"
    "if not action:\n"
    "    print('*** NOTHING WAS SAVED. ***')\n"
)


@mcp.tool()
def save_document(name: str = "", create_new: bool = False,
                  force_new_lineage: bool = False, project_name: str = "") -> str:
    """Save the active document and VERIFY it against the cloud. Never guesses.

    Lineage readable+present -> doc.save() (a new version of the OPEN doc).
    Readable+absent -> saveAs `name` (first save). UNREADABLE (app.data
    broken) -> doc.save() FIRST (non-destructive) and never a silent saveAs,
    which would duplicate an already-saved design; force_new_lineage=True
    overrides. create_new=True always saveAs.

    A new design goes to project_name, else the active project, else - when
    Fusion's active-project lookup fails, as it can for a whole session - the
    hub project with the most designs (the output names it). A name already
    used in that folder is refused.

    CONFIRMED only when the CLOUD shows it: the version number goes up, or a
    design with the new name appears in the folder. It waits up to ~20 s,
    because uploads lag the call. Otherwise UNCONFIRMED - do not report an
    UNCONFIRMED save as done."""
    code = ("want_name = {!r}\ncreate_new = {!r}\nforce_new = {!r}\n"
            "WANT_PROJECT = {!r}\nPOLL_S = {!r}\nPOLL_STEP = {!r}\n").format(
                name, create_new, force_new_lineage, project_name,
                SAVE_POLL_S, SAVE_POLL_STEP_S)
    return _send(code + _PROJECT_RESOLVER + _CLOUD_HELPERS + _SAVE_BODY)


@mcp.tool()
def list_recent_designs(limit: int = 15, project_name: str = "") -> str:
    """List the designs in a project's root folder, last changed first (date  name ::
    id): project_name, else the active project, else the hub project with the most designs when the
    active-project lookup fails (the output says which). Use the id with
    open_document to resume earlier work, or with list_versions."""
    code = ("WANT_PROJECT = {!r}\nLIMIT = {!r}\n".format(project_name, limit)
            + _PROJECT_RESOLVER + (
        "try:\n"
        "    proj, how = _mcp_project(WANT_PROJECT)\n"
        "    print('project: ' + how)\n"
        "    items = proj.rootFolder.dataFiles\n"
        "    import datetime as _dt\n"
        "    rows = []\n"
        "    for i in range(min(1000, items.count)):\n"
        "        f = items.item(i)\n"
        "        try:\n"
        "            when = int(f.dateModified)\n"
        "        except Exception:\n"
        "            when = 0            # an older Fusion: as the folder lists them\n"
        "        rows.append((-when, i, f))\n"
        "    rows.sort(key=lambda r: r[:2])\n"
        "    lines = [(_dt.datetime.fromtimestamp(-w).strftime('%Y-%m-%d  ') if w else '')\n"
        "             + f.name + '  ::  ' + f.id for w, _i, f in rows[:LIMIT]]\n"
        "    print('\\n'.join(lines) if lines else 'no designs in that project root')\n"
        "    if len(rows) > LIMIT:\n"
        "        print('(%d more - raise limit to see them)' % (len(rows) - LIMIT))\n"
        "except Exception as _e:\n"
        "    print('ERROR: ' + str(_e))\n"
    ))
    return _send(code, compact=False)


@mcp.tool()
def list_versions(design_id: str = "") -> str:
    """READ-ONLY: enumerate the saved versions of a design lineage so you can
    confirm what's recoverable after a bad save, and guide the user to the right
    version to promote in the UI. Pass a lineage id from list_recent_designs /
    get_model_state, or leave empty to use the ACTIVE document's lineage. Lists
    version number, id, and save date. (Promotion/restore is done by the user in
    the Fusion Data Panel - this tool tells them exactly which version.)"""
    code = (
        "did = {did!r}\n"
        "try:\n"
        "    if did:\n"
        "        df = app.data.findFileById(did)\n"
        "    else:\n"
        "        df = app.activeDocument.dataFile\n"
        "    if df is None:\n"
        "        print('ERROR: no data file (unsaved doc or bad id)')\n"
        "    else:\n"
        "        print('lineage: ' + df.name + '  id=' + df.id)\n"
        "        vers = df.versions\n"
        "        lines = []\n"
        "        for i in range(vers.count):\n"
        "            v = vers.item(i)\n"
        "            try:\n"
        "                vn = v.versionNumber\n"
        "            except Exception:\n"
        "                vn = '?'\n"
        "            try:\n"
        "                import datetime as _dt\n"
        "                dd = _dt.datetime.fromtimestamp(v.dateCreated).strftime('%Y-%m-%d %H:%M')\n"
        "            except Exception:\n"
        "                dd = '?'\n"
        "            lines.append('  v' + str(vn) + '  ' + dd + '  id=' + v.id)\n"
        "        print('versions (' + str(vers.count) + '):')\n"
        "        print('\\n'.join(lines))\n"
        "except Exception as _e:\n"
        "    print('ERROR: ' + str(_e))\n"
    ).format(did=design_id)
    return _send(code, compact=False)


@mcp.tool()
def open_document(design_id: str) -> str:
    """Open a design by its id token (from list_recent_designs) for editing.
    NOTE: this CHANGES the active document - subsequent clear_document /
    save_document act on THIS document. Confirm with get_state() afterward."""
    code = _UP_AXIS + "_LYING = {!r}\n".format(_LYING) + (
        "try:\n"
        "    df = app.data.findFileById({did!r})\n"
        "    if df is None:\n"
        "        print('ERROR: no design with that id')\n"
        "    else:\n"
        "        d = app.documents.open(df)\n"
        "        lin = d.dataFile.id if (d and d.dataFile) else '(?)'\n"
        "        print('opened: ' + df.name + '  lineage=' + str(lin) + '  (now the ACTIVE document)')\n"
        "        _d = adsk.fusion.Design.cast(app.activeProduct)\n"
        "        _n = _mcp_letter(_mcp_sides()[2]) if _d else 'z'\n"
        "        if _n != 'z':\n"
        "            print('NOTE: ' + _n.upper() + ' is up in this design, not Z. ' + _LYING)\n"
        "except Exception as _e:\n"
        "    print('ERROR opening: ' + str(_e))\n"
    ).format(did=design_id)
    return _send(code)


# ==========================================================================
# CURVED-SURFACE FEATURES (wrap / emboss / project)
# ==========================================================================
# Generated-code fragment: the entities a tempId names in one body, [] if none.
# Fusion RAISES 'invalid argument tempId' for an id that is gone.
_BY_TEMP_ID = (
    "def _mcp_by_id(b, tid):\n"
    "    try:\n"
    "        return list(b.findByTempId(tid) or [])\n"
    "    except RuntimeError:\n"
    "        return []\n"
)

# The one solid body of `host` with this name; never a guess.
_NAMED_BODY = (
    "def _named(n):\n"
    "    hit = [b for b in host.bRepBodies if b.name == n]\n"
    "    if len(hit) != 1:\n"
    "        raise RuntimeError('%s solid body is named %r in %s. Bodies: %s' % (\n"
    "            'no' if not hit else 'more than one', n, host.name,\n"
    "            ', '.join(sorted(b.name for b in host.bRepBodies))))\n"
    "    return hit[0]\n"
)

# Generated-code fragment shared by wrap_cut and project_to_surface. Expects
# `host`; BI < 0 means every body of the component.
_FACE_TARGETS = _BY_TEMP_ID + (
    "_tbodies = [host.bRepBodies.item(BI)] if BI >= 0 else list(host.bRepBodies)\n"
    "def _mcp_faces_by_id(tid):\n"
    "    # tempIds are unique within ONE body only, and findByTempId returns\n"
    "    # edges and vertices too. A stale id used to be ignored silently, and\n"
    "    # the largest curved face was cut instead.\n"
    "    hits = []\n"
    "    for b in _tbodies:\n"
    "        for e in _mcp_by_id(b, tid):\n"
    "            f = adsk.fusion.BRepFace.cast(e)\n"
    "            if f is not None:\n"
    "                hits.append((b.name, f))\n"
    "    if not hits:\n"
    "        raise RuntimeError('no face has tempId %d - tempIds change whenever the body '\n"
    "                           'does. Re-run list_faces, or omit the id to target the '\n"
    "                           'largest curved face.' % tid)\n"
    "    owners = sorted(set(n for n, _f in hits))\n"
    "    if len(owners) > 1:\n"
    "        raise RuntimeError('tempId %d exists on %d bodies (%s) - pass body_index to '\n"
    "                           'say which' % (tid, len(owners), ', '.join(owners)))\n"
    "    return [f for _n, f in hits]\n"
    "def _mcp_largest_curved():\n"
    "    best = None\n"
    "    for b in _tbodies:\n"
    "        for f in b.faces:\n"
    "            try:\n"
    "                if 'Plane' in type(f.geometry).__name__:\n"
    "                    continue\n"
    "                if best is None or f.area > best.area:\n"
    "                    best = f\n"
    "            except Exception:\n"
    "                pass\n"
    "    return best\n"
)


@mcp.tool()
def wrap_cut(sketch_index: int = -1, depth_mm: float = 1.0,
             face_tempids: str = "", protrude: bool = False,
             component_name: str = "", body_index: int = -1) -> str:
    """Wrap a flat sketch onto a NON-PLANAR face and cut (or emboss) to depth -
    the primitive for patterns/text/texture on curved and revolved bodies. Do
    not hand-roll it; the spline/ruled-surface/loft alternatives are unreliable.

    sketch_index -1 = newest sketch. OMIT face_tempids to auto-target the
    largest curved face (recommended - tempIds die when faces split); an id
    that no longer resolves is an ERROR and nothing is cut. body_index limits
    the search to one body (-1 = all). Cuts per-profile with individual volume
    checks and reports ok/no-op/failed. A
    no-op profile fell outside the face's angular sector: one flat sketch wraps
    onto only ~70-100 deg, so split large patterns into sectors."""
    try:
        ids = [int(t) for t in face_tempids.split(",") if t.strip()]
    except ValueError:
        return "ERROR: face_tempids must be comma-separated integers (got {!r})".format(
            face_tempids)
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "cn = {cn!r}\n"
        "BI = {bi}\n"
        "host = find_component(cn)   # raises on a miss; never falls back to root\n"
        + _FACE_TARGETS +
        "if host.sketches.count == 0:\n"
        "    print('ERROR: no sketches to wrap')\n"
        "else:\n"
        "    si = {si}\n"
        "    sk = host.sketches.item(host.sketches.count - 1 if si < 0 else si)\n"
        "    faces = []\n"
        "    for tid in {ids!r}:\n"
        "        faces.extend(_mcp_faces_by_id(tid))\n"
        "    if not faces:\n"
        "        # auto-target: largest NON-planar face (tempIds are unstable)\n"
        "        best = _mcp_largest_curved()\n"
        "        if best is not None:\n"
        "            faces = [best]\n"
        "            print('auto-targeted largest curved face: area=%.2f mm^2' % (best.area*100))\n"
        "    if not faces:\n"
        "        print('ERROR: no curved face found to wrap onto')\n"
        "    else:\n"
        "        embosses = host.features.embossFeatures\n"
        "        depth = {d}\n"
        "        if not {pro}:\n"
        "            depth = -depth      # NEGATIVE depth cuts, positive protrudes\n"
        "        ok = 0; noop = 0; failed = 0\n"
        "        n = sk.profiles.count\n"
        "        print('wrapping %d profile(s)...' % n)\n"
        "        for i in range(n):\n"
        "            prof = sk.profiles.item(i)\n"
        "            _b = sum(volume_of(bd) for bd in host.bRepBodies)\n"
        "            try:\n"
        "                # createInput takes EXACTLY 3 positional args:\n"
        "                # (profiles_list, faces_list, depth_ValueInput)\n"
        "                ei = embosses.createInput(\n"
        "                    [prof], faces,\n"
        "                    adsk.core.ValueInput.createByReal(depth))\n"
        "                embosses.add(ei)\n"
        "                _a = sum(volume_of(bd) for bd in host.bRepBodies)\n"
        "                if abs(_a - _b) < 1e-9:\n"
        "                    noop += 1\n"
        "                else:\n"
        "                    ok += 1\n"
        "            except Exception as _e:\n"
        "                failed += 1\n"
        "                if failed <= 3:\n"
        "                    print('  profile %d failed: %s' % (i, str(_e)[:90]))\n"
        "        print('wrap_cut done: ok=%d no-op=%d failed=%d' % (ok, noop, failed))\n"
        "        if noop:\n"
        "            print('NOTE: no-op profiles almost always fall OUTSIDE the '\n"
        "                  'face angular sector (~70-100 deg per flat sketch). '\n"
        "                  'Split the pattern into sectors and wrap each.')\n"
        "        if n == 0:\n"
        "            print('ERROR: sketch %r has no closed profile to wrap' % sk.name)\n"
        "        elif failed or not ok:\n"
        "            print('*** WARNING: only %d of %d profile(s) changed the body. ***' % (ok, n))\n"
    ).format(cn=component_name, si=sketch_index, ids=ids, bi=body_index,
             d=depth_mm / 10.0, pro=protrude)
    return _send(code)


@mcp.tool()
def project_to_surface(sketch_index: int = -1, face_tempid: int = 0,
                       component_name: str = "", body_index: int = -1) -> str:
    """Project a sketch's curves onto a face, standalone (no cut). Useful to
    check where a pattern will actually land before committing to wrap_cut.
    face_tempid 0 = auto-target the largest curved face; an id that no longer
    resolves is an ERROR. body_index limits the search to one body (-1 = all).
    The curves land in a NEW sketch, '<sketch> projected' - so afterwards pass
    wrap_cut the pattern's own sketch_index (the output gives it), not -1."""
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "cn = {cn!r}\n"
        "BI = {bi}\n"
        "host = find_component(cn)   # raises on a miss; never falls back to root\n"
        + _FACE_TARGETS +
        "if host.sketches.count == 0:\n"
        "    raise RuntimeError('no sketches to project')\n"
        "si = host.sketches.count - 1 if {si} < 0 else {si}\n"
        "sk = host.sketches.item(si)\n"
        "tid = {tid}\n"
        "faces = _mcp_faces_by_id(tid) if tid else [f for f in [_mcp_largest_curved()] if f]\n"
        "if not faces:\n"
        "    print('ERROR: no target face')\n"
        "else:\n"
        "    cnt, errs = 0, []\n"
        "    # Fusion refuses to project a sketch's curves into that same sketch.\n"
        "    out = host.sketches.add(host.xYConstructionPlane)\n"
        "    # The API takes a LIST of curves; one at a time shows which ones fail.\n"
        "    # Its return value is empty even when it worked, so count what appeared.\n"
        "    for c in list(sk.sketchCurves):\n"
        "        had = out.sketchCurves.count\n"
        "        try:\n"
        "            out.projectToSurface(faces, [c], adsk.fusion.SurfaceProjectTypes.ClosestPointSurfaceProjectType)\n"
        "            if out.sketchCurves.count > had:\n"
        "                cnt += 1\n"
        "            else:\n"
        "                errs.append('no curve was created')\n"
        "        except Exception as _e:\n"
        "            errs.append(str(_e)[:100])\n"
        "    if cnt:\n"
        "        out.name = sk.name + ' projected'\n"
        "    else:\n"
        "        out.deleteMe()\n"
        "    print('projected %d curve(s) onto face (area=%.2f mm^2)'\n"
        "          % (cnt, sum(f.area for f in faces) * 100))\n"
        "    if cnt:\n"
        "        print('they are in the new sketch %r; the pattern %r is still sketch_index=%d'\n"
        "              % (out.name, sk.name, si))\n"
        "    if errs or not cnt:\n"
        "        print('*** WARNING: %d curve(s) were NOT projected%s ***'\n"
        "              % (len(errs), ': ' + errs[0] if errs else ' - the sketch has none'))\n"
    ).format(cn=component_name, si=sketch_index, tid=face_tempid, bi=body_index)
    return _send(code)


@mcp.tool()
def construction_plane_offset(offset_mm: float, base: str = "xy",
                              component_name: str = "") -> str:
    """Create an offset construction plane from a principal plane (xy/xz/yz).
    Use this INSTEAD of raw ConstructionPlaneInput.setByPlane, which raises
    'Environment is not supported' on this build. Echoes the plane's world
    position so a unit slip is visible immediately (setByOffset takes INTERNAL
    cm - passing mm puts the plane 10x too far and embosses silently no-op)."""
    if base.lower() not in ("xy", "xz", "yz"):
        # used to fall back to XY silently while reporting the requested base
        return "ERROR: base must be 'xy', 'xz' or 'yz' (got {!r})".format(base)
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "cn = {cn!r}\n"
        "host = find_component(cn)   # raises on a miss; never falls back to root\n"
        "base = {b!r}.lower()\n"
        "planes = {{'xy': host.xYConstructionPlane,\n"
        "          'xz': host.xZConstructionPlane,\n"
        "          'yz': host.yZConstructionPlane}}\n"
        "bp = planes[base]\n"
        "ci = host.constructionPlanes.createInput()\n"
        "ci.setByOffset(bp, adsk.core.ValueInput.createByReal({off}))\n"
        "pl = host.constructionPlanes.add(ci)\n"
        "g = pl.geometry\n"
        "print('created offset plane from %s at %.3f mm' % (base, {offmm}))\n"
        "print('  world origin: (%.3f, %.3f, %.3f) mm' % (g.origin.x*10, g.origin.y*10, g.origin.z*10))\n"
        "print('  normal: (%.3f, %.3f, %.3f)' % (g.normal.x, g.normal.y, g.normal.z))\n"
    ).format(cn=component_name, b=base, off=offset_mm / 10.0, offmm=offset_mm)
    return _send(code)


@mcp.tool()
def construction_plane_tangent(angle_deg: float = 0.0, body_index: int = 0,
                               component_name: str = "") -> str:
    """Create a construction plane TANGENT to the largest curved face of any
    kind (cylinder, cone, loft, ...) at a given angle around its axis, and name
    the face it used. This is the reliable way to place sketches for
    multi-sector wraps (0/90/180/270 deg) on revolved and lofted bodies.
    Angle 0 is +X (+Y for a cylinder lying along X), counter-clockwise about
    the axis; other shapes are taken to stand upright, as the ViewCube shows them.
    Echoes world position so unit/orientation slips surface immediately.
    The plane is built from a sketch point, so each call leaves one hidden
    reference sketch named mcp_tangent_ref_<angle>deg - the plane depends on
    it, so do not delete it."""
    code = (_UP_AXIS +
        "import math\n"
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "cn = {cn!r}\n"
        "host = find_component(cn)   # raises on a miss; never falls back to root\n"
        "body = host.bRepBodies.item({bi})\n"
        "best = None\n"
        "for f in body.faces:\n"
        "    # any curved face: cylinders used to win at ANY size, so a vase with a\n"
        "    # 1 mm drain hole got its plane inside the hole\n"
        "    if 'Plane' not in type(f.geometry).__name__:\n"
        "        if best is None or f.area > best.area:\n"
        "            best = f\n"
        "if best is None:\n"
        "    print('ERROR: no curved face found')\n"
        "else:\n"
        "    th = math.radians({ang})\n"
        "    if 'Cylinder' in type(best.geometry).__name__:\n"
        "        # Go around the cylinder's OWN axis. The body's centre and +Z are\n"
        "        # only the same thing when the cylinder is upright and centred: a\n"
        "        # boss on a plate, or a lying tube, got a plane somewhere else.\n"
        "        g0 = best.geometry\n"
        "        a = (g0.axis.x, g0.axis.y, g0.axis.z)\n"
        "        _n = math.sqrt(sum(c * c for c in a)) or 1.0\n"
        "        _s = 1.0 if max(a, key=abs) > 0 else -1.0     # always about the + axis\n"
        "        a = tuple(c * _s / _n for c in a)\n"
        "        ref = (0.0, 1.0, 0.0) if abs(a[0]) > 0.9 else (1.0, 0.0, 0.0)\n"
        "        _d = sum(p * q for p, q in zip(ref, a))\n"
        "        u = tuple(p - _d * q for p, q in zip(ref, a))\n"
        "        _n = math.sqrt(sum(c * c for c in u))\n"
        "        u = tuple(c / _n for c in u)\n"
        "        v = (a[1]*u[2] - a[2]*u[1], a[2]*u[0] - a[0]*u[2], a[0]*u[1] - a[1]*u[0])\n"
        "        # the point of the axis level with the middle of the face\n"
        "        fb, o = best.boundingBox, g0.origin\n"
        "        o = (o.x, o.y, o.z)\n"
        "        mid = ((fb.minPoint.x + fb.maxPoint.x) / 2.0, (fb.minPoint.y + fb.maxPoint.y) / 2.0,\n"
        "               (fb.minPoint.z + fb.maxPoint.z) / 2.0)\n"
        "        t = sum((m - p) * q for m, p, q in zip(mid, o, a))\n"
        "        cx, cy, cz = (p + t * q for p, q in zip(o, a))\n"
        "        r = g0.radius\n"
        "        px, py, pz = (c + r * (math.cos(th) * p + math.sin(th) * q)\n"
        "                      for c, p, q in zip((cx, cy, cz), u, v))\n"
        "    else:\n"
        "        # Any other shape: shoot a level ray from the vertical axis and use the\n"
        "        # point where it leaves the wall. A guessed point beside the wall gives\n"
        "        # a plane that is tilted and at another angle.\n"
        "        def _mid(b):\n"
        "            return [(getattr(b.minPoint, q) + getattr(b.maxPoint, q)) / 2.0 for q in 'xyz']\n"
        "        _f = _mcp_plan()\n"
        "        _up = _mcp_axis(_f[2])\n"
        "        def _wall(c, a):\n"
        "            pts, c0 = adsk.core.ObjectCollection.create(), adsk.core.Point3D.create(*c)\n"
        "            hit = host.findBRepUsingRay(\n"
        "                c0, adsk.core.Vector3D.create(*_mcp_xyz(_f, (math.cos(a), math.sin(a), 0))),\n"
        "                adsk.fusion.BRepEntityTypes.BRepFaceEntityType, -1.0, False, pts)\n"
        "            return [(math.dist(pts.item(i).asArray(), c), hit.item(i), pts.item(i))\n"
        "                    for i in range(hit.count) if hit.item(i).body == body\n"
        "                    and 'Plane' not in type(hit.item(i).geometry).__name__]\n"
        "        def _own(c, a):\n"
        "            return [h for h in _wall(c, a) if h[1] == best]\n"
        "        c = _mid(best.boundingBox)\n"
        "        if not all(_own(c, th + k * math.pi / 2.0) for k in range(4)):\n"
        "            # the face goes only part of the way round, so its own middle is\n"
        "            # not the axis - use the body's\n"
        "            c = [c[k] if k == _up else v for k, v in enumerate(_mid(body.boundingBox))]\n"
        "        hits = _own(c, th) or _wall(c, th)      # a wall may be several faces\n"
        "        if not hits:\n"
        "            raise RuntimeError('no curved face at %.1f deg around the %s axis through '\n"
        "                               '(%.2f, %.2f, %.2f) mm - nothing was created'\n"
        "                               % ({ang}, 'xyz'[_up], c[0]*10, c[1]*10, c[2]*10))\n"
        "        _far, best, _p = max(hits, key=lambda h: h[0])\n"
        "        px, py, pz = _p.x, _p.y, _p.z\n"
        "    print('using the %s face, area %.1f mm^2 (face %s)' % (\n"
        "        type(best.geometry).__name__, best.area * 100.0, best.tempId))\n"
        "    sk3 = host.sketches.add(host.xYConstructionPlane)\n"
        "    pt = sk3.sketchPoints.add(adsk.core.Point3D.create(px, py, pz))\n"
        "    # The plane is defined BY this sketch point, so the sketch must stay\n"
        "    # (deleting it breaks the plane). Name and hide it so it reads as a\n"
        "    # deliberate reference rather than stray geometry.\n"
        "    try:\n"
        "        sk3.name = 'mcp_tangent_ref_%gdeg' % {ang}\n"
        "        sk3.isVisible = False\n"
        "    except Exception:\n"
        "        pass\n"
        "    ci = host.constructionPlanes.createInput()\n"
        "    try:\n"
        "        ci.setByTangentAtPoint(best, pt)\n"
        "        pl = host.constructionPlanes.add(ci)\n"
        "        g = pl.geometry\n"
        "        print('tangent plane at %.1f deg' % {ang})\n"
        "        print('  reference sketch: ' + sk3.name + ' (hidden; the plane depends on it)')\n"
        "        print('  world origin: (%.3f, %.3f, %.3f) mm' % (g.origin.x*10, g.origin.y*10, g.origin.z*10))\n"
        "        print('  normal: (%.3f, %.3f, %.3f)' % (g.normal.x, g.normal.y, g.normal.z))\n"
        "    except Exception as _e:\n"
        "        print('ERROR creating tangent plane: ' + str(_e))\n"
    ).format(cn=component_name, bi=body_index, ang=angle_deg)
    return _send(code)


@mcp.tool()
def sketch_axis_map(sketch_index: int = -1, component_name: str = "") -> str:
    """Probe a sketch's local->world axis mapping via sketchToModelSpace and
    report it. Run this BEFORE placing geometry on any offset or tangent plane -
    local axes rarely match world (e.g. XZ-plane sketch Y maps to world -Z, and
    an offset plane from YZ maps local +X to world -Z). Prints where local
    (0,0), (1,0) and (0,1) land in world mm so you can calibrate empirically."""
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "cn = {cn!r}\n"
        "host = find_component(cn)   # raises on a miss; never falls back to root\n"
        "if host.sketches.count == 0:\n"
        "    print('ERROR: no sketches')\n"
        "else:\n"
        "    si = {si}\n"
        "    sk = host.sketches.item(host.sketches.count - 1 if si < 0 else si)\n"
        "    print('sketch: ' + sk.name)\n"
        "    for label, lx, ly in (('origin (0,0)', 0.0, 0.0),\n"
        "                          ('local +X (1,0)', 1.0, 0.0),\n"
        "                          ('local +Y (0,1)', 0.0, 1.0)):\n"
        "        p = sk.sketchToModelSpace(adsk.core.Point3D.create(lx, ly, 0))\n"
        "        print('  %-16s -> world (%8.3f, %8.3f, %8.3f) mm'\n"
        "              % (label, p.x*10, p.y*10, p.z*10))\n"
        "    o = sk.sketchToModelSpace(adsk.core.Point3D.create(0,0,0))\n"
        "    xv = sk.sketchToModelSpace(adsk.core.Point3D.create(1,0,0))\n"
        "    yv = sk.sketchToModelSpace(adsk.core.Point3D.create(0,1,0))\n"
        "    def axis_of(a, b):\n"
        "        d = (b.x-a.x, b.y-a.y, b.z-a.z)\n"
        "        names = ('X','Y','Z')\n"
        "        i = max(range(3), key=lambda k: abs(d[k]))\n"
        "        return ('+' if d[i] >= 0 else '-') + names[i]\n"
        "    print('  MAPPING: local +X -> world %s ; local +Y -> world %s'\n"
        "          % (axis_of(o, xv), axis_of(o, yv)))\n"
    ).format(cn=component_name, si=sketch_index)
    return _send(code, compact=False)


@mcp.tool()
def cut_prisms(prisms: str, body_index: int = 0, component_name: str = "",
               body_name: str = "") -> str:
    """Cut MANY rectangular prisms out of a body in ONE timeline feature using
    TemporaryBRepManager. Far more robust than repeated sketch+extrude cuts: it
    needs no construction planes and no face tempIds (both of which are fragile
    here), and it survives face-splitting because nothing is re-selected.
    Hundreds of cuts complete in one operation.

    prisms: JSON list of cutters, each
      {"x":mm,"y":mm,"z":mm,"w":mm,"d":mm,"h":mm}
    where x/y/z is the CENTER and w/d/h are full sizes along X/Y/Z.
    Example: '[{"x":0,"y":0,"z":5,"w":4,"d":4,"h":20}]'

    Reports volume delta and warns on a no-op.
    """
    try:
        items = _json.loads(prisms)
        if not isinstance(items, list) or not items:
            return "ERROR: prisms must be a non-empty JSON list"
    except Exception as e:
        return "ERROR: could not parse prisms JSON: {}".format(e)
    # normalise to cm on the server side; pass as a plain numeric literal list
    cutters = []
    for p in items:
        try:
            cutters.append((float(p["x"]) / 10.0, float(p["y"]) / 10.0,
                            float(p["z"]) / 10.0, float(p["w"]) / 10.0,
                            float(p["d"]) / 10.0, float(p["h"]) / 10.0))
        except Exception as e:
            return "ERROR: bad prism entry {!r}: {}".format(p, e)
        if min(cutters[-1][3:]) <= 0:
            return "ERROR: bad prism entry {!r}: w, d and h must be > 0".format(p)

    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "cn = {cn!r}\n"
        "host = find_component(cn)   # raises on a miss; never falls back to root\n"
        "{body}"
        "def _vol():\n"
        "    # every body of the component: a cut can split the target in two\n"
        "    return sum(volume_of(b) for b in host.bRepBodies)\n"
        "_before = _vol()\n"
        "CUTTERS = {cut!r}\n"
        "# not named tbm: that is an injected helper, and ops in one batch share names\n"
        "_tmgr = adsk.fusion.TemporaryBRepManager.get()\n"
        "tool = None\n"
        "made = 0\n"
        "for (x, y, z, w, d, h) in CUTTERS:\n"
        "    try:\n"
        "        obb = adsk.core.OrientedBoundingBox3D.create(\n"
        "            adsk.core.Point3D.create(x, y, z),\n"
        "            adsk.core.Vector3D.create(1, 0, 0),\n"
        "            adsk.core.Vector3D.create(0, 1, 0),\n"
        "            w, d, h)\n"
        "        blk = _tmgr.createBox(obb)\n"
        "        if tool is None:\n"
        "            tool = blk\n"
        "        else:\n"
        "            _tmgr.booleanOperation(tool, blk,\n"
        "                adsk.fusion.BooleanTypes.UnionBooleanType)\n"
        "        made += 1\n"
        "    except Exception as _e:\n"
        "        print('*** WARNING: cutter at (%.2f, %.2f, %.2f) mm was SKIPPED: %s ***'\n"
        "              % (x*10, y*10, z*10, str(_e)[:80]))\n"
        "if tool is None:\n"
        "    print('ERROR: no cutter bodies built')\n"
        "else:\n"
        "    print('built %d of %d cutter prism(s) as one temp tool body' % (made, len(CUTTERS)))\n"
        "    bf = host.features.baseFeatures.add()\n"
        "    bf.startEdit()\n"
        "    host.bRepBodies.add(tool, bf)\n"
        "    bf.finishEdit()\n"
        "    # bRepBodies.add() returns the SOURCE body, which exists only while the\n"
        "    # base feature is being edited; finishing makes a copy with a name of its\n"
        "    # own. Looking the source's name up afterwards found the target itself\n"
        "    # (both 'Body1') or an unrelated body. bf.bodies is the real result.\n"
        "    if bf.bodies.count != 1:\n"
        "        bf.deleteMe()\n"
        "        raise RuntimeError('the cutters did not become one tool body - '\n"
        "                           'nothing was cut')\n"
        "    tool_body = bf.bodies.item(0)\n"
        "    combines = host.features.combineFeatures\n"
        "    tools_col = adsk.core.ObjectCollection.create()\n"
        "    tools_col.add(tool_body)\n"
        "    ci = combines.createInput(body, tools_col)\n"
        "    ci.operation = adsk.fusion.FeatureOperations.CutFeatureOperation\n"
        "    ci.isKeepToolBodies = False\n"
        "    try:\n"
        "        combines.add(ci)\n"
        "    except Exception:\n"
        "        bf.deleteMe()     # do not leave the tool behind as a stray solid\n"
        "        raise\n"
        "    _delta = _vol() - _before\n"
        "    print('cut_prisms done | volume delta: %+.4f cm^3 (%+.1f mm^3)'\n"
        "          % (_delta, _delta * 1000.0))\n"
        "    if abs(_delta) < 1e-9:\n"
        "        print('WARNING: volume delta ~ZERO - cutters may not intersect '\n"
        "              'the body (check coordinates and units).')\n"
    ).format(cn=component_name, body=_body_line("host", body_index, body_name), cut=cutters)
    return _send(code)


# ==========================================================================
# FILLET DIAGNOSIS
# ==========================================================================
_ASM_HINTS = {
    "ASM_BL_END_TOO_CMPLX":
        "the blend has no run-out at the edge ends. Try isTangentChain=True, or "
        "include the adjacent edges so the blend has somewhere to terminate.",
    "ASM_ABL_CAP_COMPLEX":
        "the blend cap geometry is too complex where edges meet. Reduce the "
        "radius, or fillet the meeting edges in a separate later feature.",
    "ASM_BL_CAP_COMPLEX":
        "same as ABL_CAP_COMPLEX: the end cap cannot be built. Smaller radius, "
        "or split the edge set.",
    "ASM_ABL_NO_GEOM_EE":
        "no valid blend surface exists for this edge/edge combination - usually "
        "the radius exceeds the available face width. Step the radius down.",
    "ASM_BL_UNFIN_SHEET":
        "the blend left an unfinished sheet - the surrounding faces cannot heal. "
        "Try tangent chaining, or fillet a shorter sub-chain. Where two tubes "
        "fork, the crotch is usually too tight: let the branch leave at 50-60 "
        "degrees (fusion_help('organic')).",
    "ALL_TOOL_BODY_REFERENCE_LOST":
        "a body handle went stale (typical after BaseFeature.finishEdit). "
        "Take the finished body from baseFeature.bodies.item(0) - not by name: the "
        "body gets a different name when the edit finishes.",
    "ASM_ABL_NO_GEOM_EF":
        "no blend geometry exists for this edge/face combination - the radius "
        "exceeds what the adjacent face can absorb. Step the radius down, or "
        "fillet the edge/face pair in a separate later feature.",
    "ASM_ABL_CVXTY_VIOLATION":
        "convexity changes along the edge (it goes from convex to concave), so "
        "one constant radius cannot work. Split the edge set at the inflection, "
        "or use a variable-radius fillet.",
    "ASM_BL_NO_VTX_GEOM":
        "no valid geometry at a vertex where blends meet. Fillet the edges "
        "separately, or include the whole vertex cluster so the corner can be "
        "built as one patch.",
    "ASM_BL_CHG_PT_COMPLEX_VERT":
        "a radius-change point lands on a complex vertex. Move the change point "
        "away from the vertex, or fillet with a constant radius first.",
    "ASM_BL_CANNOT_REORDER":
        "the blend cannot be reordered into the timeline at this position - it "
        "depends on geometry created later. Move the fillet later in the "
        "timeline, or roll the marker forward before adding it.",
    "ASM_INCONS_VERT_ATT":
        "inconsistent vertex attachment - the edge chain is ambiguous where "
        "several edges meet. Reduce the selection to one unambiguous chain.",
    "ASM_SELF_INTER":
        "the result would self-intersect. For a SWEEP this is usually the PATH, "
        "not the profile: the path's minimum curvature radius is smaller than "
        "the tube radius. Check with sweep_tube_check(), which reports curvature.",
    "ASM_DR_ANGLE_OR":
        "the taper is too steep for the profile. On a SWEEP it also appears when the "
        "path is a spline through points in a straight line: use a line instead "
        "(tapered_tube does).",
    "FILLET_NO_EDGE_FOUND":
        "the edge selection resolved to nothing - typically stale tempIds after "
        "an operation split faces. Re-query with list_edges / select_edges.",
    "EDGE_REFERENCE_LOST":
        "a feature's edge references no longer resolve after an upstream edit. "
        "If two features each blame the other, they are in a mutual-reference "
        "deadlock - use force_delete_feature(name), which rolls the timeline "
        "marker back before deleting (what the Fusion UI does).",
}


@mcp.tool()
def explain_fillet_error(message: str) -> str:
    """Translate a raw ACIS/ASM fillet error into an actionable cause. Fusion
    surfaces codes like ASM_BL_END_TOO_CMPLX with no guidance; this maps the
    common ones to what actually fixes them."""
    hits = [(k, v) for k, v in _ASM_HINTS.items() if k in (message or "")]
    if not hits:
        return ("No known ASM code found in that message. General fillet ladder: "
                "(1) try isTangentChain=True - a blend with no run-out at its "
                "ends often succeeds immediately once chained; (2) step the "
                "radius down; (3) include adjacent edges; (4) fillet sub-chains "
                "separately. Always verify the volume delta afterwards - a "
                "chained fillet can succeed AND silently propagate.")
    return "\n".join("{}\n  -> {}".format(k, v) for k, v in hits)


@mcp.tool()
def fillet_edges_smart(radius_mm: float, body_index: int = 0,
                       which: str = "all", min_radius_mm: float = 0.2,
                       edge_tempids: str = "", component_name: str = "",
                       body_name: str = "", pick_json: str = "") -> str:
    """Fillet that searches for a working configuration AND verifies the result.

    Say which edges with `pick_json`: the criteria of select_edges as an object,
    e.g. '{"corner": "outside", "face_pair": "z|curved", "expect": 4}'. If another
    number of edges matches, nothing is filleted. Or pass `edge_tempids` from
    select_edges; `which` (all/vertical/top) is a crude fallback. Tries tangent-chain on/off
    across descending radii, and after each success checks volume (delta vs
    0.215*r^2*L, a 90-degree edge) AND topology (faces consumed smaller than 4r^2 - an over-large
    radius eats narrow features while volume still looks fine). Overshoots roll
    back. Zero delta at every radius = the surfaces already meet tangentially
    and need no fillet, reported as a result not a failure, and nothing is
    left in the timeline. An edge_tempid that no longer resolves is an ERROR
    and nothing is filleted.

    body_name is safer than body_index. component_name: the component that owns
    the body (empty = root) - pass the same one you gave select_edges, or its
    tempIds will not resolve."""
    want = None
    if pick_json:
        if edge_tempids:
            return "ERROR: give pick_json or edge_tempids, not both"
        try:
            want = _json.loads(pick_json)
            if not isinstance(want, dict):
                raise ValueError("it must be an object, e.g. {\"corner\": \"outside\"}")
            want = _edge_criteria(want)
            if not want:
                raise ValueError("it names no criteria")
        except ValueError as e:
            return "ERROR: pick_json: {}".format(e)
    if not edge_tempids and which not in ("all", "vertical", "top"):
        return "ERROR: which must be 'all', 'vertical' or 'top' (got {!r})".format(which)
    if not (radius_mm > 0 and min_radius_mm > 0):
        # halving towards a floor of 0 never ended, hanging Fusion
        return "ERROR: radius_mm and min_radius_mm must be > 0"
    # Halve down to the floor and finish ON it. Asking for less than the floor
    # used to try nothing at all and report NO WORKING CONFIGURATION.
    floor = min(min_radius_mm, radius_mm)
    radii = []
    r = radius_mm
    while r > floor:
        radii.append(r / 10.0)
        r /= 2.0
    radii.append(floor / 10.0)
    code = _UP_AXIS + (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "host = find_component({cn!r})\n"
        "BI = {bi}\n"
        + (_NAMED_BODY.replace("{", "{{").replace("}", "}}") + (
            "_nb = _named({bn!r})\n"
            "BI = [b == _nb for b in host.bRepBodies].index(True)\n") if body_name else "") +
        "body = host.bRepBodies.item(BI)\n"
        "_u = _mcp_sides()[2]\n"
        "_high = max(_mcp_dot(body.boundingBox.minPoint, _u), _mcp_dot(body.boundingBox.maxPoint, _u))\n"
        "IDS = [int(t) for t in {ids!r}.replace(' ','').split(',') if t]\n"
        + ((_PICK_EDGES.replace("{", "{{").replace("}", "}}") +
            "IDS = [e.tempId for e, _t in _mcp_pick(body, {want!r})]\n"
            "if not IDS:\n"
            "    raise RuntimeError('no edge matches - nothing was filleted')\n") if want else "")
        + _BY_TEMP_ID +
        "unresolved = []\n"
        "for tid in IDS:\n"
        "    # only edges count: findByTempId returns faces and vertices too\n"
        "    if not any(hasattr(x, 'startVertex') for x in _mcp_by_id(body, tid)):\n"
        "        unresolved.append(tid)\n"
        "if unresolved:\n"
        "    raise RuntimeError('edge_tempids %s are not edges of %s - nothing was filleted. '\n"
        "                       'tempIds change whenever the body does: re-run select_edges.'\n"
        "                       % (unresolved, body.name))\n"
        "def pick_edges():\n"
        "    col = adsk.core.ObjectCollection.create()\n"
        "    L = 0.0\n"
        "    b = host.bRepBodies.item(BI)\n"
        "    if IDS:\n"
        "        for tid in IDS:\n"
        "            try:\n"
        "                e = b.findByTempId(tid)\n"
        "                e = e[0] if hasattr(e, '__iter__') else e\n"
        "                if e is None or e.faces.count < 2 or e.length*10 < 1e-4:\n"
        "                    continue\n"
        "                col.add(e)\n"
        "                L += e.length * 10.0\n"
        "            except Exception:\n"
        "                pass\n"
        "        return col, L\n"
        "    _sel = {w!r}\n"
        "    for e in b.edges:\n"
        "        try:\n"
        "            if e.faces.count < 2 or e.length*10 < 1e-4:\n"
        "                continue\n"
        "            sp = _mcp_dot(e.startVertex.geometry, _u)\n"
        "            ep = _mcp_dot(e.endVertex.geometry, _u)\n"
        "            vert = abs(sp - ep) > 1e-6\n"
        "            top = (abs(sp - _high) < 1e-6) and (abs(ep - _high) < 1e-6)\n"
        "            take = (_sel=='all') or (_sel=='vertical' and vert) or (_sel=='top' and top)\n"
        "            if take:\n"
        "                col.add(e)\n"
        "                L += e.length * 10.0\n"
        "        except Exception:\n"
        "            pass\n"
        "    return col, L\n"
        "# A face the fillet merely TRIMS gets a new tempId, so ids cannot tell\n"
        "# whether it was consumed: sound fillets on small parts were rejected\n"
        "# (seen live). Its entity token still resolves, unless it is gone.\n"
        "def still_there(token):\n"
        "    try:\n"
        "        return any(x.isValid for x in design.findEntityByToken(token))\n"
        "    except Exception:\n"
        "        return False\n"
        "def face_map():\n"
        "    m = {{}}\n"
        "    try:\n"
        "        b = host.bRepBodies.item(BI)\n"
        "        for f in b.faces:\n"
        "            try:\n"
        "                m[f.entityToken] = f.area * 100.0\n"
        "            except Exception:\n"
        "                pass\n"
        "    except Exception:\n"
        "        pass\n"
        "    return m\n"
        "RADII = {radii!r}     # cm, largest first\n"
        "log = []       # printed at the end, once it is known what came of it\n"
        "attempt = 0\n"
        "solved = None\n"
        "zero_delta_seen = 0\n"
        "no_edges = pick_edges()[0].count == 0\n"
        "for r in ([] if no_edges else RADII):\n"
        "    for chain in (True, False):\n"
        "        attempt += 1\n"
        "        edges, Lmm = pick_edges()\n"
        "        vol_before = sum(volume_of(b)\n"
        "                         for b in host.bRepBodies)\n"
        "        faces_before = face_map()\n"
        "        marker = design.timeline.markerPosition\n"
        "        try:\n"
        "            fil = host.features.filletFeatures\n"
        "            inp = fil.createInput()\n"
        "            inp.isRollingBallCorner = True\n"
        "            inp.addConstantRadiusEdgeSet(\n"
        "                edges, adsk.core.ValueInput.createByReal(r), chain)\n"
        "            fil.add(inp)\n"
        "            vol_after = sum(volume_of(b)\n"
        "                            for b in host.bRepBodies)\n"
        "            delta_mm3 = abs(vol_after - vol_before) * 1000.0\n"
        "            exp_mm3 = 0.215 * ((r*10.0) ** 2) * Lmm\n"
        "            gone = [(tok, a) for tok, a in faces_before.items()\n"
        "                    if not still_there(tok)]\n"
        "            thresh = 4.0 * (r*10.0) ** 2\n"
        "            eaten = [(tok, a) for tok, a in gone if a < thresh]\n"
        "            vol_sane = not (exp_mm3 > 0 and delta_mm3 > 5.0 * exp_mm3)\n"
        "            zero = delta_mm3 < 1e-6\n"
        "            topo_sane = (len(eaten) == 0)\n"
        "            log.append('attempt %d: r=%.2fmm chain=%s -> SUCCESS, delta %.2f mm^3 '\n"
        "                  '(expect ~%.2f), %d face(s) removed'\n"
        "                  % (attempt, r*10, chain, delta_mm3, exp_mm3, len(gone)))\n"
        "            if not vol_sane:\n"
        "                log.append('  *** VOLUME OVERSHOOT %.1fx - blend propagated '\n"
        "                      'beyond the selection ***' % (delta_mm3/exp_mm3))\n"
        "            if not topo_sane:\n"
        "                log.append('  *** CONSUMED %d small face(s) (areas %s mm^2, all '\n"
        "                      '< 4r^2=%.2f) - radius too big for the feature it '\n"
        "                      'landed on; it rounded that feature AWAY even though '\n"
        "                      'the volume delta looked fine ***'\n"
        "                      % (len(eaten),\n"
        "                         ', '.join('%.3f' % a for _t, a in eaten[:6]), thresh))\n"
        "            if zero:\n"
        "                zero_delta_seen += 1\n"
        "                log.append('  NOTE: ZERO volume change is a RESULT, not a '\n"
        "                      'failure - these surfaces already meet tangentially '\n"
        "                      'and need no fillet.')\n"
        "            # a zero-delta fillet used to count as solved: RESOLVED was\n"
        "            # printed and a feature that does nothing stayed behind\n"
        "            if vol_sane and topo_sane and not zero:\n"
        "                solved = (r*10, chain, delta_mm3)\n"
        "                break\n"
        "            log.append('  rolling back')\n"
        "            cur = design.timeline.markerPosition\n"
        "            for i in range(cur - 1, marker - 1, -1):\n"
        "                try:\n"
        "                    design.timeline.item(i).entity.deleteMe()\n"
        "                except Exception:\n"
        "                    pass\n"
        "        except Exception as _e:\n"
        "            log.append('attempt %d: r=%.2fmm chain=%s -> FAILED: %s'\n"
        "                  % (attempt, r*10, chain, str(_e)[:100]))\n"
        "    if solved:\n"
        "        break\n"
        "for line in log:\n"
        "    # a radius that did not fit is no failure once a smaller one did, and a\n"
        "    # batch stops at the first line that says so\n"
        "    print(line.replace('*** ', '').replace(' ***', '').replace('FAILED', 'did not build')\n"
        "          if solved else line)\n"
        "if no_edges:\n"
        "    print('ERROR: no edges selected (tempids=%s which=%s) - nothing was filleted'\n"
        "          % (IDS, {w!r}))\n"
        "elif solved:\n"
        "    print('RESOLVED: radius=%.2fmm tangent_chain=%s (volume delta %.2f mm^3)'\n"
        "          % solved)\n"
        "elif zero_delta_seen:\n"
        "    print('ALREADY TANGENT: every fillet that built changed no volume. '\n"
        "          'These surfaces already meet smoothly - no fillet is needed.')\n"
        "else:\n"
        "    print('NO WORKING CONFIGURATION down to %.2fmm.' % (RADII[-1]*10))\n"
        "    print('Next: narrow the selection with select_edges (face_pair / z '\n"
        "          'range / min_len), run fillet_preview to spot faces smaller than '\n"
        "          '4r^2, or pass the raw error to explain_fillet_error.')\n"
    ).format(bi=body_index, w=which, radii=radii, ids=edge_tempids, bn=body_name, want=want,
             cn=component_name)
    return _send(code)


_SURFACES = ("plane", "cylinder", "cone", "sphere", "torus", "nurbssurface",
             "ellipticalcylinder", "ellipticalcone")
_PICK_RANGES = ("x_min_mm", "x_max_mm", "y_min_mm", "y_max_mm", "z_min_mm", "z_max_mm",
                "min_len_mm", "max_len_mm")
_PICK_KEYS = _PICK_RANGES + ("face_pair", "corner", "direction", "touching", "gap_mm",
                             "near_mm", "expect")


def _edge_criteria(given: dict) -> dict:
    """Check what select_edges and fillet_edges_smart(pick_json) were asked for.
    Raises ValueError with a message for the caller. Returns only what was set."""
    odd = sorted(set(given) - set(_PICK_KEYS))
    if odd:
        raise ValueError("unknown edge criteria {}; use {}".format(odd, ", ".join(_PICK_KEYS)))
    want = {k: v for k, v in given.items() if v is not None and v != ""}
    for k in _PICK_RANGES + ("gap_mm",):
        if k in want:
            want[k] = _finite(want[k])
    if "face_pair" in want:
        toks = [w.strip().lower() for w in str(want["face_pair"]).split("|")]
        for w in toks:
            if w not in ("flat", "curved") and w.lstrip("+-") not in ("x", "y", "z") and (
                    not w or not any(w in s for s in _SURFACES)):
                raise ValueError(
                    "face_pair {!r}: a face is 'flat', 'curved', a direction such as 'z' or '-z' "
                    "(a flat face looking that way), or one of {}".format(w, ", ".join(_SURFACES)))
        if len(toks) > 2:
            raise ValueError("face_pair takes one or two faces, e.g. 'z|curved'")
        want["face_pair"] = toks
    if want.get("corner", "inside") not in ("inside", "outside", "smooth"):
        raise ValueError("corner must be 'inside', 'outside' or 'smooth'")
    if want.get("direction", "x") not in ("x", "y", "z"):
        raise ValueError("direction must be 'x', 'y' or 'z'")
    if "near_mm" in want:
        v = want["near_mm"]
        try:
            want["near_mm"] = _vec([float(c) for c in v.split(",")] if isinstance(v, str) else v,
                                   3, "near_mm")
        except ValueError:
            raise ValueError("near_mm must be 'x,y,z' in mm (got {!r})".format(v))
    if "expect" in want and (isinstance(want["expect"], bool) or not isinstance(want["expect"], int)
                             or want["expect"] < 1):
        raise ValueError("expect must be a whole number of edges, 1 or more")
    if "gap_mm" in want and "touching" not in want:
        raise ValueError("gap_mm belongs to touching")
    return want


# _mcp_pick(body, criteria) -> [(edge, description)], longest first (or nearest
# first). Raises when `expect` is given and another number of edges matches:
# picking 9 edges where 6 were meant used to go unnoticed until the fillet was in.
_PICK_EDGES = _EDGE_MID + (
    "import math\n"
    "def _mcp_corner(e, at):\n"
    "    # 'outside', 'inside' or 'smooth'. Fusion's convexEdges counts smooth\n"
    "    # edges as convex, so the angle between the faces is measured here.\n"
    "    if e.coEdges.count != 2:\n"
    "        return ''\n"
    "    p = adsk.core.Point3D.create(*at)\n"
    "    t = e.evaluator.getTangent(e.evaluator.getParameterAtPoint(p)[1])[1]\n"
    "    a, b = e.coEdges.item(0), e.coEdges.item(1)\n"
    "    n = a.loop.face.evaluator.getNormalAtPoint(p)[1]\n"
    "    m = b.loop.face.evaluator.getNormalAtPoint(p)[1]\n"
    "    if n.dotProduct(m) > math.cos(math.radians(3.0)):\n"
    "        return 'smooth'\n"
    "    s = n.crossProduct(t).dotProduct(m) * (-1 if a.isOpposedToEdge else 1)\n"
    "    return 'inside' if s > 0 else 'outside'\n"
    "def _mcp_on_curve(e):\n"
    "    # the middle of the edge itself; _mcp_edge_mid gives a closed edge's centre\n"
    "    ev = e.evaluator\n"
    "    _ok, a, b = ev.getParameterExtents()\n"
    "    return ev.getPointAtParameter((a + b) / 2.0)[1].asArray()\n"
    "def _mcp_face_is(f, w):\n"
    "    kind = type(f.geometry).__name__.lower()\n"
    "    if w in ('flat', 'curved'):\n"
    "        return (kind == 'plane') == (w == 'flat')\n"
    "    if w[-1] in 'xyz' and w.lstrip('+-') in ('x', 'y', 'z'):\n"
    "        if kind != 'plane':\n"
    "            return False\n"
    "        d = f.evaluator.getNormalAtPoint(f.pointOnFace)[1].asArray()['xyz'.index(w[-1])]\n"
    "        return (abs(d) if len(w) == 1 else d if w[0] == '+' else -d) > 0.9999\n"
    "    return w in kind\n"
    "def _mcp_pick(body, C):\n"
    "    other = None\n"
    "    if 'touching' in C:\n"
    "        other = [b for b in host.bRepBodies if b.name == C['touching']]\n"
    "        if len(other) != 1 or other[0].name == body.name:\n"
    "            raise RuntimeError('touching: %d other bodies are named %r. Bodies: %s' % (\n"
    "                0 if len(other) == 1 else len(other), C['touching'],\n"
    "                ', '.join(sorted(b.name for b in host.bRepBodies))))\n"
    "        other = other[0]\n"
    "    gap = C.get('gap_mm', 0.1) / 10.0\n"
    "    measure = lambda p, q: app.measureManager.measureMinimumDistance(p, q)\n"
    "    hits, kinds, skipped = [], {}, 0\n"
    "    for e in body.edges:\n"
    "        try:\n"
    "            if e.faces.count < 2 or e.length * 10 < 1e-4:\n"
    "                skipped += 1\n"
    "                continue\n"
    "            L, mid = e.length * 10.0, [v * 10.0 for v in _mcp_edge_mid(e)]\n"
    "            f, g = e.faces.item(0), e.faces.item(1)\n"
    "            pair = '|'.join(sorted(type(q.geometry).__name__ for q in (f, g)))\n"
    "            try:\n"
    "                corner = _mcp_corner(e, _mcp_on_curve(e))\n"
    "            except Exception:\n"
    "                corner = ''\n"
    "        except Exception:\n"
    "            skipped += 1\n"
    "            continue\n"
    "        kinds[(corner or 'unknown', pair)] = kinds.get((corner or 'unknown', pair), 0) + 1\n"
    "        w = C.get('face_pair')\n"
    "        if w and not (any(_mcp_face_is(q, w[0]) for q in (f, g)) if len(w) == 1 else\n"
    "                      (_mcp_face_is(f, w[0]) and _mcp_face_is(g, w[1])) or\n"
    "                      (_mcp_face_is(f, w[1]) and _mcp_face_is(g, w[0]))):\n"
    "            continue\n"
    "        if C.get('corner', corner) != corner:\n"
    "            continue\n"
    "        if any(v < C.get(k + '_min_mm', v) or v > C.get(k + '_max_mm', v)\n"
    "               for k, v in zip('xyz', mid)):\n"
    "            continue\n"
    "        if L < C.get('min_len_mm', L) or L > C.get('max_len_mm', L):\n"
    "            continue\n"
    "        if 'direction' in C:\n"
    "            if type(e.geometry).__name__ != 'Line3D':\n"
    "                continue\n"
    "            _ok, a, b = e.evaluator.getEndPoints()\n"
    "            i = 'xyz'.index(C['direction'])\n"
    "            if abs(a.asArray()[i] - b.asArray()[i]) * 10.0 < L * 0.9999:\n"
    "                continue\n"
    "        if other is not None:\n"
    "            # along its whole length, not just where it ends\n"
    "            ev = e.evaluator\n"
    "            _ok, a, b = ev.getParameterExtents()\n"
    "            if any(measure(ev.getPointAtParameter(a + (b - a) * q)[1], other).value > gap\n"
    "                   for q in (0.5, 0.03, 0.97, 0.25, 0.75)):\n"
    "                continue\n"
    "        hits.append([-L, e, 'tempId=%d len=%.2fmm mid=(%.2f, %.2f, %.2f) %s  %s' % (\n"
    "            (e.tempId, L) + tuple(mid) + (corner, pair))])\n"
    "    n = C.get('expect')\n"
    "    if 'near_mm' in C:\n"
    "        p = adsk.core.Point3D.create(*[v / 10.0 for v in C['near_mm']])\n"
    "        for h in hits:\n"
    "            h[0] = measure(p, h[1]).value\n"
    "            h[2] += '  %.2f mm away' % (h[0] * 10.0)\n"
    "    hits.sort(key=lambda h: h[0])\n"
    "    if 'near_mm' in C:\n"
    "        hits = hits[:n or 1]\n"
    "    for h in hits:\n"
    "        print(h[2])\n"
    "    print('matched %d edge(s) (%d degenerate skipped)' % (len(hits), skipped))\n"
    "    if (n is not None and len(hits) != n) or not hits:\n"
    "        print('the edges of %r: %s' % (body.name, '; '.join(\n"
    "            '%d %s %s' % (c, k[0], k[1]) for k, c in sorted(kinds.items()))))\n"
    "    if n is not None and len(hits) != n:\n"
    "        raise RuntimeError('expected %d edge(s), found %d - nothing was changed' % (n, len(hits)))\n"
    "    return [(h[1], h[2]) for h in hits]\n"
)


@mcp.tool()
def select_edges(body_index: int = 0, face_pair: str = "", z_min_mm: float = None,
                 z_max_mm: float = None, min_len_mm: float = None,
                 max_len_mm: float = None, component_name: str = "",
                 body_name: str = "", corner: str = "", x_min_mm: float = None,
                 x_max_mm: float = None, y_min_mm: float = None, y_max_mm: float = None,
                 direction: str = "", touching: str = "", gap_mm: float = None,
                 near_mm: str = "", expect: int = None) -> str:
    """Pick edges by description and return their tempIds for
    fillet_edges_smart(edge_tempids=...), with a line about each edge. An edge has
    to meet every criterion given. fillet_edges_smart(pick_json=...) takes the same
    criteria and does both in one call.

    corner: 'outside' (sticks out), 'inside' (a crease) or 'smooth' (the faces
      already flow into each other - no fillet needed).
    face_pair: the faces on both sides, in any order, e.g. 'cylinder|plane',
      'z|curved'; or one of them, 'cone'. A face is a surface type, 'flat',
      'curved', or a direction: 'z' = flat and looking up or down, '-z' = down.
    x/y/z_min_mm, _max_mm: range of the edge's MIDPOINT (a closed edge's centre).
    min_len_mm / max_len_mm: length. direction: straight and along 'x', 'y' or 'z'.
    touching: name of another body the edge lies against for its whole length,
      within gap_mm (default 0.1) - e.g. every edge that rests on the board.
    near_mm: 'x,y,z': only the nearest edge, or the `expect` nearest.
    expect: how many edges you mean. Any other number is an ERROR, with a summary
      of the body's edges. Always give it when you know it.
    body_name is safer than body_index, which shifts as bodies come and go."""
    try:
        want = _edge_criteria(dict(
            face_pair=face_pair, corner=corner, direction=direction, touching=touching,
            gap_mm=gap_mm, near_mm=near_mm, expect=expect, x_min_mm=x_min_mm, x_max_mm=x_max_mm,
            y_min_mm=y_min_mm, y_max_mm=y_max_mm, z_min_mm=z_min_mm, z_max_mm=z_max_mm,
            min_len_mm=min_len_mm, max_len_mm=max_len_mm))
    except ValueError as e:
        return "ERROR: {}".format(e)
    code = ("CN = {!r}\nBN = {!r}\nBI = {!r}\nWANT = {!r}\n".format(
        component_name, body_name, body_index, want) + (
        "design = _require_design()\n"
        "host = find_component(CN)   # raises on a miss; never falls back to root\n"
    ) + _NAMED_BODY + _PICK_EDGES + (
        "body = _named(BN) if BN else host.bRepBodies.item(BI)\n"
        "hits = _mcp_pick(body, WANT)\n"
        "print('edge_tempids=' + ','.join(str(e.tempId) for e, _t in hits))\n"
    ))
    return _send(code, compact=False)


@mcp.tool()
def fillet_preview(radius_mm: float, edge_tempids: str, body_index: int = 0,
                   component_name: str = "") -> str:
    """Report what a fillet WOULD affect before you commit it: the selected
    edges, their adjacent faces, and - critically - any adjacent face whose area
    is smaller than ~4r^2, which is the signature of a radius too big for the
    feature it lands on. That is the case where a fillet silently CONSUMES a
    small face (e.g. a 1.3 mm rim annulus) and rounds the feature away while the
    volume delta still looks reasonable. component_name: the component that
    owns the body (empty = root), as passed to select_edges."""
    R = radius_mm
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "body = find_component({cn!r}).bRepBodies.item({bi})\n"
        "ids = [int(t) for t in {ids!r}.replace(' ','').split(',') if t]\n"
        "r = {R}\n"
        "thresh = 4.0 * r * r\n"
        "print('fillet_preview: r=%.2fmm, at-risk face area threshold ~%.2f mm^2'\n"
        "      % (r, thresh))\n"
        "risky = 0\n"
        "total_len = 0.0\n"
        "for tid in ids:\n"
        "    try:\n"
        "        e = body.findByTempId(tid)\n"
        "        e = e[0] if hasattr(e, '__iter__') else e\n"
        "        if e is None or e.faces.count < 2:\n"
        "            print('  tempId=%d: MISSING or degenerate' % tid)\n"
        "            continue\n"
        "        L = e.length * 10.0\n"
        "        total_len += L\n"
        "        for k in (0, 1):\n"
        "            f = e.faces.item(k)\n"
        "            a = f.area * 100.0\n"
        "            flag = ''\n"
        "            if a < thresh:\n"
        "                flag = '  *** AT RISK: face area %.2f mm^2 < 4r^2 - this '\n"
        "                flag = (flag + 'fillet may CONSUME it entirely ***') % a\n"
        "                risky += 1\n"
        "            print('  tempId=%d len=%.2fmm face%d %s area=%.3f mm^2%s'\n"
        "                  % (tid, L, k, type(f.geometry).__name__, a, flag))\n"
        "    except Exception as _e:\n"
        "        print('  tempId=%d: error %s' % (tid, str(_e)[:60]))\n"
        "print('--')\n"
        "print('total edge length %.2f mm; expected volume change ~%.2f mm^3 (at 90 degrees)'\n"
        "      % (total_len, 0.215 * r * r * total_len))\n"
        "if risky:\n"
        "    print('WARNING: %d adjacent face(s) smaller than 4r^2. Reduce the '\n"
        "          'radius or narrow the edge selection before committing.' % risky)\n"
    ).format(bi=body_index, ids=edge_tempids, R=R, cn=component_name)
    return _send(code, compact=False)


@mcp.tool()
def force_delete_feature(feature_name: str) -> str:
    """Delete a timeline feature that refuses to go, including a MUTUAL-REFERENCE
    DEADLOCK where two fillets each report the other as the blocking failure and
    neither suppress nor deleteMe works in either order.

    Does what the Fusion UI does: rolls the timeline marker to just BEFORE the
    feature, deletes it there, then rolls forward and reports what else broke.
    This is the escape hatch for an otherwise-stuck model."""
    code = (
        "design = _require_design()\n"
        "name = {fn!r}\n"
        "tl = design.timeline\n"
        "orig = tl.markerPosition\n"
        "idx = -1\n"
        "for i in range(tl.count):\n"
        "    try:\n"
        "        if tl.item(i).name == name:\n"
        "            idx = i\n"
        "            break\n"
        "    except Exception:\n"
        "        pass\n"
        "if idx < 0:\n"
        "    print('ERROR: no timeline feature named %r' % name)\n"
        "    print('available: ' + ', '.join(\n"
        "        [tl.item(i).name for i in range(tl.count)][:40]))\n"
        "else:\n"
        "    print('found %r at timeline index %d (marker was %d)'\n"
        "          % (name, idx, orig))\n"
        "    try:\n"
        "        tl.markerPosition = idx          # roll to just BEFORE it\n"
        "        progress('rolled marker back to %d' % idx)\n"
        "    except Exception as _e:\n"
        "        print('WARN: could not roll marker: %s' % str(_e)[:70])\n"
        "    deleted = False\n"
        "    try:\n"
        "        ent = tl.item(idx).entity\n"
        "        if ent is not None:\n"
        "            deleted = ent.deleteMe() is not False   # False = refused\n"
        "            print(('deleted %r' if deleted else\n"
        "                   'deleteMe refused to delete %r') % name)\n"
        "    except Exception as _e:\n"
        "        print('delete raised even rolled back: %s' % str(_e)[:120])\n"
        "    try:\n"
        "        tl.moveToEnd()\n"
        "        progress('rolled marker forward')\n"
        "    except Exception:\n"
        "        pass\n"
        "    broken = []\n"
        "    for i in range(tl.count):\n"
        "        try:\n"
        "            it = tl.item(i)\n"
        "            hs = it.healthState\n"
        "            if hs != 0:\n"
        "                broken.append('%s(health=%s)' % (it.name, hs))\n"
        "        except Exception:\n"
        "            pass\n"
        "    print('--')\n"
        "    if not deleted:\n"
        "        print('*** FAILED: %r is still in the timeline. ***' % name)\n"
        "    print('deleted=%s; %d feature(s) now unhealthy%s'\n"
        "          % (deleted, len(broken),\n"
        "             (': ' + ', '.join(broken[:12])) if broken else ''))\n"
    ).format(fn=feature_name)
    return _send(code)


@mcp.tool()
def sweep_tube_check(path_sketch_index: int = -1, tube_radius_mm: float = 1.0,
                     samples: int = 60, component_name: str = "") -> str:
    """Check a sweep PATH before sweeping. ASM_SELF_INTER on a circular-profile
    sweep is almost always the path, not the profile: if the path's minimum
    curvature radius is smaller than the tube radius, the swept body
    self-intersects. Reports minimum curvature radius and where it occurs, every
    sharp corner where two curves meet (Fusion mitres those into a hard elbow,
    and fails if the end leg is too short for the mitre), plus the path's segment
    count and total length (a mis-chained path silently produces a short sweep)."""
    code = (
        "import math\n"
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "cn = {cn!r}\n"
        "host = find_component(cn)   # raises on a miss; never falls back to root\n"
        "si = {si}\n"
        "sk = host.sketches.item(host.sketches.count - 1 if si < 0 else si)\n"
        "R = {R}\n"
        "N = {n}\n"
        "print('path sketch: %s (%d curve(s))' % (sk.name, sk.sketchCurves.count))\n"
        "worst = None\n"
        "total = 0.0\n"
        "_cerr = []\n"
        "ends, legs = [], {{}}   # (point, direction into the curve, curve); straight lengths\n"
        "for ci in range(sk.sketchCurves.count):\n"
        "    try:\n"
        "        c = sk.sketchCurves.item(ci)\n"
        "        ev = c.geometry.evaluator if hasattr(c.geometry,'evaluator') else c.evaluator\n"
        "        ok, p0, p1 = ev.getParameterExtents()\n"
        "        try:\n"
        "            okl, L = ev.getLengthAtParameter(p0, p1)\n"
        "            total += (L * 10.0) if okl else 0.0\n"
        "            if okl and 'Line' in type(c.geometry).__name__:\n"
        "                legs[ci] = L * 10.0\n"
        "        except Exception:\n"
        "            pass\n"
        "        if not c.isConstruction:\n"
        "            _ok, _a, _b = ev.getEndPoints()\n"
        "            if _a.distanceTo(_b) > 1e-4:          # a closed curve has no ends\n"
        "                _u, _w = ev.getTangent(p0)[1], ev.getTangent(p1)[1]\n"
        "                ends.append((_a, (_u.x, _u.y, _u.z), ci))\n"
        "                ends.append((_b, (-_w.x, -_w.y, -_w.z), ci))\n"
        "        for k in range(N + 1):\n"
        "            t = p0 + (p1 - p0) * k / float(N)\n"
        "            try:\n"
        "                # returns (ok, direction, curvature in 1/cm). It used to be\n"
        "                # unpacked as two values, so EVERY sample raised and the\n"
        "                # tool reported 'could not measure' on any path.\n"
        "                okc, _cdir, curv = ev.getCurvature(t)\n"
        "            except Exception as _ce:\n"
        "                _cerr.append(str(_ce)[:80])\n"
        "                continue\n"
        "            if not okc:\n"
        "                continue\n"
        "            mag = abs(float(curv))\n"
        "            if mag and mag > 1e-9:\n"
        "                rad_mm = (1.0 / mag) * 10.0\n"
        "                if worst is None or rad_mm < worst[0]:\n"
        "                    worst = (rad_mm, ci, t)\n"
        "    except Exception as _e:\n"
        "        print('  curve %d: could not evaluate (%s)' % (ci, str(_e)[:50]))\n"
        "        _cerr.append('curve %d: %s' % (ci, str(_e)[:80]))\n"
        "print('total path length ~%.2f mm' % total)\n"
        "# Curvature says nothing about the points where two curves meet, so a 90 deg\n"
        "# corner next to one gentle arc used to be called comfortable.\n"
        "joins = []\n"
        "for e in ends:\n"
        "    for j in joins:\n"
        "        if j[0][0].distanceTo(e[0]) < 1e-4:\n"
        "            j.append(e)\n"
        "            break\n"
        "    else:\n"
        "        joins.append([e])\n"
        "free = set(j[0][2] for j in joins if len(j) == 1)\n"
        "corners, short = [], []\n"
        "for j in joins:\n"
        "    if len(j) > 2:\n"
        "        print('NOTE: %d curves meet at one point - the sweep follows only one of '\n"
        "              'them, so that point was not checked for a corner' % len(j))\n"
        "    if len(j) != 2:\n"
        "        continue\n"
        "    (_p, _u, _i), (_q, _w, _k) = j\n"
        "    _n = math.sqrt(sum(a * a for a in _u) * sum(b * b for b in _w)) or 1.0\n"
        "    turn = 180.0 - math.degrees(math.acos(max(-1.0, min(1.0,\n"
        "        sum(a * b for a, b in zip(_u, _w)) / _n))))\n"
        "    if turn <= 1.0:\n"
        "        continue\n"
        "    corners.append((turn, _i, _k, sk.sketchToModelSpace(_p)))\n"
        "    need = R * math.tan(math.radians(turn / 2.0))\n"
        "    short += [(c, legs[c], turn, need) for c in (_i, _k)\n"
        "              if c in free and c in legs and legs[c] <= need]\n"
        "if corners:\n"
        "    print('*** WARNING: %d sharp corner(s) in the path ***' % len(corners))\n"
        "    for turn, _i, _k, _p in corners:\n"
        "        print('  %.1f deg between curves %d and %d at (%.2f, %.2f, %.2f) mm'\n"
        "              % (turn, _i, _k, _p.x*10, _p.y*10, _p.z*10))\n"
        "    print('  Fusion mitres a corner into a hard elbow, it does not round it. For a '\n"
        "          'smooth tube, fillet the path with a radius above the tube radius.')\n"
        "for c, _l, turn, need in short:\n"
        "    print('*** WILL FAIL (ASM_SWEEP_INVALID_RESULT): curve %d at the end of the path '\n"
        "          'is %.2f mm long, but a %.2f mm tube needs more than %.2f mm to mitre its '\n"
        "          '%.1f deg corner. ***' % (c, _l, R, need, turn))\n"
        "if _cerr:\n"
        "    # said even when other curves were measured: 'comfortable' below then\n"
        "    # covers only part of the path\n"
        "    print('*** WARNING: curvature could not be evaluated (%d error(s), first: '\n"
        "          '%s). The path was %s. ***' % (len(_cerr), _cerr[0],\n"
        "          'NOT checked' if worst is None else 'only PARTLY checked'))\n"
        "if worst is None and _cerr:\n"
        "    pass\n"
        "elif worst is None:\n"
        "    print('no curved segments - straight lines only.')\n"
        "else:\n"
        "    print('minimum curvature radius %.3f mm (curve %d, parameter %.4f)'\n"
        "          % (worst[0], worst[1], worst[2]))\n"
        "    if worst[0] < R:\n"
        "        print('*** WILL SELF-INTERSECT: path curvature radius %.3f mm < '\n"
        "              'tube radius %.3f mm. Smooth the path near that parameter '\n"
        "              'or reduce the tube radius. ASM_SELF_INTER blames the '\n"
        "              'profile/taper, but the PATH is the cause. ***'\n"
        "              % (worst[0], R))\n"
        "    elif worst[0] < R * 1.5:\n"
        "        print('CAUTION: curvature radius only %.2fx the tube radius - '\n"
        "              'marginal.' % (worst[0] / R))\n"
        "    else:\n"
        "        print('path curvature is comfortable for a %.2f mm tube%s.'\n"
        "              % (R, ' between the sharp corners' if corners else ''))\n"
    ).format(cn=component_name, si=path_sketch_index, R=tube_radius_mm, n=max(10, samples))
    return _send(code, compact=False)


@mcp.tool()
def respline(points_json: str, sketch_index: int = -1, curve_index: int = 0,
             plane: str = "xy", component_name: str = "") -> str:
    """Give a fitted spline a NEW set of fit points, more or fewer than it has.
    points_json is a JSON list of [a,b] pairs in WORLD mm, mapped onto `plane`
    (xy/xz/yz) using measured mappings.

    The spline is edited IN PLACE: it stays the same curve, open or closed, so
    features built on it follow. A fit point held by a constraint stays where it
    is, and is reported. Only if Fusion refuses the edit is the curve replaced by
    a new one, which breaks references to it. Reports which features became
    unhealthy."""
    try:
        pts = _json.loads(points_json)
        assert isinstance(pts, list) and len(pts) >= 2
        pts = [(float(a), float(b)) for a, b in pts]
    except Exception as e:
        return "ERROR: points_json must be a JSON list of >=2 [a,b] pairs: {}".format(e)
    for i, (p, q) in enumerate(zip(pts, pts[1:])):
        if p == q:
            # Fusion accepts it, and the features on the curve then fail
            return "ERROR: points {} and {} are the same point {}".format(i, i + 1, list(p))
    if plane.lower() not in ("xy", "xz", "yz"):
        # anything else was mapped as XY without a word
        return "ERROR: plane must be 'xy', 'xz' or 'yz' (got {!r})".format(plane)
    if curve_index < 0:
        return "ERROR: curve_index must be 0 or more (got {})".format(curve_index)
    code = (
        "design = _require_design()\n"
        "root = design.rootComponent\n"
        "cn = {cn!r}\n"
        "host = find_component(cn)   # raises on a miss; never falls back to root\n"
        "si = {si}\n"
        "sk = host.sketches.item(host.sketches.count - 1 if si < 0 else si)\n"
        "PTS = {pts!r}\n"
        "PLANE = {pl!r}.lower()\n"
        "def to_sketch(a, b):\n"
        "    # measured mappings: xz -> (a, -b); yz -> (-b, a); xy -> (a, b)\n"
        "    if PLANE == 'xz':\n"
        "        return adsk.core.Point3D.create(a/10.0, -b/10.0, 0)\n"
        "    if PLANE == 'yz':\n"
        "        return adsk.core.Point3D.create(-b/10.0, a/10.0, 0)\n"
        "    return adsk.core.Point3D.create(a/10.0, b/10.0, 0)\n"
        "ci = {ci}\n"
        "old_n = sk.sketchCurves.sketchFittedSplines.count\n"
        "print('sketch %r has %d fitted spline(s)' % (sk.name, old_n))\n"
        "old = sk.sketchCurves.sketchFittedSplines.item(ci) if ci < old_n else None\n"
        "if old is None:\n"
        "    print('NOTE: curve_index %d out of range - adding a new spline' % ci)\n"
        "def _unhealthy():\n"
        "    names = []\n"
        "    try:\n"
        "        tl = design.timeline\n"
        "        for i in range(tl.count):\n"
        "            try:\n"
        "                if tl.item(i).healthState != 0:\n"
        "                    names.append(tl.item(i).name)\n"
        "            except Exception:\n"
        "                pass\n"
        "    except Exception:\n"
        "        pass\n"
        "    return names\n"
        "def _widest_gap(c):\n"
        "    # a new fit point goes where it is furthest from the existing ones\n"
        "    ev = c.geometry.evaluator\n"
        "    _ok, t0, t1 = ev.getParameterExtents()\n"
        "    ts = sorted(set([t0, t1] + [ev.getParameterAtPoint(p.geometry)[1] for p in c.fitPoints]))\n"
        "    return max((b - a, (a + b) / 2.0) for a, b in zip(ts, ts[1:]))[1]\n"
        "def _reshape(c, want):\n"
        "    while c.fitPoints.count != len(want):\n"
        "        n = c.fitPoints.count\n"
        "        if n > len(want):\n"
        "            c.fitPoints.item(n // 2).deleteMe()\n"
        "        else:\n"
        "            c.addFitPoint(_widest_gap(c))\n"
        "        if abs(c.fitPoints.count - len(want)) >= abs(n - len(want)):\n"
        "            raise RuntimeError('the number of fit points stayed at %d' % n)\n"
        "    sk.isComputeDeferred = True        # solve once, not after every point\n"
        "    try:\n"
        "        for p, w in zip(list(c.fitPoints), want):\n"
        "            g = p.geometry\n"
        "            p.move(adsk.core.Vector3D.create(w.x - g.x, w.y - g.y, w.z - g.z))\n"
        "    finally:\n"
        "        sk.isComputeDeferred = False\n"
        "    return [(i, p.geometry, w) for i, (p, w) in enumerate(zip(c.fitPoints, want))\n"
        "            if p.geometry.distanceTo(w) > 1e-4]\n"
        "WANT = [to_sketch(a, b) for a, b in PTS]\n"
        "sick = _unhealthy()\n"
        "spl = None\n"
        "if old is not None:\n"
        "    try:\n"
        "        n0 = old.fitPoints.count\n"
        "        held = _reshape(old, WANT)\n"
        "        spl = old\n"
        "        print('edited spline %d in place: %d -> %d fit points' % (ci, n0, len(WANT)))\n"
        "        if held:\n"
        "            print('*** WARNING: %d fit point(s) did not move to the position asked for - '\n"
        "                  'a constraint, a dimension or a fixed point holds them ***' % len(held))\n"
        "            for i, g, w in held:\n"
        "                print('  point %d is %.3f mm away from it' % (i, g.distanceTo(w) * 10.0))\n"
        "    except Exception as _e:\n"
        "        print('NOTE: could not edit the spline in place (%s) - replacing it with a '\n"
        "              'new one' % str(_e)[:120])\n"
        "if spl is None:\n"
        "    col = adsk.core.ObjectCollection.create()\n"
        "    for w in WANT:\n"
        "        col.add(w)\n"
        "    # New spline first: if Fusion rejects the points, the old one survives.\n"
        "    spl = sk.sketchCurves.sketchFittedSplines.add(col)\n"
        "    if spl is None:\n"
        "        raise RuntimeError('Fusion could not fit a spline through those points')\n"
        "    print('created spline with %d fit points' % len(WANT))\n"
        "    if old is not None:\n"
        "        try:\n"
        "            if old.isClosed:\n"
        "                spl.isClosed = True\n"
        "        except Exception:\n"
        "            pass\n"
        "        try:\n"
        "            old.deleteMe()\n"
        "            print('deleted old spline index %d - references to it are broken' % ci)\n"
        "        except Exception as _e:\n"
        "            print('*** WARNING: the old spline could not be deleted (%s) - the sketch '\n"
        "                  'now holds both. ***' % str(_e)[:80])\n"
        "try:\n"
        "    print('  length %.3f mm' % (spl.length * 10.0))\n"
        "except Exception:\n"
        "    pass\n"
        "broken = [n for n in _unhealthy() if n not in sick]\n"
        "print('--')\n"
        "if sick:\n"
        "    print('already unhealthy before this: ' + ', '.join(sick[:12]))\n"
        "if broken:\n"
        "    print('*** WARNING: %d downstream feature(s) became unhealthy: %s ***'\n"
        "          % (len(broken), ', '.join(broken[:12])))\n"
        "    print('Repair these, or use force_delete_feature() on anything wedged.')\n"
        "else:\n"
        "    print('no downstream feature became unhealthy')\n"
    ).format(cn=component_name, si=sketch_index, ci=curve_index, pts=pts, pl=plane)
    return _send(code, compact=False)


# ==========================================================================
# ORGANIC SHAPES
# ==========================================================================
# Generated-code head shared by the tools below. They build several features
# (sketches, planes, a sweep) for one result, so a failure half way has to take
# back everything made since _mark - and nothing else.
_ORGANIC_HEAD = (
    "import math\n"
    "design = _require_design()\n"
    "if design.designType != adsk.fusion.DesignTypes.ParametricDesignType:\n"
    "    raise RuntimeError('this tool needs a design with a timeline: turn on '\n"
    "                       'Capture Design History first')\n"
    "host = find_component(CN)   # raises on a miss; never falls back to root\n"
    "_pt = adsk.core.Point3D.create\n"
    "_real = adsk.core.ValueInput.createByReal\n"
    "_newbody = adsk.fusion.FeatureOperations.NewBodyFeatureOperation\n"
    "_mark = design.timeline.markerPosition\n"
    "def _undo(to):\n"
    "    # newest first; only what this call added\n"
    "    for i in range(design.timeline.markerPosition - 1, to - 1, -1):\n"
    "        try:\n"
    "            design.timeline.item(i).entity.deleteMe()\n"
    "        except Exception:\n"
    "            pass\n"
    "    return design.timeline.markerPosition - to\n"
    "def _why(e):\n"
    "    return ' '.join(str(e).split())[:200]\n"
    "def _gave_up(what, e):\n"
    "    left = _undo(_mark)\n"
    "    print('ERROR: %s: %s' % (what, _why(e)))\n"
    "    print('Nothing was kept.' if left <= 0 else\n"
    "          '*** WARNING: %d timeline item(s) of the attempt could not be removed ***' % left)\n"
)


def _finite(v) -> float:
    """A number from JSON. True, NaN and Infinity all pass float(), and end up
    as geometry Fusion rejects with a message about something else."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) > 1e5:
        raise ValueError("{!r} is not a usable number of mm".format(v))
    return float(v)


def _vec(v, n: int, what: str) -> tuple:
    if not isinstance(v, (list, tuple)) or len(v) != n:
        raise ValueError("{} must be {} numbers, got {!r}".format(what, n, v))
    return tuple(_finite(a) for a in v)


def _straight(pts) -> bool:
    """Do the points lie on one straight line, in order? Fusion can refuse to
    taper a spline fitted through such points (ASM_DR_ANGLE_OR), so those paths
    are drawn as a line."""
    a, b = pts[0], pts[-1]
    d = [q - p for p, q in zip(a, b)]
    n = sum(c * c for c in d) ** 0.5
    if n < 1e-6:
        return False
    last = -1e-9
    for p in pts:
        w = [q - o for o, q in zip(a, p)]
        along = sum(x * y for x, y in zip(w, d)) / n
        off = max(sum(x * x for x in w) - along * along, 0.0) ** 0.5
        if off > 1e-3 or along < last:
            return False
        last = along
    return True


@mcp.tool()
def tapered_tube(points_json: str, start_radius_mm: float, end_radius_mm: float = None,
                 name: str = "Tube", seam_dir: str = "", component_name: str = "") -> str:
    """Sweep a round tube along a smooth 3D curve, tapering evenly from
    start_radius_mm to end_radius_mm (omit for no taper) - branches, limbs,
    handles, horns, hooks. Makes ONE new body called `name`; join it to others
    with join_smooth, which also rounds the joints.

    points_json: the centre line, a JSON list of [x,y,z] points in mm (two or
    more, start first). The curve passes smoothly through them; points in a
    straight line give a straight tube.
    seam_dir: optional "x,y,z" direction. The tube's seam starts on that side.
    Point it AWAY from where another tube will join: a seam running through a
    joint can stop that joint from being rounded.

    Reports the measured end radii and the tightest bend. On failure nothing is
    left behind."""
    try:
        pts = _json.loads(points_json)
        if not isinstance(pts, list) or len(pts) < 2:
            raise ValueError("need two or more points")
        pts = [_vec(p, 3, "a point") for p in pts]
    except Exception as e:
        return "ERROR: points_json must be a JSON list of [x,y,z] points in mm: {}".format(e)
    for i, (p, q) in enumerate(zip(pts, pts[1:])):
        if sum((a - b) ** 2 for a, b in zip(p, q)) ** 0.5 < 0.01:
            return "ERROR: points {} and {} are the same point {}".format(i, i + 1, list(p))
    r0 = start_radius_mm
    r1 = r0 if end_radius_mm is None else end_radius_mm
    if not (0.05 <= r0 <= 1e4 and 0.05 <= r1 <= 1e4):
        return ("ERROR: start_radius_mm and end_radius_mm must be at least 0.05 "
                "(got {!r} and {!r})".format(start_radius_mm, end_radius_mm))
    seam = None
    if seam_dir.strip():
        try:
            seam = _vec([float(c) for c in seam_dir.strip(" []()").split(",")], 3, "seam_dir")
            if not any(seam):
                raise ValueError("it has no length")
        except Exception as e:
            return "ERROR: seam_dir must be a direction such as '0,0,1': {}".format(e)
    code = (
        "CN = {!r}\nPTS = {!r}\nR0, R1 = {!r}, {!r}\nNAME = {!r}\nSEAM = {!r}\nLINE = {!r}\n"
    ).format(component_name, pts, float(r0), float(r1), name.strip() or "Tube", seam,
             _straight(pts)) + _ORGANIC_HEAD + (
        "def _build():\n"
        "    sk = host.sketches.add(host.xYConstructionPlane)\n"
        "    sk.name = 'Path_' + NAME\n"
        "    at = [sk.modelToSketchSpace(_pt(*[v / 10.0 for v in p])) for p in PTS]\n"
        "    if LINE:\n"
        "        cur = sk.sketchCurves.sketchLines.addByTwoPoints(at[0], at[-1])\n"
        "    else:\n"
        "        col = adsk.core.ObjectCollection.create()\n"
        "        for p in at:\n"
        "            col.add(p)\n"
        "        cur = sk.sketchCurves.sketchFittedSplines.add(col)\n"
        "    if cur is None:\n"
        "        raise RuntimeError('Fusion could not draw a curve through those points')\n"
        "    pin = host.constructionPlanes.createInput()\n"
        "    pin.setByDistanceOnPath(cur, _real(0))\n"
        "    pl = host.constructionPlanes.add(pin)\n"
        "    pl.name = 'Start_' + NAME\n"
        "    ps = host.sketches.add(pl)\n"
        "    ps.name = 'Profile_' + NAME\n"
        "    start = [v / 10.0 for v in PTS[0]]\n"
        "    c0 = ps.modelToSketchSpace(_pt(*start))\n"
        "    c0.z = 0\n"
        "    r = R0 / 10.0\n"
        "    if SEAM:\n"
        "        # two half circles: the sweep's seam follows the first one's start\n"
        "        e = ps.modelToSketchSpace(_pt(*[a + b for a, b in zip(start, SEAM)]))\n"
        "        dx, dy = e.x - c0.x, e.y - c0.y\n"
        "        n = math.hypot(dx, dy)\n"
        "        if n < 0.05 * math.sqrt(sum(b * b for b in SEAM)):\n"
        "            raise RuntimeError('seam_dir points along the tube; give a direction '\n"
        "                               'square to it')\n"
        "        dx, dy = dx / n * r, dy / n * r\n"
        "        arcs = ps.sketchCurves.sketchArcs\n"
        "        arcs.addByCenterStartSweep(c0, _pt(c0.x + dx, c0.y + dy, 0), math.pi)\n"
        "        arcs.addByCenterStartSweep(c0, _pt(c0.x - dx, c0.y - dy, 0), math.pi)\n"
        "    else:\n"
        "        ps.sketchCurves.sketchCircles.addByCenterRadius(c0, r)\n"
        "    sin = host.features.sweepFeatures.createInput(\n"
        "        ps.profiles.item(0), host.features.createPath(cur, False), _newbody)\n"
        "    sin.orientation = adsk.fusion.SweepOrientationTypes.PerpendicularOrientationType\n"
        "    taper = math.atan((R1 - R0) / 10.0 / cur.length)\n"
        "    if R1 != R0:\n"
        "        sin.taperAngle = _real(taper)\n"
        "    return sk, pl, ps, cur, taper, sin\n"
        "def _bend(cur):\n"
        "    # (bend radius / tube radius there, bend radius mm, tube radius mm, point)\n"
        "    worst = None\n"
        "    if LINE:\n"
        "        return None\n"
        "    try:\n"
        "        ev = cur.worldGeometry.evaluator\n"
        "        _ok, a, b = ev.getParameterExtents()\n"
        "        for k in range(121):\n"
        "            t = a + (b - a) * k / 120.0\n"
        "            _ok, _d, curv = ev.getCurvature(t)\n"
        "            if not _ok or abs(curv) < 1e-9:\n"
        "                continue\n"
        "            gone = ev.getLengthAtParameter(a, t)[1] if k else 0.0\n"
        "            here = R0 + (R1 - R0) * gone / cur.length\n"
        "            bend = 10.0 / abs(curv)\n"
        "            if worst is None or bend / here < worst[0]:\n"
        "                p = ev.getPointAtParameter(t)[1]\n"
        "                worst = (bend / here, bend, here, (p.x * 10, p.y * 10, p.z * 10))\n"
        "    except Exception:\n"
        "        pass\n"
        "    return worst\n"
        "tube = None\n"
        "cur = None\n"
        "try:\n"
        "    sk, pl, ps, cur, taper, sin = _build()\n"
        "    tube = host.features.sweepFeatures.add(sin)\n"
        "    if tube is None or tube.bodies.count != 1:\n"
        "        raise RuntimeError('the sweep did not give one body')\n"
        "except Exception as _e:\n"
        "    tight = _bend(cur) if cur else None\n"
        "    _gave_up('could not sweep the tube', _e)\n"
        "    if tight and tight[0] < 1.05:\n"
        "        print('Cause: the curve bends too tightly. Near (%.1f, %.1f, %.1f) its bend radius is '\n"
        "              '%.2f mm, but the tube there has a radius of %.2f mm. Spread the points out, '\n"
        "              'or make the tube thinner.' % (tight[3] + (tight[1], tight[2])))\n"
        "if tube:\n"
        "    if R1 != R0:\n"
        "        # Fusion rounds the angle to the digits shown in the user's preferences\n"
        "        # (0.1 deg) when the sweep is CREATED, whatever form it is given in: a\n"
        "        # 10 to 5 mm tube ended at 5.06. Set afterwards as text it stays exact.\n"
        "        try:\n"
        "            tube.taperAngle.expression = '%.8f deg' % math.degrees(taper)\n"
        "            if tube.healthState != 0:\n"
        "                raise RuntimeError(tube.errorOrWarningMessage)\n"
        "        except Exception:\n"
        "            tube.taperAngle.value = taper     # rounded, but it builds\n"
        "    tube.name = NAME\n"
        "    body = tube.bodies.item(0)\n"
        "    body.name = NAME\n"
        "    sk.isVisible = ps.isVisible = pl.isLightBulbOn = False\n"
        "    def _end(p):\n"
        "        q = _pt(*[v / 10.0 for v in p])\n"
        "        flat = [f for f in body.faces if adsk.core.Plane.cast(f.geometry)]\n"
        "        f = min(flat, key=lambda f: f.centroid.distanceTo(q))\n"
        "        return math.sqrt(f.area * 100.0 / math.pi)\n"
        "    try:\n"
        "        ends = (_end(PTS[0]), _end(PTS[-1]))\n"
        "    except Exception:\n"
        "        ends = None\n"
        "    print('tube %r: %.2f mm long, %.1f mm^3' % (body.name, cur.length * 10.0,\n"
        "                                               volume_of(body) * 1000.0))\n"
        "    if ends is None:\n"
        "        print('*** WARNING: the end radii could not be measured ***')\n"
        "    elif max(abs(ends[0] - R0), abs(ends[1] - R1)) > 0.01:\n"
        "        print('*** WARNING: end radii are %.3f and %.3f mm, asked for %.3f and %.3f ***'\n"
        "              % (ends + (R0, R1)))\n"
        "    else:\n"
        "        print('end radii measured: %.3f and %.3f mm' % ends)\n"
        "    tight = _bend(cur)\n"
        "    if tight:\n"
        "        print('tightest bend: radius %.1f mm where the tube radius is %.2f mm, near '\n"
        "              '(%.1f, %.1f, %.1f)' % (tight[1:3] + tight[3]))\n"
        "    if tube.healthState != 0 or not body.isSolid:\n"
        "        print('*** WARNING: Fusion marks this sweep unhealthy: %s ***'\n"
        "              % _why(tube.errorOrWarningMessage))\n"
    )
    return _send(code, compact=False)


_LOFT_AXES = {          # axis: which of the three numbers is (height, width, depth)
    "up": (2, 0, 1), "x": (0, 1, 2), "y": (1, 0, 2), "z": (2, 0, 1)}


def _loft_outline(sec: dict) -> tuple:
    """One section spec -> (kind, points in mm around its centre, corner mm,
    twist): twist = (which sections it can twist with, most degrees per step), or
    None for a circle and a tip.

    Measured with two-section lofts, whose volume is exactly (2 + cos twist) / 3 of
    the untwisted one. Corners hold up to about 3/4 of half their spacing; long or
    much rounded ones less, so loft_sections follows them on the finished body. Smooth outlines are not turned but BLENDED:
    flutes keep about 90% of their depth halfway at a quarter of their repeat, 78%
    at a third, and beyond half of it they turn the other way."""
    import math as _m
    shape = sec["shape"]
    known = {"circle": {"r"}, "ellipse": {"w", "h"}, "rect": {"w", "h", "corner"},
             "fluted": {"r", "flutes", "depth"}, "smooth": {"points"},
             "polygon": {"points", "corner"}, "point": {"round"}}
    if shape not in known:
        raise ValueError("unknown shape {!r}; use one of {}".format(shape, ", ".join(sorted(known))))
    extra = set(sec) - known[shape] - {"shape", "at", "rot"}
    if extra:               # a typo would otherwise be ignored without a word
        raise ValueError("{} does not take {}; it takes {}".format(
            shape, ", ".join(sorted(map(repr, extra))), ", ".join(sorted(known[shape]))))

    def size(key, default=None, least=0.01):
        v = _finite(sec[key] if default is None else sec.get(key, default))
        if v < least:
            raise ValueError("{} must be at least {}".format(key, least))
        return v
    t = _m.radians(_finite(sec.get("rot", 0)))

    def turned(ps):
        return [(x * _m.cos(t) - y * _m.sin(t), x * _m.sin(t) + y * _m.cos(t)) for x, y in ps]
    if shape == "point":
        return "point", [], 0.0, None
    if shape == "circle":
        return "circle", [(size("r"), 0.0)], 0.0, None
    if shape == "ellipse":
        w, h = size("w"), size("h")
        if abs(w - h) < 1e-6:
            return "circle", [(w / 2, 0.0)], 0.0, None
        return "ellipse", turned([(w / 2, 0), (0, h / 2)]), 0.0, ("ellipse", 45.0)
    if shape == "rect":
        w, h, c = size("w"), size("h"), size("corner", 0.0, 0.0)
        if c >= min(w, h) / 2 - 1e-6:
            raise ValueError("corner must be less than half the shorter side")
        return ("polygon", turned([(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]),
                c, ("4 corners", 135.0 / 4))
    if shape == "fluted":
        r, depth, n = size("r"), size("depth"), sec["flutes"]
        if isinstance(n, bool) or not isinstance(n, int) or not 3 <= n <= 60:
            raise ValueError("flutes must be a whole number from 3 to 60")
        if depth >= r:
            raise ValueError("depth must be less than r")
        m = n * 8
        ring = [(r - depth / 2 + depth / 2 * _m.cos(2 * _m.pi * n * j / m), 2 * _m.pi * j / m)
                for j in range(m)]
        return "smooth", turned([(q * _m.cos(a), q * _m.sin(a)) for q, a in ring]), 0.0, (
            "{} flutes".format(n), 90.0 / n)
    ps = sec["points"]
    if not isinstance(ps, list) or not 3 <= len(ps) <= 400:
        raise ValueError("points must be a list of 3 to 400 [a,b] pairs")
    ps = [_vec(p, 2, "an outline point") for p in ps]
    if ps[0] == ps[-1]:
        ps = ps[:-1]        # closed by the tool; a doubled point breaks the curve
    if len(ps) < 3 or any(p == q for p, q in zip(ps, ps[1:] + ps[:1])):
        raise ValueError("points must be 3 or more different points, none repeated in a row")
    if shape == "smooth":
        return shape, turned(ps), 0.0, ("smooth outline", 30.0)
    return shape, turned(ps), size("corner", 0.0, 0.0), ("{} corners".format(len(ps)), 135.0 / len(ps))


@mcp.tool()
def loft_sections(sections_json: str, name: str = "Loft", axis: str = "up",
                  component_name: str = "") -> str:
    """Loft ONE smooth solid through cross-sections stacked along an axis -
    vases, pots, bottles, handles, bodies that change shape as they rise. Hollow
    it with shell_body; join it to other bodies with join_smooth.

    sections_json: a JSON list of 2 or more sections IN ORDER along the axis:
      {"at":[x,y,z], "shape":..., "rot":degrees}
    at is the section's centre in mm (centres may wander sideways). With the default
    axis "up" it is [right, back, up] and the loft stands as the ViewCube shows it; in
    a Z-up design that is x, y, z. With axis "x", "y" or "z" it is model x, y, z. Shapes:
      circle {"r"}    ellipse {"w","h"}    rect {"w","h","corner"}
      fluted {"r","flutes","depth"}: wavy outline, r at the crests
      smooth {"points":[[a,b],...]}: closed curve through points around "at"
      polygon {"points","corner"}: straight sides
      point {"round":true}: a rounded or (false) pointed tip; first or last only
    w/a run to the right and h/b to the back (axis z: X and Y; x: Y and Z; y: X and Z).
    Example: '[{"at":[0,0,0],"shape":"circle","r":25},
               {"at":[0,0,40],"shape":"fluted","r":35,"flutes":8,"depth":4,"rot":20}]'

    rot twists the shape, between neighbouring sections of the same shape. The most
    per step: fluted 90/flutes degrees, ellipse 45, rect 33, polygon 135/corners,
    smooth 30. A bigger step is refused, because Fusion would flatten the pattern
    or twist it backwards; add sections in between instead."""
    ax = axis.strip().lower()
    if ax not in _LOFT_AXES:
        return "ERROR: axis must be 'up', 'x', 'y' or 'z' (got {!r})".format(axis)
    up, wide, deep = _LOFT_AXES[ax]
    try:
        raw = _json.loads(sections_json)
        if not isinstance(raw, list) or not 2 <= len(raw) <= 60:
            raise ValueError("need 2 to 60 sections")
    except Exception as e:
        return "ERROR: sections_json must be a JSON list of sections: {}".format(e)
    secs, turns = [], []
    for i, sec in enumerate(raw):
        try:
            if not isinstance(sec, dict):
                raise ValueError("it is not an object")
            at = _vec(sec["at"], 3, "at")
            kind, ps, corner, twist = _loft_outline(sec)
            if kind == "point" and i not in (0, len(raw) - 1):
                raise ValueError("a point can only be the first or last section")
            world = []
            for a, b in ps:
                p = list(at)
                p[wide] += a
                p[deep] += b
                world.append(tuple(p))
        except KeyError as e:
            return "ERROR: section {} needs {}".format(i, e)
        except Exception as e:
            return "ERROR: section {}: {}".format(i, e)
        secs.append((kind, at, world, corner, bool(sec.get("round", True))))
        turns.append((twist, _finite(sec.get("rot", 0))))
    if sum(s[0] != "point" for s in secs) < 1:
        return "ERROR: at least one section must be an outline, not a point"
    steps = [b[1][up] - a[1][up] for a, b in zip(secs, secs[1:])]
    if min(map(abs, steps)) < 0.01 or (min(steps) < 0 < max(steps)):
        # Fusion lofts them all the same, folded back or cut short, and calls
        # the result healthy (seen live)
        return ("ERROR: sections must be in order along {}, each at a different height "
                "(got {})".format(ax if ax != "up" else "the third number of 'at', which is up",
                                  ", ".join("%g" % s[1][up] for s in secs)))
    twists = []     # i: the corners of sections i and i + 1 are turned
    for i, ((ta, ra), (tb, rb)) in enumerate(zip(turns, turns[1:])):
        step = abs(rb - ra)
        if ta is None or ta != tb or step < 1e-6:
            continue
        if step > ta[1] + 1e-6:
            return ("ERROR: sections {} and {} are turned {:g} degrees apart, too far for this "
                    "shape ({}): Fusion would flatten it between them or twist it backwards. "
                    "The most per step is {:.4g} degrees, so put {} more section(s) in "
                    "between.".format(i, i + 1, step, ta[0], ta[1], int(-(-(step - 1e-6) // ta[1])) - 1))
        if "corners" in ta[0]:
            twists.append(i)
    code = (
        "CN = {!r}\nSECS = {!r}\nNAME = {!r}\nUP = {!r}\nTWISTS = {!r}\nPLAN = {!r}\n"
    ).format(component_name, secs, name.strip() or "Loft", up, twists, ax == "up"
             ) + _ORGANIC_HEAD + _UP_AXIS + (
        "if PLAN:\n"
        "    _f = _mcp_plan()\n"
        "    UP = _mcp_axis(_f[2])\n"
        "    SECS = [(k, _mcp_xyz(_f, at), [_mcp_xyz(_f, p) for p in ps], c, r) for k, at, ps, c, r in SECS]\n"
        "_base = _mcp_plane(host, [i == UP for i in range(3)])\n"
        "def _section(i, kind, at, ps, corner):\n"
        "    pin = host.constructionPlanes.createInput()\n"
        "    pin.setByOffset(_base, _real(at[UP] / 10.0))\n"
        "    pl = host.constructionPlanes.add(pin)\n"
        "    pl.name = 'Plane_%s_%d' % (NAME, i)\n"
        "    pl.isLightBulbOn = False\n"
        "    sk = host.sketches.add(pl)\n"
        "    sk.name = 'Section_%s_%d' % (NAME, i)\n"
        "    def flat(p):\n"
        "        q = sk.modelToSketchSpace(_pt(*[v / 10.0 for v in p]))\n"
        "        if abs(q.z) > 1e-6:\n"
        "            raise RuntimeError('section %d is not on its plane' % i)\n"
        "        q.z = 0\n"
        "        return q\n"
        "    c, q = flat(at), [flat(p) for p in ps]\n"
        "    cs = sk.sketchCurves\n"
        "    if kind == 'point':\n"
        "        return sk, sk.sketchPoints.add(c)\n"
        "    if kind == 'circle':\n"
        "        cs.sketchCircles.addByCenterRadius(c, c.distanceTo(q[0]))\n"
        "    elif kind == 'ellipse':\n"
        "        cs.sketchEllipses.add(c, q[0], q[1])\n"
        "    elif kind == 'smooth':\n"
        "        col = adsk.core.ObjectCollection.create()\n"
        "        for p in q:\n"
        "            col.add(p)\n"
        "        cs.sketchFittedSplines.add(col).isClosed = True\n"
        "    else:\n"
        "        # drawing without a recalculation per line takes a quarter of the time\n"
        "        sk.isComputeDeferred = True\n"
        "        ln = [cs.sketchLines.addByTwoPoints(q[0], q[1])]\n"
        "        for p in q[2:]:\n"
        "            ln.append(cs.sketchLines.addByTwoPoints(ln[-1].endSketchPoint, p))\n"
        "        ln.append(cs.sketchLines.addByTwoPoints(ln[-1].endSketchPoint, ln[0].startSketchPoint))\n"
        "        ends = [l.startSketchPoint for l in ln]\n"
        "        if corner:\n"
        "            arcs = [cs.sketchArcs.addFillet(a, a.endSketchPoint.geometry, b,\n"
        "                                            b.startSketchPoint.geometry, corner / 10.0)\n"
        "                    for a, b in zip(ln, ln[1:] + ln[:1])]\n"
        "            ends = [p for c in arcs for p in (c.startSketchPoint, c.endSketchPoint)]\n"
        "        sk.isComputeDeferred = False\n"
        "        marks[i] = [sk.sketchToModelSpace(p.geometry) for p in ends]\n"
        "    if sk.profiles.count != 1:\n"
        "        raise RuntimeError('section %d encloses %d areas instead of 1 - does its outline '\n"
        "                           'cross itself?' % (i, sk.profiles.count))\n"
        "    return sk, sk.profiles.item(0)\n"
        "def _slipped(body):\n"
        "    # Follow the side edges of the finished body. Each one has to reach, at the\n"
        "    # next section, the corner it left; Fusion matches some to a neighbour and\n"
        "    # calls the squashed result healthy. Returns the first section it happens at.\n"
        "    sides, seen = [], {}\n"
        "    for e in body.edges:\n"
        "        ev = e.evaluator\n"
        "        za, zb = [p.asArray()[UP] for p in ev.getEndPoints()[1:]]\n"
        "        if abs(zb - za) > 1e-4:\n"
        "            ta, tb = ev.getParameterExtents()[1:]\n"
        "            sides.append((ev, za, zb, ta, tb) if za < zb else (ev, zb, za, tb, ta))\n"
        "    def corners(i):\n"
        "        if i not in seen:\n"
        "            h, seen[i] = SECS[i][1][UP] / 10.0, {}\n"
        "            for n, (ev, za, zb, a, b) in enumerate(sides):\n"
        "                if not za - 1e-4 <= h <= zb + 1e-4:\n"
        "                    continue\n"
        "                for _ in range(40):\n"
        "                    m = (a + b) / 2\n"
        "                    p = ev.getPointAtParameter(m)[1]\n"
        "                    if p.asArray()[UP] < h:\n"
        "                        a = m\n"
        "                    else:\n"
        "                        b = m\n"
        "                d, k = min((p.distanceTo(q), k) for k, q in enumerate(marks[i]))\n"
        "                seen[i][n] = k if d < 0.005 else None\n"
        "        return seen[i]\n"
        "    for i in TWISTS:\n"
        "        a, b = corners(i), corners(i + 1)\n"
        "        if (set(a.values()) != set(range(len(marks[i])))\n"
        "                or any(b.get(n) != k for n, k in a.items())):\n"
        "            return i\n"
        "    return None\n"
        "loft = None\n"
        "sks, marks = [], {}\n"
        "try:\n"
        "    lin = host.features.loftFeatures.createInput(_newbody)\n"
        "    for i, (kind, at, ps, corner, rounded) in enumerate(SECS):\n"
        "        sk, ent = _section(i, kind, at, ps, corner)\n"
        "        sks.append(sk)\n"
        "        sec = lin.loftSections.add(ent)\n"
        "        if kind == 'point' and rounded:\n"
        "            sec.setPointTangentEndCondition(_real(1.0))\n"
        "    lin.isSolid = True\n"
        "    if TWISTS:\n"
        "        # merged, rounded corners become one curve and are matched wrongly:\n"
        "        # a 40 x 20 rectangle came out misshapen from 22 degrees of twist on\n"
        "        lin.isTangentEdgesMerged = False\n"
        "    loft = host.features.loftFeatures.add(lin)\n"
        "    if loft is None or loft.bodies.count != 1:\n"
        "        raise RuntimeError('the loft did not give one body')\n"
        "    slip = _slipped(loft.bodies.item(0)) if TWISTS else None\n"
        "    if slip is not None:\n"
        "        raise RuntimeError('Fusion matched the corners of sections %d and %d wrongly, which '\n"
        "                           'squashes the shape. Twist less there: put another section '\n"
        "                           'half way between them' % (slip, slip + 1))\n"
        "except Exception as _e:\n"
        "    _gave_up('could not build the loft', _e)\n"
        "if loft:\n"
        "    loft.name = NAME\n"
        "    body = loft.bodies.item(0)\n"
        "    body.name = NAME\n"
        "    for sk in sks:\n"
        "        sk.isVisible = False\n"
        "    lo, hi = body.boundingBox.minPoint, body.boundingBox.maxPoint\n"
        "    box = [(a * 10.0, b * 10.0) for a, b in ((lo.x, hi.x), (lo.y, hi.y), (lo.z, hi.z))]\n"
        "    print('loft %r through %d sections: %.1f mm^3, %.2f x %.2f x %.2f mm'\n"
        "          % ((body.name, len(SECS), volume_of(body) * 1000.0)\n"
        "             + tuple(b - a for a, b in box)))\n"
        "    print('  x %.2f..%.2f  y %.2f..%.2f  z %.2f..%.2f'\n"
        "          % tuple(v for ab in box for v in ab))\n"
        "    if PLAN:\n"
        "        _mcp_told(_f)\n"
        "    want = sorted((SECS[0][1][UP], SECS[-1][1][UP]))\n"
        "    if abs(box[UP][0] - want[0]) > 0.05 or abs(box[UP][1] - want[1]) > 0.05:\n"
        "        print('*** WARNING: the loft runs from %.2f to %.2f mm along the axis, but the '\n"
        "              'sections from %.2f to %.2f - look at it before going on ***'\n"
        "              % (box[UP] + tuple(want)))\n"
        "    if loft.healthState != 0 or not body.isSolid:\n"
        "        print('*** WARNING: Fusion marks this loft unhealthy: %s ***'\n"
        "              % _why(loft.errorOrWarningMessage))\n"
    )
    return _send(code, compact=False)


@mcp.tool()
def join_smooth(target_body: str, tool_bodies: str, radius_mm: float,
                min_radius_mm: float = 1.0, component_name: str = "") -> str:
    """Join bodies into target_body and round every joint between them, so
    branches flow into each other instead of meeting at a hard crease. Finds the
    joints itself - no edge picking. Bodies are named, tool_bodies
    comma-separated, all in the same component and overlapping or touching.

    Each joint gets its own fillet, starting at radius_mm and stepping down to
    min_radius_mm until one fits; the radius each joint took is reported. A joint
    that takes none stays a plain join, with the reason. radius_mm=0 only joins.

    To give joints different sizes, call it more than once: first the branches to
    each other (say 5 mm), then the result to its base plate (say 10 mm). For
    joints that take a good radius, let a branch leave its parent at 50-60
    degrees, at most 0.78 of the parent's radius, its seam facing away from the
    joint (tapered_tube seam_dir)."""
    target = target_body.strip()
    tools = [t.strip() for t in tool_bodies.split(",") if t.strip()]
    if not target or not tools:
        return "ERROR: name the target_body and at least one of tool_bodies"
    if target in tools or len(set(tools)) != len(tools):
        return "ERROR: each body can be named only once"
    if not 0 <= radius_mm <= 1000 or not 0 < min_radius_mm <= 1000:
        return "ERROR: radius_mm must be from 0 to 1000, and min_radius_mm more than 0"
    radii, r = [], float(radius_mm)
    floor = min(float(min_radius_mm), r)
    while r > floor * 1.001:
        radii.append(round(r, 3))
        r *= 0.75
    if floor > 0:
        radii.append(round(floor, 3))
    if len(radii) > 25:
        return "ERROR: min_radius_mm is too small for that radius_mm; it would try {} sizes".format(len(radii))
    code = (
        "CN = {!r}\nTARGET = {!r}\nTOOLS = {!r}\nRADII = {!r}     # mm, largest first\n"
    ).format(component_name, target, tools, radii) + _ORGANIC_HEAD + _NAMED_BODY + (
        "parts = [(n, _named(n)) for n in [TARGET] + TOOLS]\n"
        "# Copies from before the join: they tell afterwards which body each face\n"
        "# came from, and so which edges are joints.\n"
        "_temp = adsk.fusion.TemporaryBRepManager.get()\n"
        "was = [(n, _temp.copy(b)) for n, b in parts]\n"
        "_room = [(c.boundingBox.minPoint.asArray(), c.boundingBox.maxPoint.asArray())\n"
        "         for _n, c in was]\n"
        "_on = adsk.fusion.PointContainment.PointOnPointContainment\n"
        "n_before = host.bRepBodies.count\n"
        "v_parts = sum(volume_of(b) for _n, b in parts)\n"
        "# A tube that starts too close to the far side of what it joins comes out there.\n"
        "# Fusion joins it all the same: a lump on the back of a wall plate.\n"
        "ends_out = []       # [tool, lowest and highest corner (cm), mm^3, a point on it]\n"
        "try:\n"
        "    for i, (n, c) in enumerate(was[1:], 1):\n"
        "        rest, whole = _temp.copy(c), volume_of(c)\n"
        "        for k, (_m, o) in enumerate(was):\n"
        "            if k != i and all(_room[k][0][q] <= _room[i][1][q] and _room[i][0][q] <= _room[k][1][q]\n"
        "                              for q in range(3)):\n"
        "                _temp.booleanOperation(rest, _temp.copy(o), adsk.fusion.BooleanTypes.DifferenceBooleanType)\n"
        "        lumps = list(rest.lumps) if rest.lumps.count > 1 else []\n"
        "        for lump in lumps:\n"
        "            lo, hi = lump.boundingBox.minPoint.asArray(), lump.boundingBox.maxPoint.asArray()\n"
        "            skin = [f for f in lump.faces if c.pointContainment(f.pointOnFace) == _on]\n"
        "            size = volume_of(lump)\n"
        "            if skin and 1e-5 < size < 0.05 * whole:\n"
        "                ends_out.append((n, lo, hi, size * 1000, max(skin, key=lambda f: f.area).pointOnFace))\n"
        "except Exception:\n"
        "    ends_out = []       # only a check: the join does not depend on it\n"
        "def _at_an_end(spot):\n"
        "    return any(all(l * 10 - 0.5 <= v <= h * 10 + 0.5 for l, v, h in zip(e[1], spot, e[2])) for e in ends_out)\n"
        "joined = False\n"
        "try:\n"
        "    col = adsk.core.ObjectCollection.create()\n"
        "    for _n, b in parts[1:]:\n"
        "        col.add(b)\n"
        "    cin = host.features.combineFeatures.createInput(parts[0][1], col)\n"
        "    cin.operation = adsk.fusion.FeatureOperations.JoinFeatureOperation\n"
        "    comb = host.features.combineFeatures.add(cin)\n"
        "    comb.name = 'Join_' + TARGET\n"
        "    apart = host.bRepBodies.count - (n_before - len(TOOLS))\n"
        "    if apart:\n"
        "        # Fusion calls this healthy and keeps the pieces as separate bodies\n"
        "        raise RuntimeError('the bodies do not all touch: joining them would leave %d '\n"
        "                           'separate pieces' % (apart + 1))\n"
        "    joined = True\n"
        "except Exception as _e:\n"
        "    _gave_up('could not join', _e)\n"
        "def _origin(face):\n"
        "    p = face.pointOnFace\n"
        "    a = p.asArray()\n"
        "    # the box first: asking a curved body costs milliseconds, and there can be\n"
        "    # a dozen bodies and a hundred faces\n"
        "    return frozenset(n for (n, c), (lo, hi) in zip(was, _room)\n"
        "                     if all(l - 1e-4 <= v <= h + 1e-4 for v, l, h in zip(a, lo, hi))\n"
        "                     and c.pointContainment(p) == _on)\n"
        "def _joint_edges():\n"
        "    # edges between faces of two DIFFERENT original bodies: [(edge, pair)]\n"
        "    b = _named(TARGET)\n"
        "    src = dict((f.tempId, _origin(f)) for f in b.faces)\n"
        "    out = []\n"
        "    for e in b.edges:\n"
        "        if e.faces.count != 2 or e.length < 1e-5:\n"
        "            continue\n"
        "        s, t = [src[f.tempId] for f in e.faces]\n"
        "        if s and t and not (s & t):\n"
        "            out.append((e, ' + '.join(sorted(['/'.join(sorted(s)), '/'.join(sorted(t))]))))\n"
        "    return out\n"
        "def _chains(edges):\n"
        "    # edges that share an end belong to one joint\n"
        "    out = []\n"
        "    for e, pair in edges:\n"
        "        ends = set(v.tempId for v in (e.startVertex, e.endVertex) if v)\n"
        "        hit = [g for g in out if g[1] & ends]\n"
        "        new = ([(e, pair)], ends)\n"
        "        for g in hit:\n"
        "            new = (g[0] + new[0], g[1] | new[1])\n"
        "            out.remove(g)\n"
        "        out.append(new)\n"
        "    return [g[0] for g in out]\n"
        "def _label(g):\n"
        "    return ', '.join(sorted(set(pair for _e, pair in g)))\n"
        "def _middle(e):\n"
        "    ev = e.evaluator\n"
        "    _ok, a, b = ev.getParameterExtents()\n"
        "    return ev.getPointAtParameter((a + b) / 2.0)[1]\n"
        "def _spot(g):\n"
        "    ms, w = [(_middle(e), e.length) for e, _p in g], sum(e.length for e, _p in g)\n"
        "    return tuple(sum(getattr(p, k) * l for p, l in ms) / w * 10.0 for k in 'xyz')\n"
        "failed = []     # (label, spot, why) of joints no radius fitted\n"
        "def _is_failed(g):\n"
        "    lab, s = _label(g), _spot(g)\n"
        "    return any(lab == f[0] and math.dist(s, f[1]) < 0.5 for f in failed)\n"
        "def _todo():\n"
        "    out = []\n"
        "    for g in _chains(_joint_edges()):\n"
        "        pairs = sorted(set(p for _e, p in g))\n"
        "        if _is_failed(g) and len(pairs) > 1:\n"
        "            # three bodies meeting: what fails as one may work pair by pair\n"
        "            for p in pairs:\n"
        "                out += _chains([x for x in g if x[1] == p])\n"
        "        else:\n"
        "            out.append(g)\n"
        "    return [g for g in out if not _is_failed(g)]\n"
        "def _has_flat(g):\n"
        "    # sorts joints between curved faces first: they have the least room. By\n"
        "    # length, since a tube's end cap often clips a corner of the joint.\n"
        "    flat = sum(e.length for e, _p in g\n"
        "               if any(adsk.core.Plane.cast(f.geometry) for f in e.faces))\n"
        "    return flat > 0.5 * sum(e.length for e, _p in g)\n"
        "def _tightest(g):\n"
        "    worst = 180.0\n"
        "    for e, _p in g:\n"
        "        ev = e.evaluator\n"
        "        _ok, a, b = ev.getParameterExtents()\n"
        "        for k in range(9):\n"
        "            p = ev.getPointAtParameter(a + (b - a) * (k + 0.5) / 9.0)[1]\n"
        "            n = [f.evaluator.getNormalAtPoint(p)[1] for f in e.faces]\n"
        "            d = n[0].x * n[1].x + n[0].y * n[1].y + n[0].z * n[1].z\n"
        "            worst = min(worst, 180.0 - math.degrees(math.acos(max(-1.0, min(1.0, d)))))\n"
        "    return worst\n"
        "def _still(token):\n"
        "    try:\n"
        "        return any(x.isValid for x in design.findEntityByToken(token))\n"
        "    except Exception:\n"
        "        return False\n"
        "def _round(g, r):\n"
        "    # -> (volume added mm^3, areas of faces it swallowed); raises if it cannot\n"
        "    v0 = volume_of(_named(TARGET))\n"
        "    small = [(f.entityToken, f.area * 100.0) for f in _named(TARGET).faces\n"
        "             if f.area * 100.0 < 4.0 * r * r and _origin(f)]\n"
        "    col = adsk.core.ObjectCollection.create()\n"
        "    for e, _p in g:\n"
        "        col.add(e)\n"
        "    fin = host.features.filletFeatures.createInput()\n"
        "    fin.isRollingBallCorner = True\n"
        "    fin.addConstantRadiusEdgeSet(col, _real(r / 10.0), True)\n"
        "    f = host.features.filletFeatures.add(fin)\n"
        "    b = _named(TARGET)\n"
        "    if f.healthState != 0 or not b.isValid or not b.isSolid:\n"
        "        raise RuntimeError(f.errorOrWarningMessage or 'the body came out broken')\n"
        "    if host.bRepBodies.count != n_before - len(TOOLS):\n"
        "        raise RuntimeError('it split the body')\n"
        "    f.name = 'Round_%s_%d' % (TARGET, len(done) + 1)\n"
        "    return (volume_of(b) - v0) * 1000.0, [a for t, a in small if not _still(t)]\n"
        "done = []\n"
        "n_joints = 0\n"
        "if joined:\n"
        "    print('joined %s into %r' % (', '.join(TOOLS), TARGET))\n"
        "    todo = _todo() if RADII else []\n"
        "    n_joints = len(todo)\n"
        "    for _turn in range(4 * n_joints + 8):\n"
        "        if not todo:\n"
        "            break\n"
        "        todo.sort(key=_has_flat)\n"
        "        g = todo[0]\n"
        "        lab, spot, edges = _label(g), _spot(g), len(g)\n"
        "        short = min(e.length for e, _p in g) * 10.0\n"
        "        try:\n"
        "            gap = _tightest(g)\n"
        "        except Exception:\n"
        "            gap = None\n"
        "        err, spare, took = None, None, None\n"
        "        for r in RADII + [None]:\n"
        "            last = r is None        # nothing fitted cleanly: the best of the rest\n"
        "            if last:\n"
        "                if spare is None:\n"
        "                    break\n"
        "                r = spare\n"
        "            here = design.timeline.markerPosition\n"
        "            try:\n"
        "                # every try changes the ids, so find this joint again\n"
        "                g = min((x for x in _todo() if _label(x) == lab),\n"
        "                        key=lambda x: math.dist(_spot(x), spot))\n"
        "                added, eaten = _round(g, r)\n"
        "                if eaten and not last:\n"
        "                    spare = spare or r\n"
        "                    raise RuntimeError('it swallowed a small face')\n"
        "                took = (r, added, eaten)\n"
        "                break\n"
        "            except Exception as _e:\n"
        "                # the code is what explain_fillet_error looks up\n"
        "                code = [w for w in _why(_e).split() if w.startswith('ASM_')]\n"
        "                err = code[0] if code else _why(_e)\n"
        "                _undo(here)\n"
        "        if took:\n"
        "            done.append(took[0])\n"
        "            print('%s: %.4g mm fillet near (%.1f, %.1f, %.1f), %+.1f mm^3%s%s' % (\n"
        "                (lab, took[0]) + spot + (took[1],\n"
        "                '' if took[0] == RADII[0] else ' - %.4g did not fit' % RADII[0],\n"
        "                '; it absorbed a face of %.3g mm^2' % max(took[2]) if took[2] else '')))\n"
        "        else:\n"
        "            failed.append((lab, spot))\n"
        "            # several pairs are tried one by one next; an end that sticks out is told below\n"
        "            if ',' not in lab and not _at_an_end(spot):\n"
        "                print('*** %s: NOT ROUNDED near (%.1f, %.1f, %.1f), nothing down to %.4g mm '\n"
        "                      'fits. Last reason: %s ***' % ((lab,) + spot + (RADII[-1], err)))\n"
        "                if gap is not None and gap < 50:\n"
        "                    print('  The gap between the two is only %.0f degrees at its tightest. If the '\n"
        "                          'tube only just touches, start it a few mm INSIDE the other body; '\n"
        "                          'otherwise let it leave at a steeper angle, 50-60 degrees.' % gap)\n"
        "                if edges > 1 and short < 3:\n"
        "                    print('  The joint is cut into %d edges, the shortest %.2f mm: a tube seam '\n"
        "                          'or another face runs through it. Turn the seam away with '\n"
        "                          'tapered_tube(seam_dir=...).' % (edges, short))\n"
        "        todo = _todo()\n"
        "    b = _named(TARGET)\n"
        "    for n, lo, hi, size, p in ends_out:\n"
        "        if b.pointContainment(p) == adsk.fusion.PointContainment.PointOutsidePointContainment:\n"
        "            continue        # the rounding took it in\n"
        "        print('*** %r comes out on the far side of what it joins, near (%.1f, %.1f, %.1f): a lump of '\n"
        "              '%.2g mm^3, %.1f x %.1f x %.1f mm. If that side has to be flat, cut it off there, or undo '\n"
        "              'the join and start %r further from it. ***' % ((n,) + tuple(\n"
        "              (l + h) * 5 for l, h in zip(lo, hi)) + (size,) + tuple(\n"
        "              (h - l) * 10 for l, h in zip(lo, hi)) + (n,)))\n"
        "    if RADII and not n_joints:\n"
        "        print('*** WARNING: no edge between the bodies was found to round ***')\n"
        "    elif RADII:\n"
        "        print('rounded %d joint(s), %d left as they are' % (len(done), len(todo) + len(\n"
        "            [f for f in failed if ',' not in f[0]])))\n"
        "    print('%r: %.1f mm^3 (parts before: %.1f), %d faces, solid %s' % (\n"
        "        b.name, volume_of(b) * 1000.0, v_parts * 1000.0, b.faces.count, b.isSolid))\n"
    )
    return _send(code, compact=False)


# plane: which of the three numbers a and b are, and along which one the solid grows.
# 'ground' counts [right, back, up]; the generated code turns that into model x, y, z.
_OUTLINE_PLANES = {"ground": (0, 1, 2), "xy": (0, 1, 2), "xz": (0, 2, 1), "yz": (1, 2, 0)}


def _outline(spec, scale: float = 1.0) -> dict:
    """An outline as the caller writes it -> {"circle": (centre, r)}, {"closed":
    points} for one smooth closed curve, or {"v": corners, "s": segments}, where
    segment i runs from corner i to the next one: ("line",), ("arc", middle) or
    ("curve", points between, tangent at its start, tangent at its end). In mm."""
    import math as _m

    def pt(v, what="a point"):
        return tuple(c * scale for c in _vec(v, 2, what))

    def size(v, what):
        v = _finite(v) * scale
        if v < 0.01:
            raise ValueError("{} must be at least 0.01 mm".format(what))
        return v
    if isinstance(spec, dict):
        shape = next((k for k in ("circle", "rect", "slot", "smooth") if k in spec), None)
        extra = {"rect": {"corner"}, "slot": {"width"}}.get(shape, set())
        if shape is None or set(spec) - {shape} - extra:
            raise ValueError("a whole shape is one of {{\"circle\": [a,b,r]}}, {{\"rect\": [a0,b0,a1,b1], "
                             "\"corner\": r}}, {{\"slot\": [a0,b0,a1,b1], \"width\": w}}, "
                             "{{\"smooth\": [[a,b],...]}} (got {})".format(sorted(spec)))
        if shape == "circle":
            a, b, r = _vec(spec["circle"], 3, "circle")
            return {"circle": (pt([a, b]), size(r, "the radius"))}
        if shape == "smooth":
            ps = [pt(p) for p in spec["smooth"]]
            if len(ps) > 1 and _m.dist(ps[0], ps[-1]) < 1e-6:
                ps.pop()                        # it closes itself
            if len(ps) < 3:
                raise ValueError("smooth needs at least 3 points")
            return {"closed": ps}
        a0, b0, a1, b1 = _vec(spec[shape], 4, shape)
        if shape == "rect":
            r = _finite(spec.get("corner", 0))
            return _outline([[a0, b0, r], [a1, b0, r], [a1, b1, r], [a0, b1, r]], scale)
        w, n = _finite(spec.get("width", 0)) / 2, _m.dist((a0, b0), (a1, b1))
        if w <= 0 or n <= 0:
            raise ValueError("a slot needs a width and two different ends")
        u, v = (a1 - a0) / n * w, (b1 - b0) / n * w
        return _outline([[a0 + v, b0 - u], [a1 + v, b1 - u],
                         {"arc": [[a1 + u, b1 + v], [a1 - v, b1 + u]]}, [a0 - v, b0 + u],
                         {"arc": [[a0 - u, b0 - v], [a0 + v, b0 - u]]}], scale)
    if not isinstance(spec, list) or not 2 <= len(spec) <= 2000:
        raise ValueError("an outline is a list of 2 to 2000 steps, or a whole shape")
    pts, radii, how = [], [], []                # how[i]: the way INTO corner i
    for i, it in enumerate(spec):
        what = "step {}".format(i)
        if isinstance(it, list):
            if len(it) not in (2, 3):
                raise ValueError("{}: a corner is [a, b] or [a, b, radius]".format(what))
            pts.append(pt(it[:2], what))
            radii.append(_finite(it[2]) * scale if len(it) == 3 else 0.0)
            how.append(("line",))
        elif isinstance(it, dict) and set(it) == {"arc"} and i:
            if not isinstance(it["arc"], list) or len(it["arc"]) != 2:
                raise ValueError("{}: arc is [[a,b] on the way, [a,b] at the end]".format(what))
            mid, end = (pt(q, what) for q in it["arc"])
            pts.append(end)
            radii.append(0.0)
            how.append(("arc", mid))
        elif isinstance(it, dict) and "curve" in it and not set(it) - {"curve", "tangent"} and i:
            ps = [pt(q, what) for q in it["curve"]]
            tan = it.get("tangent", "")
            if len(ps) < 2 or tan not in ("", "start", "end", "both"):
                raise ValueError("{}: curve needs 2 or more points, and tangent is 'start', "
                                 "'end' or 'both'".format(what))
            pts.append(ps[-1])
            radii.append(0.0)
            how.append(("curve", ps[:-1], tan in ("start", "both"), tan in ("end", "both")))
        else:
            raise ValueError("{}: a step is [a, b], [a, b, radius], {{\"arc\": [[a,b],[a,b]]}} or "
                             "{{\"curve\": [[a,b],...]}}; the first one is a corner".format(what))
    if _m.dist(pts[0], pts[-1]) < 1e-6:         # it came back by itself
        how[0] = how.pop()
        radii[0] = max(radii[0], radii.pop())
        pts.pop()
    n = len(pts)
    if n < 2 or (n == 2 and how[0] == how[1] == ("line",)):
        raise ValueError("the outline encloses nothing")
    for i in range(n):
        if _m.dist(pts[i - 1], pts[i]) < 1e-6:
            raise ValueError("two steps in a row end at the same point ({:g}, {:g})".format(*pts[i]))
    # round the corners: a tangent arc between two straight lines
    cut, arcs = [0.0] * n, [None] * n
    for i, r in enumerate(radii):
        if r < 0 or (r and not (how[i][0] == how[(i + 1) % n][0] == "line")):
            raise ValueError("a corner radius must be positive and between two straight lines")
        if r:
            p, a, b = pts[i], pts[i - 1], pts[(i + 1) % n]
            u, v = ([(q - o) / _m.dist(p, e) for q, o in zip(e, p)] for e in (a, b))
            half = _m.acos(max(-1.0, min(1.0, u[0] * v[0] + u[1] * v[1]))) / 2
            if half > _m.pi / 2 - 1e-4:
                continue                        # straight on: nothing to round
            if half < 1e-3:
                raise ValueError("the corner at ({:g}, {:g}) folds back on itself".format(*p))
            cut[i] = r / _m.tan(half)
            s = [c + d for c, d in zip(u, v)]
            k = (r / _m.sin(half) - r) / _m.hypot(*s)
            arcs[i] = tuple([o + d * cut[i] for o, d in zip(p, w)] for w in (u, v)) + (
                [o + d * k for o, d in zip(p, s)],)
    for i in range(n):
        gap = _m.dist(pts[i - 1], pts[i]) - cut[i - 1] - cut[i]
        if gap < -1e-6:
            raise ValueError("the corner radii at ({:g}, {:g}) and ({:g}, {:g}) need {:.2f} mm more "
                             "than the side between them has".format(*(pts[i - 1] + pts[i] + (-gap,))))
    v, s = [], []
    for i in range(n):
        if arcs[i]:
            v += [tuple(arcs[i][0]), tuple(arcs[i][1])]
            s.append(("arc", tuple(arcs[i][2])))
        else:
            v.append(pts[i])
        s.append(how[(i + 1) % n])
    # radii that use up a whole side leave a line of no length: drop it
    keep = [i for i in range(len(v)) if not (s[i] == ("line",)
                                            and _m.dist(v[i], v[(i + 1) % len(v)]) < 1e-6)]
    return {"v": [v[i] for i in keep], "s": [s[i] for i in keep]}


@mcp.tool()
def extrude_profile(outline_json: str, distance: float | str, name: str = "Part",
                    operation: str = "new", plane: str = "ground", offset: float | str = 0.0,
                    holes_json: str = "", target_body: str = "", symmetric: bool = False,
                    units: str = "mm", component_name: str = "", repeat_json: str = "") -> str:
    """Draw an outline from lines, arcs and curves and extrude it: the start of
    most parts. The result is measured, and nothing is kept if it is not right.

    plane: 'ground' (the default) lays the outline flat, seen from above as the
    ViewCube shows it: [a,b] = [right, back], growing upwards. In a Z-up design that is
    'xy'. Or a model plane: 'xy' [x,y], 'xz' [x,z] or 'yz' [y,z].

    outline_json: the steps around the shape. It starts with a corner and closes itself.
      [a, b]                     straight to this corner
      [a, b, radius]             the same, with the corner rounded
      {"arc": [[a,b], [a,b]]}    an arc: a point on the way, then its end
      {"curve": [[a,b], ...]}    a smooth curve through points, up to its end; add
                                 "tangent": "start", "end" or "both" to make it run
                                 smoothly into the line before / after it
    or one whole shape: {"circle": [a,b,r]}, {"rect": [a0,b0,a1,b1], "corner": r},
    {"slot": [a0,b0,a1,b1], "width": w}, {"smooth": [[a,b],...]} (a closed curve).
    holes_json: a list of outlines to leave open.
    repeat_json: more copies of all that, each moved by [a,b], in the same feature:
      posts, vents, a pattern of holes. '[[76,0],[0,46],[76,46]]' makes four.

    distance: a number, an expression such as "hook_width" or "wall * 2" (stays
      linked to the parameter), or "all" to cut right through. It runs up (on a
      model plane: along the third axis), + or -, starting at `offset` (a number or an
      expression); symmetric=True: half to each side.
    operation: 'new' body called `name`; or 'join', 'cut', 'intersect' with
      target_body, which leaves every other body alone.
    units: 'mm' or 'in', for all the numbers here."""
    if operation not in ("new", "join", "cut", "intersect"):
        return "ERROR: operation must be 'new', 'join', 'cut' or 'intersect'"
    if (operation == "new") == bool(target_body):
        return ("ERROR: a new body takes no target_body" if target_body else
                "ERROR: {} needs target_body, the name of the body to change".format(operation))
    if plane.lower() not in _OUTLINE_PLANES:
        return "ERROR: plane must be 'ground', 'xy', 'xz' or 'yz' (got {!r})".format(plane)
    if units not in ("mm", "in"):
        return "ERROR: units must be 'mm' or 'in'"
    scale = 25.4 if units == "in" else 1.0
    ia, ib, up = _OUTLINE_PLANES[plane.lower()]
    loops = []
    try:
        specs = [("outline_json", _json.loads(outline_json))]
        if holes_json:
            holes = _json.loads(holes_json)
            if not isinstance(holes, list) or len(holes) > 500:
                raise ValueError("holes_json must be a list of up to 500 outlines")
            specs += [("hole {}".format(i), h) for i, h in enumerate(holes)]
        for what, spec in specs:
            try:
                loops.append(_outline(spec, scale))
            except (ValueError, TypeError) as e:
                raise ValueError("{}: {}".format(what, e))
        def length(v, what):
            # a number in mm, or an expression for Fusion
            try:
                return _finite(float(v)) * scale
            except ValueError:
                if not isinstance(v, str):
                    raise
                if not v.strip():
                    raise ValueError(what + " is empty")
                return v.strip()
        offset, dist = length(offset, "offset"), length(distance, "distance")
        if not isinstance(dist, str) and abs(dist) < 0.001:
            raise ValueError("distance must not be 0")
        shifts = [(0.0, 0.0)]
        if repeat_json.strip():
            more = _json.loads(repeat_json)
            if not isinstance(more, list) or not 0 < len(more) <= 500:
                raise ValueError("repeat_json must be a list of up to 500 moves, [[a, b], ...]")
            shifts += [tuple(c * scale for c in _vec(q, 2, "a move in repeat_json")) for q in more]
            if len(set(shifts)) != len(shifts):
                raise ValueError("repeat_json: two copies would lie on each other ([0, 0] is the outline "
                                 "itself)")
        if dist == "all" and operation != "cut":
            raise ValueError("distance 'all' is for cuts")
    except (ValueError, TypeError) as e:
        return "ERROR: {}".format(e)

    def placed(lp, da, db):
        def world(q):
            w = [0.0, 0.0, 0.0]
            w[ia], w[ib] = q[0] + da, q[1] + db
            return tuple(w)
        if "circle" in lp:
            return {"circle": (world(lp["circle"][0]), lp["circle"][1])}
        if "closed" in lp:
            return {"closed": [world(q) for q in lp["closed"]]}
        return {"v": [world(q) for q in lp["v"]],
                "s": [("arc", world(s[1])) if s[0] == "arc" else
                      ("curve", [world(q) for q in s[1]], s[2], s[3]) if s[0] == "curve" else s
                      for s in lp["s"]]}
    loops = [placed(lp, da, db) for da, db in shifts for lp in loops]
    name = name.strip() or "Part"
    if operation != "new" and name == "Part":
        name = "{}_{}".format(operation.capitalize(), target_body.strip())
    code = (
        "CN = {!r}\nLOOPS = {!r}\nDIST = {!r}\nNAME = {!r}\nOP = {!r}\nTARGET = {!r}\n"
        "OFFSET = {!r}\nUP = {!r}\nSYMMETRIC = {!r}\nPLAN = {!r}\nCOPIES = {!r}\n"
    ).format(component_name, loops, dist, name, operation, target_body.strip(),
             offset, up, bool(symmetric), plane.lower() == "ground", len(shifts)
             ) + _ORGANIC_HEAD + _NAMED_BODY + _UP_AXIS + (
        "_f = _mcp_plan() if PLAN else tuple(tuple(int(i == k) for i in range(3)) for k in range(3))\n"
        "_along = _f[2] if PLAN else _f[UP]\n"
        "SIGN = sum(_along)          # -1 only where up is a minus axis\n"
        "target = _named(TARGET) if TARGET else None\n"
        "for _what, _v in (('distance', DIST), ('offset', OFFSET)):\n"
        "    if isinstance(_v, str) and (_what, _v) != ('distance', 'all') and (\n"
        "            not design.unitsManager.isValidExpression(_v, 'mm')):\n"
        "        raise RuntimeError('%s %r is neither a number nor an expression Fusion knows. '\n"
        "                           'Parameters: %s' % (_what, _v, ', '.join(\n"
        "                           p.name for p in design.userParameters) or 'none'))\n"
        "def _run(v, way):\n"
        "    # a length along the model axis, still linked when it is an expression\n"
        "    return (adsk.core.ValueInput.createByString(v if way > 0 else '-(%s)' % v)\n"
        "            if isinstance(v, str) else _real(v * way / 10.0))\n"
        "def _draw(sk):\n"
        "    def flat(p):\n"
        "        q = sk.modelToSketchSpace(_pt(*[v / 10.0 for v in _mcp_xyz(_f, p)]))\n"
        "        if abs(q.z) > 1e-6:\n"
        "            raise RuntimeError('the outline is not on its plane')\n"
        "        q.z = 0\n"
        "        return q\n"
        "    def curve(items):\n"
        "        col = adsk.core.ObjectCollection.create()\n"
        "        for q in items:\n"
        "            col.add(q)\n"
        "        return cs.sketchFittedSplines.add(col)\n"
        "    cs, smooth, held = sk.sketchCurves, [], []\n"
        "    sk.isComputeDeferred = True\n"
        "    for loop in LOOPS:\n"
        "        if 'circle' in loop:\n"
        "            cs.sketchCircles.addByCenterRadius(flat(loop['circle'][0]), loop['circle'][1] / 10.0)\n"
        "            continue\n"
        "        if 'closed' in loop:\n"
        "            curve([flat(p) for p in loop['closed']]).isClosed = True\n"
        "            continue\n"
        "        # shared corner points: ends that merely lie on each other can leave the\n"
        "        # outline open\n"
        "        at = [sk.sketchPoints.add(flat(p)) for p in loop['v']]\n"
        "        held += at\n"
        "        drawn = []\n"
        "        for i, s in enumerate(loop['s']):\n"
        "            a, b = at[i], at[(i + 1) % len(at)]\n"
        "            if s[0] == 'line':\n"
        "                drawn.append(cs.sketchLines.addByTwoPoints(a, b))\n"
        "            elif s[0] == 'arc':\n"
        "                drawn.append(cs.sketchArcs.addByThreePoints(a, flat(s[1]), b))\n"
        "            else:\n"
        "                c = curve([a] + [flat(p) for p in s[1]] + [b])\n"
        "                held += list(c.fitPoints)\n"
        "                drawn.append(c)\n"
        "        for i, s in enumerate(loop['s']):\n"
        "            if s[0] == 'curve':\n"
        "                smooth += [(drawn[i], drawn[i - 1])] if s[2] else []\n"
        "                smooth += [(drawn[i], drawn[(i + 1) % len(drawn)])] if s[3] else []\n"
        "    sk.isComputeDeferred = False\n"
        "    # hold every point, so that nothing moves when the ends are made tangent\n"
        "    for p in held:\n"
        "        p.isFixed = True\n"
        "    for c, d in smooth:\n"
        "        sk.geometricConstraints.addTangent(c, d)\n"
        "    n, each = len(LOOPS), len(LOOPS) // COPIES\n"
        "    full = [p for p in sk.profiles if p.profileLoops.count == each]\n"
        "    if sk.profiles.count != n or len(full) != COPIES:\n"
        "        raise RuntimeError('the outline encloses %d areas instead of %d - does it cross '\n"
        "                           'itself%s%s?' % (sk.profiles.count, n, ', or does a hole reach over '\n"
        "                           'its edge or another hole' if each > 1 else '',\n"
        "                           ', or do two copies overlap' if COPIES > 1 else ''))\n"
        "    return full\n"
        "ext = None\n"
        "try:\n"
        "    n0 = host.bRepBodies.count\n"
        "    names0 = [b.name for b in host.bRepBodies]\n"
        "    v0 = volume_of(target) if target else 0.0\n"
        "    sk = host.sketches.add(_mcp_plane(host, _along))\n"
        "    sk.name = 'Outline_' + NAME\n"
        "    prof = _draw(sk)\n"
        "    area = sum(p.areaProperties().area for p in prof)\n"
        "    if COPIES > 1:\n"
        "        every = adsk.core.ObjectCollection.create()\n"
        "        for p in prof:\n"
        "            every.add(p)\n"
        "    else:\n"
        "        every = prof[0]\n"
        "    ops = adsk.fusion.FeatureOperations\n"
        "    ein = host.features.extrudeFeatures.createInput(every, {\n"
        "        'new': ops.NewBodyFeatureOperation, 'join': ops.JoinFeatureOperation,\n"
        "        'cut': ops.CutFeatureOperation, 'intersect': ops.IntersectFeatureOperation}[OP])\n"
        "    if OFFSET:\n"
        "        ein.startExtent = adsk.fusion.OffsetStartDefinition.create(_run(OFFSET, SIGN))\n"
        "    if DIST == 'all':\n"
        "        # setAllExtent(Symmetric) cuts one side of the plane only, and is healthy\n"
        "        through = adsk.fusion.ThroughAllExtentDefinition.create\n"
        "        ein.setTwoSidesExtent(through(), through())\n"
        "    else:\n"
        "        far = _run(DIST, 1 if SYMMETRIC else SIGN)\n"
        "        if SYMMETRIC:\n"
        "            ein.setSymmetricExtent(far, True)\n"
        "        else:\n"
        "            ein.setDistanceExtent(False, far)\n"
        "    if target:\n"
        "        ein.participantBodies = [target]\n"
        "    ext = host.features.extrudeFeatures.add(ein)\n"
        "    ext.name = NAME\n"
        "    more = host.bRepBodies.count - n0\n"
        "    if OP == 'new':\n"
        "        if ext.healthState != 0 or more != COPIES:\n"
        "            raise RuntimeError(_why(ext.errorOrWarningMessage) or (\n"
        "                'no single body came out' if COPIES == 1 else '%d bodies came out' % more))\n"
        "        mine = [ext.bodies.item(i) for i in range(COPIES)]\n"
        "        body = mine[0]\n"
        "        for i, b in enumerate(mine):\n"
        "            b.name = NAME if not i else '%s %d' % (NAME, i + 1)\n"
        "        made = sum(volume_of(b) for b in mine)\n"
        "        tall = (abs(DIST) / 10.0 if not isinstance(DIST, str) else\n"
        "                abs(design.unitsManager.evaluateExpression(DIST, 'mm')))\n"
        "        if abs(made - area * tall) > 1e-3 * area * tall:\n"
        "            raise RuntimeError('the body has %.1f mm^3 where the outline gives %.1f'\n"
        "                               % (made * 1000, area * tall * 1000))\n"
        "    else:\n"
        "        body = _named(TARGET)\n"
        "        # a cut can leave several pieces; what is gone is what none of them has\n"
        "        mine = [b for b in host.bRepBodies if b.name == TARGET or b.name not in names0]\n"
        "        change = sum(volume_of(b) for b in mine) - v0\n"
        "        if OP == 'join' and (more or body.lumps.count != 1):\n"
        "            # healthy to Fusion, which leaves the new part as a loose body\n"
        "            raise RuntimeError('the outline does not touch %r, so there is nothing to '\n"
        "                               'join it to' % TARGET)\n"
        "        if OP != 'join' and not more and abs(change) < 1e-9:\n"
        "            raise RuntimeError('the outline does not reach into %r: nothing would be cut' % TARGET)\n"
        "        if ext.healthState != 0:\n"
        "            raise RuntimeError(_why(ext.errorOrWarningMessage))\n"
        "except Exception as _e:\n"
        "    _gave_up('could not extrude %r' % NAME, _e)\n"
        "    ext = None\n"
        "if ext:\n"
        "    sk.isVisible = False\n"
        "    lo, hi = [q.asArray() for q in (body.boundingBox.minPoint, body.boundingBox.maxPoint)]\n"
        "    if OP == 'new':\n"
        "        print('new body %r: %.1f mm^3' % (body.name, volume_of(body) * 1000) if COPIES == 1 else\n"
        "              '%d new bodies, %s: %.1f mm^3 each' % (COPIES, ', '.join(\n"
        "              repr(b.name) for b in mine), made * 1000 / COPIES))\n"
        "    else:\n"
        "        print('%s %r%s: %r changed by %+.1f mm^3, now %.1f mm^3' % (\n"
        "              OP, NAME, ' x %d' % COPIES if COPIES > 1 else '', body.name, change * 1000,\n"
        "              volume_of(body) * 1000))\n"
        "        if OP == 'join' and abs(change) < 1e-9:\n"
        "            print('*** WARNING: %r lies completely inside %r - joining it changed nothing ***'\n"
        "                  % (NAME, TARGET))\n"
        "        if more > 0:\n"
        "            print('NOTE: this split %r into %d bodies: %s' % (TARGET, more + 1, ', '.join(\n"
        "                  '%r %.1f mm^3' % (b.name, volume_of(b) * 1000) for b in mine)))\n"
        "    print('  x %.2f..%.2f  y %.2f..%.2f  z %.2f..%.2f, %d faces' % (tuple(\n"
        "          v * 10 for ab in zip(lo, hi) for v in ab) + (body.faces.count,)))\n"
        "    if PLAN:\n"
        "        _mcp_told(_f)\n"
    )
    return _send(code, compact=False)


@mcp.tool()
def run_batch(operations_json: str, stop_on_error: bool = True) -> str:
    """Execute SEVERAL tool operations in ONE round trip and ONE Fusion job.

    Every normal tool call costs a full round trip (model -> server -> HTTP ->
    Fusion main thread -> back). Ten holes = ten round trips. This fuses them
    into a single main-thread job, which is dramatically faster and cheaper: one
    request, one response, one timeline transaction boundary.

    operations_json: JSON list of {"tool": name, "args": {...}}, e.g.
      '[{"tool":"create_box","args":{"length_mm":40,"width_mm":30,"height_mm":20}},
        {"tool":"drill_hole","args":{"diameter_mm":5,"x_mm":10,"y_mm":10,"depth_mm":25}},
        {"tool":"fillet_edges","args":{"radius_mm":2,"which":"vertical"}}]'

    Each operation prints its own output, prefixed with its index, so you still
    see per-step volume deltas and warnings. stop_on_error=True (recommended -
    later steps usually depend on earlier ones) stops at the first op that
    raises OR whose output reports a failure (ERROR, WARNING, ***, FAILED,
    NOT CREATED, ...) - most tools report failure by printing, not raising.
    False runs them all and lists which failed or were flagged.

    Use for any sequence of 3+ known operations. Not for steps whose arguments
    depend on the result of an earlier step - those genuinely need round trips."""
    try:
        ops = _json.loads(operations_json)
        if not isinstance(ops, list) or not ops:
            return "ERROR: operations_json must be a non-empty JSON list"
    except Exception as e:
        return "ERROR: could not parse operations_json: {}".format(e)

    registry = {}
    for _n, _f in list(globals().items()):
        if callable(_f) and getattr(_f, "__module__", None) == __name__ \
                and not _n.startswith("_"):
            registry[_n] = _f

    # Validate EVERYTHING before entering collection mode, so an invalid batch
    # cannot cause any side effect at all.
    for i, op in enumerate(ops):
        if not isinstance(op, dict) or not isinstance(op.get("args") or {}, dict):
            return ('ERROR: op {}: each operation must be {{"tool": name, "args": '
                    '{{...}}}} (got {!r})'.format(i, op))
        nm = op.get("tool")
        if nm not in registry:
            return "ERROR: op {}: unknown tool {!r}".format(i, nm)
        if nm not in BATCHABLE:
            return ("ERROR: op {}: {!r} cannot be batched. Batchable tools are "
                    "geometry/parameter operations only - reporting, async and "
                    "document-level tools (clear_document, save_document, "
                    "view_model, ...) must be called directly so their results "
                    "and safety checks are not swallowed.".format(i, nm))

    fragments = []
    buf = _batch.buf = []
    try:
        for i, op in enumerate(ops):
            name = op.get("tool")
            args = op.get("args") or {}
            fn = registry.get(name)
            before = len(buf)
            try:
                res = fn(**args)
            except TypeError as e:
                return "ERROR: op {} ({}): bad arguments - {}".format(i, name, e)
            except Exception as e:
                return "ERROR: op {} ({}): {}".format(i, name, e)
            if len(buf) == before:
                # the tool validated its arguments and refused before
                # generating any code - pass its own message through
                return ("ERROR: op {} ({}) was rejected before anything ran: {}"
                        .format(i, name, res))
            fragments.append((i, name, buf[before]))
    finally:
        _batch.buf = None

    # Each op runs as its own compiled string. It used to be re-indented into
    # a try: block, which rewrote multi-line string literals inside
    # run_fusion_code ops and shifted traceback line numbers. Each op's printed
    # output is captured so stop_on_error can act on REPORTED failures.
    code = (
        "import sys as _mcp_sys, contextlib as _mcp_cl, traceback as _mcp_tb\n"
        "_MCP_OPS = " + repr(fragments) + "\n"
        "_MCP_STOP = " + repr(bool(stop_on_error)) + "\n"
        "_MCP_MARKERS = " + repr(_BATCH_STOP_MARKERS) + "\n"
        "class _McpOpTee(object):\n"
        "    def __init__(self, inner):\n"
        "        self.inner = inner\n"
        "        self.parts = []\n"
        "    def write(self, s):\n"
        "        self.parts.append(s)\n"
        "        return self.inner.write(s)\n"
        "    def flush(self):\n"
        "        pass\n"
        "_mcp_flagged = []\n"
        "print('=== batch: %d operation(s) ===' % len(_MCP_OPS))\n"
        "for _mcp_i, _mcp_name, _mcp_src in _MCP_OPS:\n"
        "    print('--- [%d] %s ---' % (_mcp_i, _mcp_name))\n"
        "    _mcp_t = _McpOpTee(_mcp_sys.stdout)\n"
        "    try:\n"
        "        with _mcp_cl.redirect_stdout(_mcp_t):\n"
        "            exec(compile(_mcp_src, '<batch op %d: %s>' % (_mcp_i, _mcp_name),\n"
        "                         'exec'), globals())\n"
        "    except (Exception, SystemExit) as _mcp_be:\n"
        "        print('*** op %d (%s) FAILED: %s' % (_mcp_i, _mcp_name, str(_mcp_be)[:150]))\n"
        "        print(_mcp_tb.format_exc()[-400:])\n"
        "        if _MCP_STOP:\n"
        "            raise\n"
        "        _mcp_flagged.append(_mcp_i)\n"
        "        continue\n"
        "    _mcp_hit = [m for m in _MCP_MARKERS if m in ''.join(_mcp_t.parts)]\n"
        "    if _mcp_hit:\n"
        "        _mcp_flagged.append(_mcp_i)\n"
        "        if _MCP_STOP:\n"
        "            raise RuntimeError('batch STOPPED at op %d (%s): its output reports '\n"
        "                               '%r. Ops after it were NOT run.'\n"
        "                               % (_mcp_i, _mcp_name, _mcp_hit[0]))\n"
        "        continue\n"
        "    progress('op %d (%s) ok' % (_mcp_i, _mcp_name))\n"
        "if _mcp_flagged:\n"
        "    print('=== batch complete: op(s) %s FAILED or flagged ===' % _mcp_flagged)\n"
        "else:\n"
        "    print('=== batch complete: all %d op(s) ok ===' % len(_MCP_OPS))\n"
    )
    out = _send(code)
    # what went wrong stands above; the traceback is that of the line that stops the batch
    at = out.rfind("TRACEBACK:\nTraceback")
    last = out.rfind("\nRuntimeError: batch STOPPED")
    return out[:at] + out[last + len("\nRuntimeError: "):] if 0 <= at < last else out


@mcp.tool()
def fusion_help(topic: str = "topics") -> str:
    """On-demand reference, so the detail does not sit in every tool schema on
    every request. Topics: 'helpers', 'planes', 'parts', 'organic', 'traps',
    'workflow', 'topics'."""
    T = {
"topics": "Topics: helpers | planes | parts | organic | traps | workflow",
"helpers": """Injected into run_fusion_code / run_fusion_code_safe (no import):
UNITS      mm(x) cm(x) to_mm(x) to_mm2(a) to_mm3(v)
POINTS     P_xy(x,y) P_xz(x,z) P_yz(y,z)   <- world mm in, sketch point out
CHECKS     assert_scale(max_mm=2000)  verify_plane_mapping(sketch)
VOLUME     volume_of(body)  total_volume()  body_count()  capture_state(target_body)
           report_volume_delta(before, label, target_body)
           fillet_volume_sanity(r_mm, edge_len_mm, delta_cm3)
FACES      smallest_faces(body, n=5)  sliver_face_count(body, min_area_mm2=0.05)
EDGES      edge_ok(e)  safe_edges(body)  edge_face_pair(e)
SKETCH     log_sketch_areas(sketch)  path_report(path)
EDIT       delete_face(face)  retire_body(body)  refresh_geometry()
TEMP BREP  tbm()  commit_tool_body(tool_temp, target_body)
LOOKUP     find_component(name)  find_occurrence(name)   (raise on a miss)
MISC       progress(msg)   _require_design()   math (already imported)""",
"planes": """Which way is up: document_report() says. Designs are Z-up or Y-up (a user setting
for new ones). Words - top, front, vertical, height, ground - mean what the ViewCube
shows. x, y, z and the planes xy, xz, yz are always the model's own.
- [right, back, up]: create_box, create_cylinder, drill_hole, tapped_hole,
  extrude_profile (plane 'ground') and loft_sections (axis 'up'). That is model x, y, z
  in a Z-up design and x, -z, y in a Y-up one.
- model x, y, z: everything else - tapered_tube, cut_prisms, move_component, joints,
  cross_section, select_edges ranges - and your own code.
- New, empty design that is Y-up: set_up_axis("z") first, and the two are the same.
  It only turns the ViewCube. Don't do it unasked in a design the user has drawn.

Measured sketch-plane mappings on this build:
  XY   sketch(u,v) -> world(u,  v,  0)      helper P_xy(x,y)
  XZ   sketch(u,v) -> world(u,  0, -v)      helper P_xz(x,z)
  YZ   sketch(u,v) -> world(0,  v, -u)      helper P_yz(y,z)
The YZ row is sketch X -> world -Z, NOT world Y. A wrong mapping produces a body
with a correct bounding box and correct profile area, so it stays invisible for
several operations. On an offset/tangent plane call verify_plane_mapping(sketch)
or sketch_axis_map() - local axes rarely match world.""",
"parts": """Parts, from tools that check themselves:
1. extrude_profile for anything with an outline: corners [a,b], rounded corners
   [a,b,radius], arcs, smooth curves, or one circle / rect / slot. It lies on the
   ground, seen from above, and grows up; plane='xz' takes model [x,z]. Either way
   there is no sketch mapping to get wrong.
   distance may be an expression ("wall * 2") or "all" for a cut right through. Give
   offset as an expression too ("box_h"), or a lid stays where it was when the box
   grows. repeat_json copies an outline in the same feature: posts, vents, holes.
   drill_hole(..., body_name="Lid", head_diameter_mm=6.4) leaves room for a screw head.
2. fillet_edges_smart(3, body_name="Hook", pick_json='{"corner": "outside",
   "touching": "Board", "expect": 2}'). Always say how many edges you expect: another
   number is an error with a list of the edges, and nothing is filleted.
   select_edges takes the same criteria and only looks.
3. print_check() before exporting: walls, slots, overhangs, bed size, gaps between
   parts, and which side up prints best. It changes nothing.
4. export_plate for parts that are printed together, such as a box and its lid: each on
   its best side, laid out on the bed, several copies if asked. Or export_3mf /
   export_stl(tolerance_mm=0.02): the part stands in the file as on screen; up='-z' and
   so on turns another side up, as print_check advised.""",
"organic": """Organic shapes, from tools that check themselves:
0. tapered_tube takes model x, y, z and loft_sections [right, back, up]: in a new
   design that is Y-up, call set_up_axis("z") first so that they agree.
1. tapered_tube per branch, each its own named body. loft_sections for vases,
   handles and bodies that change shape. Batch them with run_batch.
2. join_smooth(trunk, "limb1,limb2,...", 5) joins the branches and rounds every
   fork; then join_smooth(plate, trunk, 10) for the landing. Joints between tubes
   take 3-6 mm, landings on a flat face 8-12 mm.
3. A joint that stays NOT ROUNDED: melt_join(trunk, "limb1,limb2", 5) melts the
   bodies into one mesh with every joint rounded, at any angle. A mesh cannot be
   edited, so it comes last; the bodies stay, hidden, and a second call with the same
   name replaces the mesh. Holes through a joint go in as cut_bodies.
4. shell_body to hollow (before melting); print_check; export_3mf or
   export_stl(tolerance_mm=0.02) to print.
What decides whether a fork can be rounded:
- the branch leaves its parent at 50-60 degrees; at 15-35 little or nothing fits
- its start radius is at most 0.78 of the parent's radius there
- it starts ON the parent's centre line, and a landing starts a few mm INSIDE the
  plate: a tube that only just touches leaves a gap no fillet can fill
- no tube seam runs through the joint (tapered_tube seam_dir)
- it does not run closer than ~9 mm under a face it lands on
Tubes: the centre line may bend no tighter than the tube's own radius.
Lofts: sections in order; twist in steps of at most a quarter of the pattern's
repeat (8 flutes repeat every 45 degrees: 11.25), or flutes fade between sections.
Overlapping struts look best evenly tapered; bulges along them read as lumps.""",
"traps": """API traps on this build:
- Fusion pins the first component to its parent (isGroundToParent). Setting its
  transform2 is then ignored without a word: clear the flag first, read back after.
- An extrude's positive direction is +z on XY, +y on XZ, +x on YZ.
- An extrude that cuts nothing is only a warning (healthState 1), and a cut can
  leave one body in two pieces: compare volumes and count the bodies.
- BRepBody.convexEdges also lists smooth edges, where nothing sticks out. Compare the two face normals at the edge.
- A temporary body reports its centre of mass as 0,0,0.
- A sweep's taperAngle is rounded to the digits of the user's angle preference
  (0.1 deg) when the sweep is created, in any form, and when .value is set. Set
  sweep.taperAngle.expression afterwards to get the exact angle.
- ExportManager.execute() returns True without exporting: a mesh body gives no
  file, a hidden solid none or an empty 3MF. STL ignores meshRefinement and
  surfaceDeviation, and a visible mesh body joins the file of a single solid.
  Use export_stl / export_3mf, or body.meshManager.createMeshCalculator(), whose
  maxNormalDeviation is in DEGREES.
- A Join of bodies that do not touch is healthy and leaves them apart: count the
  bodies. A loft through sections out of order is healthy and cut short.
- A tapered sweep along a spline through points in a straight line can fail with
  ASM_DR_ANGLE_OR. Use a line.
- TimelineObject has no deleteMe; use tl.item(i).entity.deleteMe().
- bRepBodies.add(temp, baseFeature) returns a body that is only good until
  finishEdit; after it, take baseFeature.bodies.item(0). Not by name: the
  finished body is named differently, so the old name can match ANOTHER body.
- findByTempId RAISES ('invalid argument tempId') for an id that is gone.
- fireCustomEvent returns False even when the event is queued and delivered.
- Sketch.projectToSurface refuses curves of the SAME sketch: project into a new
  one. It returns an empty list even when it worked - count sketchCurves.
- camera.viewOrientation turns the view an event cycle LATER; set isFitView =
  True on the same camera to turn at once. Change cameraType in an assignment of
  its own, or the extents / eye distance set with it are lost.
- Sketch entity properties return FRESH wrappers: `is` comparison is ALWAYS
  False. Compare .geometry coords. Print path.count after Path.create.
- addByCenterStartSweep normalizes start/end with a negative sweep angle.
- setMidRadii takes Python lists, not ObjectCollection.
- Degenerate edges (0 length, <2 faces) raise 'Bad index parameter' - guard with
  edge_ok(e).
- app.data can be dead all session: open_document/list_recent_designs cannot be
  worked around; save_document falls back to doc.save().
- computeAll() does not guarantee fresh body.volume - use refresh_geometry().
- body.volume is measured again on every read and can take SECONDS on lofted or
  shelled spline bodies. Use the volume_of(body) helper: same figure, ~0 ms.
- Viewport.fit() animates for ~0.55 s. Setting isFitView = True on the camera you
  assign fits it at once.
- setAllExtent(SymmetricExtentDirection) cuts ONE side of the sketch plane only,
  and reports healthy. For a cut right through use setTwoSidesExtent(
  ThroughAllExtentDefinition.create(), ThroughAllExtentDefinition.create()).
- ExtrudeFeatureInput.setSymmetricExtent(dist, True): dist is the TOTAL
  length, split half each side - not the distance per side.
- Toggling body visibility (isLightBulbOn) marks the document modified, and
  restoring it does not clear the flag.
- app.data.activeProject can raise InternalValidationError for a whole session
  while app.data.activeHub.dataProjects still works - save_document and
  list_recent_designs fall back to the hub's projects.
- Right after a save-as, doc.dataFile raises InternalValidationError for a few
  seconds. Poll; do not conclude the document is unsaved.
- A save-as on a document that was itself just save-as'd can return True and
  create NO cloud file ("Failed to get temporary file"; a following STL export
  raises InternalValidationError). Recover: export_f3d, upload the .f3d in the
  UI (or folder.uploadFile), open it, close the stuck copy with close(False).
- Version numbers lag a save by seconds: confirm against the cloud folder
  (dataFiles[...].latestVersionNumber, polled), not doc.isModified.
- Fusion moves joint geometry ONE onto geometry TWO: the grounded base must be
  the second. A part can be 'grounded to parent' (isGroundToParent) with
  isGrounded False and still be fixed.
- ConstructionPoints from a raw Point3D raise 'Environment is not supported' in
  parametric designs - use a sketch point (or a vertex).
- A Part design holds ONE component; components and joints need an Assembly:
  new_document(assembly=True).
- An extrude with taper: with setOneSideExtent, '-45 deg' narrows a cut going down.
- A feature that stops working after a parameter change is only a warning in the
  timeline (healthState 1): its cut is simply gone. set_parameter reports it.
- A design's up axis is only in the ViewCube: read viewport.frontUpDirection (and
  frontEyeDirection, which points to the BACK). Neither can be set; aim an
  orthographic camera and call viewport.setCurrentAsFront(). STEP, and Fusion's own
  STL and 3MF, are written in model axes, so a Y-up part lies down in a slicer.""",
"workflow": """Efficient session shape:
1. document_report() once - confirm which document you are in and which way is up.
   Something new: new_document() opens an empty design with Z up; assembly=True if it
   needs several components. The user's open documents are not touched.
2. Batch known sequences with run_batch (N round trips -> 1).
3. view_model at the default 800x600 (~640 tokens); raise only for fine detail.
4. Verify with cross_section / measure_distance rather than extra screenshots.
5. run_async + job_status for anything over ~90s.
6. Replace a body with retire_body(old), not clear_document.""",
    }
    return T.get(topic.strip().lower(), T["topics"])


@mcp.tool()
def set_verbosity(mode: str = "terse") -> str:
    """Control tool output detail. 'terse' (default) hides indented explanatory
    lines on a CLEAN success - any warning, mismatch or failure always prints in
    full. 'full' shows everything. Terse saves tokens on every single call;
    switch to full when diagnosing something subtle."""
    m = (mode or "").strip().lower()
    if m not in ("terse", "full"):
        return "ERROR: mode must be 'terse' or 'full'"
    _terse[0] = (m == "terse")
    return "output verbosity: {} (failures always print in full)".format(m)


if __name__ == "__main__":
    mcp.run(transport="stdio")
