"""save_document and list_recent_designs, executed against a fake cloud.

Reproduces what a live session hit (1.9.1): app.data.activeProject threw
InternalValidationError while the hub's project list worked; new versions
showed in the cloud seconds after save() returned; and one save-as returned
True, cleared the document's flags, and never created a cloud file."""
import contextlib
import io
from types import SimpleNamespace

import pytest


class Clock:
    """adsk.doEvents() advances it; the fake cloud reveals things on ticks."""
    def __init__(self):
        self.t = 0

    def tick(self):
        self.t += 1


class DataFile:
    def __init__(self, clock, name, version=1):
        self.clock, self.name, self.id = clock, name, "urn:" + name
        self.versionNumber = version
        self._latest = [(0, version)]          # (visible from tick, version)
        self.parentFolder = None

    @property
    def latestVersionNumber(self):
        return max(v for t, v in self._latest if self.clock.t >= t)

    def bump_later(self, ticks):
        self._latest.append((self.clock.t + ticks, self.latestVersionNumber + 1))


class Folder:
    def __init__(self, clock, files=()):
        self.clock, self.entries = clock, []
        for f in files:
            self.add_later(f, 0)

    def add_later(self, f, ticks):
        f.parentFolder = self
        self.entries.append((f, self.clock.t + ticks))

    @property
    def dataFiles(self):
        items = [f for f, t in self.entries if self.clock.t >= t]
        return SimpleNamespace(count=len(items), item=lambda i: items[i])


def coll(items):
    return SimpleNamespace(count=len(items), item=lambda i: items[i])


class Doc:
    def __init__(self, name, datafile=None, cloud_ok=True, lag=2):
        self.name, self.df, self.cloud_ok, self.lag = name, datafile, cloud_ok, lag
        self.isSaved, self.isModified = datafile is not None, True
        self.saved_as = []

    @property
    def dataFile(self):
        return self.df

    def save(self, desc):
        self.isModified = False
        if self.cloud_ok:
            self.df.bump_later(self.lag)

    def saveAs(self, name, folder, desc, tag):
        self.saved_as.append(name)
        self.name, self.isModified, self.isSaved = name, False, True
        if self.cloud_ok:
            folder.add_later(DataFile(folder.clock, name), self.lag)
        return True                     # Fusion said yes either way


def cloud(active_fails=False, projects=None):
    clock = Clock()
    if projects is None:
        projects = {"_Project": ["French Cleat Organic Hook"], "Empty": []}
    projs = []
    for pname, files in projects.items():
        folder = Folder(clock, [DataFile(clock, n, 5) for n in files])
        projs.append(SimpleNamespace(name=pname, rootFolder=folder))

    class Data:
        activeHub = SimpleNamespace(dataProjects=coll(projs))

        @property
        def activeProject(self):
            if active_fails:
                raise RuntimeError("2 : InternalValidationError : group")
            return projs[-1]           # deliberately the emptier project

    return clock, projs, Data()


def run(code, clock, data, doc):
    ns = {"app": SimpleNamespace(data=data, activeDocument=doc),
          "adsk": SimpleNamespace(doEvents=clock.tick)}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(code, "<save>", "exec"), ns)
    return out.getvalue()


@pytest.fixture(autouse=True)
def fast_polls(srv, monkeypatch):
    monkeypatch.setattr(srv, "SAVE_POLL_S", 0.5)
    monkeypatch.setattr(srv, "SAVE_POLL_STEP_S", 0.001)


def save(srv, captured, **kw):
    captured.clear()
    srv.save_document(**kw)
    return captured[0]


# ---------------------------------------------------------------- versioning an open design

def test_new_version_is_confirmed_by_the_cloud_not_the_flag(srv, captured):
    clock, projs, data = cloud()
    df = projs[0].rootFolder.dataFiles.item(0)
    out = run(save(srv, captured), clock, data, Doc(df.name, df, lag=3))
    assert "CONFIRMED: the cloud shows version 5 -> 6" in out


def test_cleared_flag_without_a_cloud_version_is_unconfirmed(srv, captured):
    """1.9.1 printed 'CONFIRMED: modified flag cleared' here."""
    clock, projs, data = cloud()
    df = projs[0].rootFolder.dataFiles.item(0)
    out = run(save(srv, captured), clock, data, Doc(df.name, df, cloud_ok=False))
    assert "*** UNCONFIRMED: the cloud still shows version 5" in out
    assert "CONFIRMED: the cloud shows version" not in out


