"""run_fusion_code_safe: execute the generated wrapper against a fake timeline.

The fake mirrors two Fusion behaviours that caused real bugs:
- a timeline item (TimelineObject) has NO deleteMe - only its .entity does.
  The 1.8.1 wrapper called item.deleteMe(), swallowed the AttributeError and
  printed ROLLED BACK anyway;
- items are identified by entity token. The 1.9.x wrapper counted items, so a
  call that deleted one feature and created three looked like "+2": it removed
  two of the three, left one, and still printed ROLLED BACK."""
import contextlib
import io
import itertools

import pytest

_tokens = itertools.count(1)


class FakeEntity:
    def __init__(self, tl, fail=False):
        self.tl, self.fail, self.item = tl, fail, None
        self.entityToken = "tok-%d" % next(_tokens)

    def deleteMe(self):
        if self.fail:
            raise RuntimeError("cannot delete")
        self.tl.items.remove(self.item)
        if self.tl.markerPosition > len(self.tl.items):
            self.tl.markerPosition = len(self.tl.items)


class FakeItem:            # like TimelineObject: deliberately no deleteMe
    def __init__(self, entity, name):
        self.entity, self.name = entity, name


class FakeTimeline:
    def __init__(self, n=0, marker=None):
        self.items = []
        self.markerPosition = 0
        for i in range(n):
            self.add("Old%d" % (i + 1))
        if marker is not None:
            self.markerPosition = marker

    @property
    def count(self):
        return len(self.items)

    def item(self, i):
        return self.items[i]

    def add(self, name="New", fail=False):
        """New features are inserted AT the marker, as in Fusion."""
        ent = FakeEntity(self, fail)
        it = FakeItem(ent, name)
        ent.item = it
        self.items.insert(self.markerPosition, it)
        self.markerPosition += 1
        return it

    def delete(self, name):
        it = next(i for i in self.items if i.name == name)
        it.entity.deleteMe()

    def names(self):
        return [i.name for i in self.items]


class FakeDesign:
    def __init__(self, tl):
        self.timeline = tl


def run_safe(srv, captured, user_code, tl, probe=False):
    captured.clear()
    srv.run_fusion_code_safe(user_code, probe=probe)
    ns = {"_require_design": lambda: FakeDesign(tl), "tl": tl}
    out = io.StringIO()
    err = None
    with contextlib.redirect_stdout(out):
        try:
            exec(compile(captured[0], "<safe>", "exec"), ns)
        except (Exception, SystemExit) as e:   # the wrapper re-raises the error
            err = e
    return out.getvalue(), err


def test_rolls_back_features_created_by_the_call(srv, captured):
    tl = FakeTimeline(n=2)
    out, err = run_safe(srv, captured, "tl.add('A')\ntl.add('B')\nraise ValueError('boom')", tl)
    assert err is not None and "boom" in str(err)
    assert "ROLLED BACK after error: removed the 2 feature(s)" in out
    assert tl.names() == ["Old1", "Old2"]


def test_delete_then_create_is_undone_exactly(srv, captured):
    """The case counting got wrong: delete one, create three, fail."""
    tl = FakeTimeline(n=3)
    out, err = run_safe(srv, captured,
                        "tl.delete('Old2')\ntl.add('X')\ntl.add('Y')\ntl.add('Z')\n"
                        "raise ValueError('boom')", tl)
    assert tl.names() == ["Old1", "Old3"]          # X, Y and Z all gone
    assert "removed the 3 feature(s)" in out
    assert "DELETED 1 pre-existing feature(s) (Old2)" in out


def test_reports_incomplete_rollback_instead_of_claiming_success(srv, captured):
    tl = FakeTimeline(n=1)
    out, err = run_safe(srv, captured,
                        "tl.add('A')\ntl.add('Stuck', fail=True)\nraise ValueError('boom')", tl)
    assert "ROLLED BACK" not in out
    assert "ROLLBACK INCOMPLETE: 1 of 2" in out and "(Stuck)" in out
    assert tl.names() == ["Old1", "Stuck"]


