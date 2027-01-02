#!/usr/bin/env python3
"""
launch.py — Fusion 360 MCP preflight & helper
=============================================

What this does (and what it can't):

  This setup has TWO processes that are NOT started from a shell:
    1. fusion_mcp_server.py  -> launched automatically by Claude Desktop
                                (stdio). You don't run it yourself normally.
    2. MCPListener           -> runs INSIDE Fusion 360 as an add-in.
                                It cannot be started from a terminal.

  So this script does the useful things a launcher *can* do:
    - check    : verify Python, deps, the listener, and Claude config
    - ping     : just ping the Fusion listener
    - serve    : run the MCP server standalone for DEBUGGING (not needed for
                 normal Claude Desktop use; useful with MCP Inspector)
    - update   : copy this folder's version over the installed one - the folder
                 Claude Desktop runs and Fusion's add-in folder - keeping a
                 backup of every file it replaces

Usage:
    python3 launch.py check     # full preflight (default if no arg)
    python3 launch.py ping      # quick listener ping
    python3 launch.py serve     # run server in foreground for debugging
    python3 launch.py update    # install this version (--dry-run: only say what it would do)
"""

import glob
import json
import os
import re
import shutil
import sys
import subprocess
import urllib.request

LISTENER_URL = "http://127.0.0.1:8765"
HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "fusion_mcp_server.py")
MESH = os.path.join(HERE, "fusion_mesh.py")
ADDIN = os.path.join(HERE, "MCPListener.py")
CONFIG_NAME = "claude_desktop_config.json"
# Written by the listener at startup; see the Security note in MCPListener.py.
TOKEN_PATH = os.path.join(os.path.expanduser("~"), ".fusion_mcp", "listener_token")

# ---- tiny ANSI helpers (no deps) ----
def _c(code, s):
    if os.environ.get("NO_COLOR") or not sys.stdout.isatty():
        return s
    return "\033[{}m{}\033[0m".format(code, s)

def ok(s):   return _c("32", "OK   ") + s
def warn(s): return _c("33", "WARN ") + s
def bad(s):  return _c("31", "FAIL ") + s
def head(s): return _c("1;36", s)


def check_python():
    v = sys.version_info
    if v >= (3, 10):
        print(ok("Python {}.{}.{} ({})".format(v.major, v.minor, v.micro, sys.executable)))
        return True
    print(bad("Python {}.{}.{} — need 3.10+".format(v.major, v.minor, v.micro)))
    return False


def check_deps():
    all_ok = True
    try:
        import mcp  # noqa: F401
        print(ok("mcp SDK importable"))
    except Exception as e:
        print(bad("mcp not importable: {}".format(e)))
        print("       fix: pip install \"mcp[cli]\" requests numpy")
        all_ok = False
    try:
        import requests  # noqa: F401
        print(ok("requests importable"))
    except Exception as e:
        print(bad("requests not importable: {}".format(e)))
        all_ok = False
    # only two tools need these, so a miss is a warning
    try:
        import numpy  # noqa: F401
        print(ok("numpy importable"))
    except Exception as e:
        print(warn("numpy not importable: {} - print_check and melt_join won't work".format(e)))
        print("       fix: \"{}\" -m pip install -r requirements.txt".format(sys.executable))
    if not os.path.exists(MESH):
        print(warn("fusion_mesh.py is missing next to the server - print_check and "
                   "melt_join won't work"))
    return all_ok


def check_server_file():
    if os.path.exists(SERVER):
        print(ok("server file found: {}".format(SERVER)))
        return True
    print(bad("server file missing: {}".format(SERVER)))
    return False


def _server_constants():
    """(SERVER_VERSION, EXPECTED_PROTOCOL) read from the server file itself,
    so the preflight checks against the server Claude Desktop will actually
    run - without importing it, which needs the mcp SDK that may be what is
    missing."""
    try:
        with open(SERVER, encoding="utf-8") as f:
            src = f.read()
        v = re.search(r'^SERVER_VERSION = "([^"]+)"', src, re.M)
        p = re.search(r'^EXPECTED_PROTOCOL = (\d+)', src, re.M)
        return (v.group(1) if v else None, int(p.group(1)) if p else None)
    except Exception:
        return (None, None)


