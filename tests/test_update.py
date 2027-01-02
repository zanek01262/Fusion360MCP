"""launch.py update: copies this version over the installed one. Every test works in
its own folders; the user's own config and add-in folders are never looked at."""
import json
import os
import sys

import pytest

import launch

FILES = ("fusion_mcp_server.py", "fusion_mesh.py", "MCPListener.py")


def write(folder, version, only=FILES):
    folder.mkdir(parents=True, exist_ok=True)
    for f in only:
        name = {"MCPListener.py": "LISTENER_VERSION = '%s'\n", "fusion_mcp_server.py": 'SERVER_VERSION = "%s"\n'}
        (folder / f).write_text(name.get(f, "# mesh of %s\n") % version, encoding="utf-8")


def versions(folder):
    return {f: (folder / f).read_text(encoding="utf-8").split()[-1].strip("'\"") for f in FILES
            if (folder / f).exists()}


@pytest.fixture
def pc(tmp_path, monkeypatch):
    """A computer with 1.12.0 installed, and 1.13.0 in the folder this runs from."""
    class PC:
        new, claude = tmp_path / "new", tmp_path / "claude" / "fusion"
        addin = tmp_path / "Fusion" / "MCPListener"
        config = tmp_path / "config.json"
        running, missing = "1.12.0", []

        def run(self, *args):
            monkeypatch.setattr(sys, "argv", ["launch.py", "update", *args])
            with pytest.raises(SystemExit) as e:
                launch.main()
            return e.value.code

        def point_at(self, server, **more):
            self.config.write_text(json.dumps({"mcpServers": {
                "other": {"command": "npx", "args": ["thing"]},
                "fusion360": dict({"command": "python", "args": ["-u", str(server)]}, **more)}}), encoding="utf-8")
    p = PC()
    write(p.new, "1.13.0")
    write(p.claude, "1.12.0")
    write(p.addin, "1.12.0", ["MCPListener.py"])
    p.point_at(p.claude / FILES[0])
    monkeypatch.setattr(launch, "HERE", str(p.new))
    for const, f in zip(("SERVER", "MESH", "ADDIN"), FILES):
        monkeypatch.setattr(launch, const, str(p.new / f))
    monkeypatch.setattr(launch, "_claude_config_paths", lambda: [str(tmp_path / "none.json"), str(p.config)])
    monkeypatch.setattr(launch, "_addin_folder", lambda: str(p.addin))
    monkeypatch.setattr(launch, "_running_addin", lambda: p.running)
    monkeypatch.setattr(launch, "_missing_packages", lambda python: p.missing)
    monkeypatch.setenv("NO_COLOR", "1")
    return p


def test_both_places_are_updated_and_the_old_files_kept(pc, capsys):
    assert pc.run() == 0
    assert set(versions(pc.claude).values()) == {"1.13.0"} and len(versions(pc.claude)) == 3
    assert versions(pc.addin) == {"MCPListener.py": "1.13.0"}
    for folder, files in ((pc.claude, FILES), (pc.addin, FILES[2:])):
        assert sorted(os.listdir(folder)) == sorted([*files, *(f + ".1.12.0.bak" for f in files)])
        assert all("1.12.0" in (folder / (f + ".1.12.0.bak")).read_text() for f in files)
    out = capsys.readouterr().out
    assert "Stop, then Run" in out and "Claude Desktop: quit it" in out and "should be 1.13.0" in out


def test_a_second_run_changes_nothing(pc, capsys):
    pc.run()
    before = sorted(os.listdir(pc.claude))
    pc.running = "1.13.0"
    capsys.readouterr()
    assert pc.run() == 0
    out = capsys.readouterr().out
    assert out.count("already this version") == 2 and "Nothing was replaced" in out
    assert sorted(os.listdir(pc.claude)) == before
    pc.running = "1.12.0"           # copied earlier, but the add-in was never restarted
    pc.run()
    out = capsys.readouterr().out
    assert "Stop, then Run" in out and "quit it" not in out


def test_a_dry_run_only_talks(pc, capsys):
    assert pc.run("--dry-run") == 0
    out = capsys.readouterr().out
    assert "would replace fusion_mcp_server.py, fusion_mesh.py, MCPListener.py" in out and "To finish" not in out
    assert sorted(os.listdir(pc.claude)) == sorted(FILES) and set(versions(pc.claude).values()) == {"1.12.0"}