def test_saving_an_old_version_is_not_confirmed_by_versions_already_there(srv, captured):
    """With v3 of 5 open, 'the cloud shows a version above 3' was true before
    anything was saved - so a failed save printed CONFIRMED."""
    clock, projs, data = cloud()
    df = projs[0].rootFolder.dataFiles.item(0)
    df.versionNumber = 3                       # opened from the version list
    out = run(save(srv, captured), clock, data, Doc(df.name, df, cloud_ok=False))
    assert "*** UNCONFIRMED: the cloud still shows version 5" in out
    out = run(save(srv, captured), clock, data, Doc(df.name, df))
    assert "CONFIRMED: the cloud shows version 5 -> 6" in out


def test_the_file_is_found_when_the_document_name_has_a_version_suffix(srv, captured):
    clock, projs, data = cloud()
    df = projs[0].rootFolder.dataFiles.item(0)
    out = run(save(srv, captured), clock, data, Doc(df.name + " v5", df))
    assert "CONFIRMED: the cloud shows version 5 -> 6" in out


def test_an_unmodified_document_explains_the_missing_version(srv, captured):
    clock, projs, data = cloud()
    df = projs[0].rootFolder.dataFiles.item(0)
    doc = Doc(df.name, df, cloud_ok=False)
    doc.isModified = False
    out = run(save(srv, captured), clock, data, doc)
    assert "UNCONFIRMED" in out and "NO unsaved changes" in out


# ---------------------------------------------------------------- first save / save-as

def test_first_save_falls_back_to_hub_projects(srv, captured):
    """The live failure: activeProject threw; the hub list worked."""
    clock, projs, data = cloud(active_fails=True)
    doc = Doc("Untitled")
    out = run(save(srv, captured, name="Hook v2"), clock, data, doc)
    assert "InternalValidationError" in out and "using hub project '_Project'" in out
    assert "Pass project_name to choose another" in out
    assert "CONFIRMED: 'Hook v2' is in the cloud" in out
    assert projs[0].rootFolder.dataFiles.count == 2


def test_save_as_that_creates_no_cloud_file_is_unconfirmed(srv, captured):
    """The live failure: saveAs returned True, flags cleared, no cloud file."""
    clock, projs, data = cloud()
    out = run(save(srv, captured, name="Hook - closer", create_new=True,
                   project_name="_Project"), clock, data, Doc("Hook", cloud_ok=False))
    assert "saveAs returned: True" in out
    assert "*** UNCONFIRMED: saveAs returned, but no design named 'Hook - closer'" in out
    assert "export_f3d" in out


def test_named_project_is_used_and_a_bad_name_is_refused(srv, captured):
    clock, projs, data = cloud(active_fails=True)
    doc = Doc("Untitled")
    out = run(save(srv, captured, name="X", project_name="Empty"), clock, data, doc)
    assert "project 'Empty' (by name)" in out and "CONFIRMED" in out
    out = run(save(srv, captured, name="Y", project_name="Nope"), clock, data, Doc("Untitled"))
    assert "no project named 'Nope'" in out and "NOTHING WAS SAVED" in out


def test_existing_name_is_refused_before_saving(srv, captured):
    clock, projs, data = cloud()
    doc = Doc("Untitled")
    out = run(save(srv, captured, name="French Cleat Organic Hook",
                   project_name="_Project"), clock, data, doc)
    assert "already exists" in out and doc.saved_as == []
    assert "NOTHING WAS SAVED" in out


def test_single_project_fallback_does_not_ask_to_choose(srv, captured):
    clock, projs, data = cloud(active_fails=True, projects={"Only": []})
    out = run(save(srv, captured, name="Z"), clock, data, Doc("Untitled"))
    assert "using hub project 'Only'" in out and "Pass project_name" not in out


# ---------------------------------------------------------------- list_recent_designs

def test_list_recent_designs_falls_back_too(srv, captured):
    clock, projs, data = cloud(active_fails=True)
    captured.clear()
    srv.list_recent_designs()
    out = run(captured[0], clock, data, None)
    assert "using hub project '_Project'" in out
    assert "French Cleat Organic Hook  ::  urn:French Cleat Organic Hook" in out


def test_the_last_changed_design_comes_first(srv, captured):
    """ "recent" designs came in the order of the alphabet, and cut off after the limit"""
    import time
    clock, projs, data = cloud(projects={"P": ["Apple", "Box", "Cup", "Dish"]})
    day = int(time.mktime((2026, 11, 8, 12, 0, 0, 0, 0, -1)))
    files = projs[0].rootFolder.dataFiles
    for i, when in enumerate((day - 5 * 86400, day, day - 86400, day - 9 * 86400)):
        files.item(i).dateModified = when
    captured.clear()
    srv.list_recent_designs(limit=3)
    lines = run(captured[0], clock, data, None).splitlines()
    assert lines[-4:] == ["2026-11-08  Box  ::  urn:Box", "2026-11-07  Cup  ::  urn:Cup",
                          "2026-11-03  Apple  ::  urn:Apple", "(1 more - raise limit to see them)"]