def check_listener():
    """Reachable, same protocol and version as the server, and accepting the
    auth token - a stale add-in is the most common upgrade failure."""
    try:
        import requests
    except Exception:
        print(warn("can't check listener (requests missing)"))
        return False
    try:
        d = requests.get(LISTENER_URL + "/ping", timeout=5).json()
    except Exception:
        print(bad("Fusion listener NOT reachable at {}".format(LISTENER_URL)))
        print("       fix: open Fusion 360 -> Shift+S -> Add-Ins ->")
        print("            select MCPListener -> Run")
        return False
    sv, sp = _server_constants()
    lv, lp = d.get("listener_version"), d.get("protocol")
    print(ok("Fusion listener reachable (listener v{}, protocol {})".format(lv, lp)))
    if sp is not None and lp != sp:
        print(bad("protocol mismatch: listener speaks {}, this server expects {}"
                  .format(lp, sp)))
        print("       fix: copy this folder's MCPListener.py into Fusion's AddIns")
        print("            folder (docs/INSTALL.md Part A), then Shift+S ->")
        print("            Add-Ins -> MCPListener -> Stop -> Run")
        return False
    if sv and lv != sv:
        print(warn("version differs: server v{} vs listener v{} - update "
                   "whichever is older".format(sv, lv)))
    try:
        with open(TOKEN_PATH, encoding="utf-8") as f:
            tok = f.read().strip()
    except OSError:
        print(bad("auth token file missing: {}".format(TOKEN_PATH)))
        print("       fix: Stop -> Run the add-in; it writes this file at startup")
        return False
    try:
        r = requests.get(LISTENER_URL + "/state",
                         headers={"X-MCP-Token": tok}, timeout=5)
    except Exception as e:
        print(bad("listener stopped answering during the auth check: {}".format(e)))
        return False
    if r.status_code == 401:
        print(bad("auth token rejected - {} is from an earlier run".format(TOKEN_PATH)))
        print("       fix: Stop -> Run the add-in, and make sure Fusion and")
        print("            Claude Desktop run as the same OS user")
        return False
    print(ok("auth token accepted"))
    return True


def _claude_config_paths():
    """Where Claude Desktop may keep its config: the usual place first."""
    if sys.platform == "darwin":
        return [os.path.expanduser("~/Library/Application Support/Claude/" + CONFIG_NAME)]
    if os.name == "nt":
        # Installed as a Windows app package it keeps its data under LOCALAPPDATA:
        # in Claude-Data, or in the package's own folder in earlier versions.
        local = os.environ.get("LOCALAPPDATA", "")
        found = [os.path.join(os.environ.get("APPDATA", ""), "Claude", CONFIG_NAME)]
        for where in (("Claude-Data", "*"),
                      ("Packages", "Claude_*", "LocalCache", "Roaming", "Claude")):
            found += sorted(glob.glob(os.path.join(local, *where, CONFIG_NAME)))
        return found
    # linux / other
    return [os.path.expanduser("~/.config/Claude/" + CONFIG_NAME)]


def _claude_config_path():
    """The config that has the fusion360 server, else one that exists, else the usual place."""
    paths = _claude_config_paths()
    there = [p for p in paths if os.path.exists(p)]
    return next((p for p in there if _server_entries(p)), (there or paths)[0])