def test_keeps_features_that_were_already_past_a_rolled_back_marker(srv, captured):
    tl = FakeTimeline(n=3, marker=1)          # Old2 and Old3 are "rolled back"
    out, _ = run_safe(srv, captured, "tl.add('New')\nraise ValueError('boom')", tl)
    assert "ROLLED BACK" in out
    assert tl.names() == ["Old1", "Old2", "Old3"]


def test_error_before_any_feature(srv, captured):
    tl = FakeTimeline(n=2)
    out, err = run_safe(srv, captured, "raise ValueError('early')", tl)
    assert "nothing to roll back" in out and err is not None
    assert tl.count == 2


def test_direct_modelling_document_says_there_is_no_rollback(srv, captured):
    captured.clear()
    srv.run_fusion_code_safe("raise ValueError('x')")

    class NoTimeline:
        @property
        def timeline(self):
            raise RuntimeError("direct modelling")

    ns = {"_require_design": lambda: NoTimeline()}
    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(Exception):
        exec(compile(captured[0], "<safe>", "exec"), ns)
    assert "NO ROLLBACK" in out.getvalue()


def test_success_commits_and_preserves_multiline_strings(srv, captured):
    tl = FakeTimeline()
    out, err = run_safe(srv, captured, 's = """line1\nline2"""\nprint(repr(s))', tl)
    assert err is None and "[safe] committed" in out
    # the 1.8.1 wrapper re-indented this into 'line1\n    line2'
    assert repr("line1\nline2") in out


def test_traceback_line_numbers_are_the_users(srv, captured):
    tl = FakeTimeline()
    _, err = run_safe(srv, captured, "x = 1\ny = 2\nraise ValueError('line three')", tl)
    assert 'File "<mcp>", line 3' in str(err)


# ---------------------------------------------------------------- probe mode

def test_probe_runs_reports_and_keeps_nothing(srv, captured):
    tl = FakeTimeline(n=1)
    out, err = run_safe(srv, captured, "tl.add('Trial fillet')\nprint('volume delta -12.3')",
                        tl, probe=True)
    assert err is None
    assert "volume delta -12.3" in out
    assert "probe rolled back: removed the 1 feature(s)" in out
    assert "nothing was kept" in out and "committed" not in out
    assert tl.names() == ["Old1"]


def test_probe_that_deletes_existing_features_says_so_loudly(srv, captured):
    tl = FakeTimeline(n=2)
    out, _ = run_safe(srv, captured, "tl.delete('Old1')", tl, probe=True)
    assert "*** this call DELETED 1 pre-existing feature(s) (Old1)" in out


# ---------------------------------------------------------------- what counts as "new"

def test_a_changed_token_never_gets_an_existing_feature_deleted(srv, captured):
    """Fusion's docs: a token 'can be different over time' for the same entity,
    and tokens must not be compared to tell entities apart. Rollback did - so
    a pre-existing feature whose token changed was deleted as 'created'."""
    tl = FakeTimeline(n=3)
    out, _ = run_safe(srv, captured,
                      "tl.items[0].entity.entityToken = 'a-new-token'\n"
                      "tl.add('X')\nraise ValueError('boom')", tl)
    assert tl.names() == ["Old1", "Old2", "Old3"]
    assert "removed the 1 feature(s)" in out and "DELETED" not in out


def test_an_unreadable_item_does_not_shift_the_rollback(srv, captured):
    """Items that failed to read were skipped, so every later index was off by
    one and rollback deleted the neighbour of what it meant to."""
    tl = FakeTimeline(n=2)

    class Unreadable:
        @property
        def name(self):
            raise RuntimeError("no name")
        entity = property(lambda self: None)
    tl.items.insert(0, Unreadable())
    tl.markerPosition += 1
    run_safe(srv, captured, "tl.add('X')\nraise ValueError('boom')", tl)
    assert [i.name for i in tl.items[1:]] == ["Old1", "Old2"]


def test_sys_exit_is_rolled_back_too(srv, captured):
    tl = FakeTimeline(n=1)
    out, err = run_safe(srv, captured, "tl.add('A')\nimport sys\nsys.exit()", tl)
    assert err is not None and "ROLLED BACK after error" in out
    assert tl.names() == ["Old1"]