def test_line_ends_are_not_a_difference(pc, capsys):
    for f in FILES:
        plain = (pc.new / f).read_bytes().replace(b"\r\n", b"\n")
        (pc.new / f).write_bytes(plain)
        (pc.claude / f).write_bytes(plain.replace(b"\n", b"\r\n"))
    pc.run()
    assert "claude" in capsys.readouterr().out and sorted(os.listdir(pc.claude)) == sorted(FILES)


def test_a_newer_installation_is_left_alone(pc, capsys):
    write(pc.claude, "1.14.0")
    assert pc.run() == 1
    assert set(versions(pc.claude).values()) == {"1.14.0"} and "1.14.0" in capsys.readouterr().out
    write(pc.claude, "1.9.0")           # older, though "1.9" sorts after "1.13" as text
    assert pc.run() == 0 and set(versions(pc.claude).values()) == {"1.13.0"}


def test_no_backup_is_ever_overwritten(pc):
    mine = pc.addin / "MCPListener.py.1.12.0.bak"
    mine.write_text("something of the user's", encoding="utf-8")
    pc.run()
    assert mine.read_text(encoding="utf-8") == "something of the user's"
    assert "1.12.0" in (pc.addin / "MCPListener.py.1.12.0.2.bak").read_text(encoding="utf-8")


def test_a_failed_copy_puts_the_folder_back(pc, monkeypatch, capsys):
    (pc.claude / "fusion_mesh.py").unlink()             # as before 1.12.0: it is new there
    real = os.replace

    def broken(a, b):
        if b.endswith("MCPListener.py") and "claude" in b and "1.13.0" in open(a).read():
            raise PermissionError("in use")
        return real(a, b)
    monkeypatch.setattr(os, "replace", broken)
    assert pc.run() == 1
    assert versions(pc.claude) == {"fusion_mcp_server.py": "1.12.0", "MCPListener.py": "1.12.0"}
    assert not [f for f in os.listdir(pc.claude) if f.endswith(".new")]
    out = capsys.readouterr().out
    assert "FAIL Claude Desktop" in out and "in use" in out and "To finish" not in out
    assert versions(pc.addin) == {"MCPListener.py": "1.13.0"}, "the other place is still updated"


def test_a_server_that_runs_from_this_folder_needs_no_copy(pc, capsys):
    pc.point_at(pc.new / FILES[0])
    assert pc.run() == 0
    assert sorted(os.listdir(pc.new)) == sorted(FILES)
    out = capsys.readouterr().out
    assert "Claude Desktop:" not in out and versions(pc.addin) == {"MCPListener.py": "1.13.0"}


def test_nothing_is_guessed_when_it_is_not_installed(pc, capsys, monkeypatch, tmp_path):
    pc.config.write_text("{ not json", encoding="utf-8")
    monkeypatch.setattr(launch, "_addin_folder", lambda: str(tmp_path / "nowhere"))
    assert pc.run() == 0
    out = capsys.readouterr().out
    assert "Part A" in out and "Part C" in out and not (tmp_path / "nowhere").exists()
    assert set(versions(pc.claude).values()) == {"1.12.0"}


def test_half_a_download_installs_nothing(pc, capsys):
    (pc.new / "fusion_mesh.py").unlink()
    assert pc.run() == 1 and "not a complete copy" in capsys.readouterr().out
    write(pc.new, "1.13.0")
    write(pc.new, "1.12.9", ["MCPListener.py"])
    assert pc.run() == 1 and set(versions(pc.claude).values()) == {"1.12.0"}


def test_missing_packages_are_named_with_the_command_that_helps(pc, capsys):
    pc.missing = ["numpy"]
    pc.run()
    out = capsys.readouterr().out
    assert "python lacks numpy" in out and '"python" -m pip install -r' in out


def test_the_packages_are_asked_of_claudes_own_python(monkeypatch):
    assert launch._missing_packages(sys.executable) == []
    assert launch._missing_packages("uvx") is None and launch._missing_packages("C:/no/python.exe") is None


@pytest.mark.skipif(os.name != "nt", reason="Windows folders")
def test_the_config_is_found_where_the_windows_app_keeps_it(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    usual = tmp_path / "Roaming" / "Claude"
    app = tmp_path / "Local" / "Claude-Data" / "claude_abc"
    assert launch._claude_config_path() == str(usual / launch.CONFIG_NAME)
    for folder, servers in ((usual, {}), (app, {"f": {"command": "python", "args": ["C:\\x\\fusion_mcp_server.py"]}})):
        folder.mkdir(parents=True)
        (folder / launch.CONFIG_NAME).write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    assert launch._claude_config_path() == str(app / launch.CONFIG_NAME)
    assert launch._server_entries(launch._claude_config_path()) == [("python", "C:\\x\\fusion_mcp_server.py")]