def _server_entries(path):
    """[(python command, server file)] of the Fusion servers in this Claude config."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            entries = json.load(f).get("mcpServers", {}).values()
        return [(e.get("command", ""), str(a)) for e in entries for a in e.get("args", [])
                if str(a).replace("\\", "/").endswith("/fusion_mcp_server.py")]
    except (OSError, ValueError, AttributeError, TypeError):
        return []


def check_claude_config():
    path = _claude_config_path()
    if not os.path.exists(path):
        print(warn("Claude Desktop config not found at {}".format(path)))
        print("       (fine if you haven't set it up yet — see docs/INSTALL.md Part C)")
        return False
    try:
        with open(path, encoding="utf-8-sig") as f:
            cfg = json.load(f)
    except Exception as e:
        print(bad("Claude config exists but won't parse: {}".format(e)))
        return False
    servers = cfg.get("mcpServers", {})
    if "fusion360" in servers:
        entry = servers["fusion360"]
        args = entry.get("args", [])
        # The server path is not always args[0]: "-u", "run", "--with mcp"
        # and friends come first in some configs.
        configured = next((a for a in args if str(a).replace("\\", "/")
                           .endswith("fusion_mcp_server.py")), None)
        if configured is None:
            print(warn("Claude config has 'fusion360', but no argument ends in "
                       "fusion_mcp_server.py"))
            print("        args: {}".format(args))
            return True
        print(ok("Claude config has 'fusion360' -> {}".format(configured)))
        if (os.path.normcase(os.path.abspath(configured))
                != os.path.normcase(os.path.abspath(SERVER))):
            print(warn("   configured path differs from this folder's server:"))
            print("        configured: {}".format(configured))
            print("        this file : {}".format(SERVER))
        return True
    print(warn("Claude config found but no 'fusion360' server entry"))
    print("       see docs/INSTALL.md Part C")
    return False


def cmd_check():
    print(head("\n== Fusion 360 MCP preflight ==\n"))
    print(head("Local environment"))
    p = check_python()
    d = check_deps()
    s = check_server_file()
    print(head("\nClaude Desktop"))
    check_claude_config()
    print(head("\nFusion listener"))
    listener = check_listener()

    print(head("\nSummary"))
    core = p and d and s
    if core and listener:
        print(ok("All systems go. Ask Claude: \"Ping Fusion, then make a 20mm cube and show me.\""))
    elif core and not listener:
        print(warn("Local setup good; just start the MCPListener add-in in Fusion."))
    else:
        print(bad("Fix the FAIL items above, then re-run: python3 launch.py check"))
    print()
    return 0 if (core and listener) else 1


# ---- update ----
def _version_in(path):
    """The version a server or add-in file names itself, or None."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            m = re.search(r"""^(?:SERVER|LISTENER)_VERSION\s*=\s*["']([^"']+)""", f.read(), re.M)
        return m.group(1) if m else None
    except OSError:
        return None


def _order(version):
    return [int(n) for n in re.findall(r"\d+", version or "")]


def _content(path):
    """The file's bytes with one kind of line end, or None if there is no such file."""
    try:
        with open(path, "rb") as f:
            return f.read().replace(b"\r\n", b"\n")
    except OSError:
        return None


def _addin_folder():
    base = (os.path.expanduser("~/Library/Application Support") if sys.platform == "darwin"
            else os.environ.get("APPDATA", ""))
    return os.path.join(base, "Autodesk", "Autodesk Fusion 360", "API", "AddIns", "MCPListener")


def _installed():
    """[(what it is, folder, the files of ours that belong there)], each folder once."""
    found, seen = [], {os.path.realpath(HERE)}
    for path in _claude_config_paths():
        for _python, server in _server_entries(path):
            folder = os.path.dirname(os.path.abspath(os.path.expanduser(server)))
            if os.path.isdir(folder) and os.path.realpath(folder) not in seen:
                seen.add(os.path.realpath(folder))
                files = [SERVER, MESH]
                if os.path.exists(os.path.join(folder, os.path.basename(ADDIN))):
                    files.append(ADDIN)
                found.append(("Claude Desktop", folder, files))
    folder = _addin_folder()
    if (os.path.exists(os.path.join(folder, os.path.basename(ADDIN)))
            and os.path.realpath(folder) not in seen):
        found.append(("Fusion add-in", folder, [ADDIN]))
    return found


def _backup_path(target, version):
    """<file>.<its version>.bak; a number is added rather than replacing another backup."""
    base = "{}.{}".format(target, version or "old")
    n, path = 1, base + ".bak"
    while os.path.exists(path) and _content(path) != _content(target):
        n += 1
        path = "{}.{}.bak".format(base, n)
    return path


def _replace(source, target):
    """Copy so that a full disk or a locked file leaves the old one whole."""
    part = target + ".new"
    try:
        shutil.copyfile(source, part)
        os.replace(part, target)
    finally:
        if os.path.exists(part):
            os.remove(part)
    if _content(target) != _content(source):
        raise OSError("{} does not hold what was copied".format(target))


def _update_folder(folder, files, new, dry_run):
    """Bring one folder up to date. Returns {name replaced: its backup's name, or None if
    it is new there}; raises with all put back."""
    old = {f: _version_in(os.path.join(folder, os.path.basename(f))) for f in files}
    if any(_order(v) > _order(new) for v in old.values()):
        raise ValueError("a newer version ({}) is installed there - left alone".format(
            max(old.values(), key=_order)))
    # fusion_mesh.py names no version: it belongs to the server beside it
    known = next((v for v in old.values() if v), None)
    todo = [(f, os.path.join(folder, os.path.basename(f))) for f in files]
    todo = [(f, t) for f, t in todo if _content(f) != _content(t)]
    if dry_run:
        return dict.fromkeys(os.path.basename(t) for _f, t in todo)
    kept = {}
    for f, t in todo:                       # every backup before the first change
        if os.path.exists(t):
            kept[t] = _backup_path(t, old[f] or known)
            if not os.path.exists(kept[t]):
                shutil.copy2(t, kept[t])
    done = []
    try:
        for f, t in todo:
            done.append(t)
            _replace(f, t)
    except OSError:
        for t in done:
            if t in kept:
                _replace(kept[t], t)
            elif os.path.exists(t):
                os.remove(t)
        raise
    return {os.path.basename(t): os.path.basename(kept[t]) if t in kept else None for t in done}


def _missing_packages(python):
    """What the Python that Claude Desktop starts cannot import; None if it can't be asked."""
    if not re.match(r"python[\d.]*(\.exe)?$", os.path.basename(python.replace("\\", "/")), re.I):
        return None                         # uv and the like bring their own packages
    code = ("import importlib.util as u; "
            "print('missing:', *[m for m in ('mcp', 'requests', 'numpy') if not u.find_spec(m)])")
    try:
        out = subprocess.run([python, "-c", code], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return out.split()[1:] if out.startswith("missing:") else None


def _running_addin():
    """The version of the add-in that is running in Fusion, or None. Without
    `requests`: a double-click may start another Python than Claude's."""
    try:
        with urllib.request.urlopen(LISTENER_URL + "/ping", timeout=5) as r:
            return json.load(r).get("listener_version")
    except (OSError, ValueError, AttributeError):
        return None


def cmd_update(dry_run=False):
    new = _version_in(SERVER)
    print(head("\n== Fusion 360 MCP {}{} ==\n".format(
        "update to ", new) + ("(dry run: nothing is changed)\n" if dry_run else "")))
    if not new or _version_in(ADDIN) != new or not os.path.exists(MESH):
        print(bad("this folder is not a complete copy: server {}, add-in {}, fusion_mesh.py {}".format(
            new, _version_in(ADDIN), "there" if os.path.exists(MESH) else "missing")))
        return 1
    places, failed, changed = _installed(), False, {}
    for what, folder, files in places:
        try:
            names = _update_folder(folder, files, new, dry_run)
        except (OSError, ValueError) as e:
            print(bad("{}: {}\n       {}".format(what, folder, e)))
            failed = True
            continue
        changed[what] = changed.get(what, False) or bool(names)
        print(ok("{}: {}\n       {}".format(what, folder, (
            ("would replace " if dry_run else "replaced ") + ", ".join(names)) if names
            else "already this version")))
        for backup in filter(None, names.values()):
            print("       kept the old one: " + backup)

    entries = [e for p in _claude_config_paths() for e in _server_entries(p)]
    if not entries:
        print(warn("no Claude Desktop config names this server - see docs/INSTALL.md Part C"))
    if not any(what == "Fusion add-in" for what, _f, _n in places):
        print(warn("the add-in is not installed in Fusion ({})".format(_addin_folder())))
        print("       see docs/INSTALL.md Part A")
    for python in sorted({p for p, _s in entries}):
        gone = _missing_packages(python)
        if gone:
            print(warn("{} lacks {}".format(python, ", ".join(gone))))
            print('       fix: "{}" -m pip install -r "{}"'.format(
                python, os.path.join(HERE, "requirements.txt")))
    if dry_run or failed:
        return int(failed)

    print(head("\nTo finish"))
    steps, running = [], _running_addin()
    if changed.get("Fusion add-in") or running not in (None, new):
        steps.append("Fusion: Shift+S -> Add-Ins -> MCPListener -> Stop, then Run"
                     if running else "Fusion: nothing if it is closed - it loads the new add-in when "
                     "it starts.\n       If it is open: Shift+S -> Add-Ins -> MCPListener -> Run")
    if changed.get("Claude Desktop"):
        steps.append("Claude Desktop: quit it (right-click its icon next to the clock -> Quit;\n"
                     "       closing the window is not enough) and open it again")
    for s in steps:
        print("  - " + s)
    print("  Nothing was replaced. If ping_fusion still shows an older version, quit Claude Desktop\n"
          "  (its icon next to the clock -> Quit) and open it again." if not steps else "  Then ask Claude to ping Fusion: "
          "both versions should be {}.".format(new))
    print()
    return 0


def cmd_ping():
    return 0 if check_listener() else 1


def cmd_serve():
    # Run the MCP server in the foreground. Normal Claude Desktop use does NOT
    # need this — Claude launches the server itself. Use this for debugging,
    # e.g. with:  npx @modelcontextprotocol/inspector python3 launch.py serve
    if not check_server_file():
        return 1
    print(head("Running MCP server standalone (Ctrl+C to stop)…"), file=sys.stderr)
    print("Note: over stdio this just waits for JSON-RPC; that's expected.",
          file=sys.stderr)
    if os.name == "nt":
        # os.execv on Windows starts a NEW process and exits this one, which
        # drops the stdio pipe a client such as MCP Inspector is holding.
        return subprocess.call([sys.executable, SERVER])
    # POSIX: replace this process, keeping stdio attached
    os.execv(sys.executable, [sys.executable, SERVER])


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "check":
        sys.exit(cmd_check())
    elif cmd == "ping":
        sys.exit(cmd_ping())
    elif cmd == "serve":
        sys.exit(cmd_serve())
    elif cmd == "update" and sys.argv[2:] in ([], ["--dry-run"]):
        sys.exit(cmd_update(dry_run=bool(sys.argv[2:])))
    else:
        print("usage: python3 launch.py [check|ping|serve|update [--dry-run]]")
        sys.exit(2)


if __name__ == "__main__":
    main()
