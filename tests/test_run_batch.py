"""run_batch: validation, and the fused program's stop_on_error behaviour.

The ops here are run_fusion_code snippets of plain Python, so the fused
program can actually be executed without Fusion."""
import ast
import contextlib
import io
import json

import pytest

from test_templates import ARGS


class FakeResponse:
    status_code = 200

    def json(self):
        return {"protocol": 3, "status": "ok", "stdout": "", "traceback": "",
                "job_id": "1", "elapsed_ms": 1, "stdout_bytes": 0}


@pytest.fixture
def fused(srv, monkeypatch):
    """Let batch collection run for real, but capture the ONE final request
    instead of sending it to a listener."""
    sent = []

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.append(json["code"])
        return FakeResponse()

    monkeypatch.setattr(srv.requests, "post", fake_post)
    return sent


def ops(*snippets):
    return json.dumps([{"tool": "run_fusion_code", "args": {"code": s}}
                       for s in snippets])


def execute(code):
    ns = {"progress": lambda msg: print("[progress] " + msg)}
    out = io.StringIO()
    err = None
    with contextlib.redirect_stdout(out):
        try:
            exec(compile(code, "<batch>", "exec"), ns)
        except (Exception, SystemExit) as e:
            err = e
    return out.getvalue(), err


def test_rejects_non_batchable_tool_without_side_effects(srv, fused):
    res = srv.run_batch('[{"tool":"clear_document","args":{}}]')
    assert res.startswith("ERROR") and "cannot be batched" in res
    assert fused == []


def test_rejects_unknown_tool(srv, fused):
    assert "unknown tool" in srv.run_batch('[{"tool":"nope","args":{}}]')
    assert fused == []


def test_passes_a_tools_own_validation_message_through(srv, fused):
    res = srv.run_batch('[{"tool":"fillet_edges","args":{"radius_mm":1,"which":"sides"}}]')
    assert "rejected before anything ran" in res and "which must be" in res
    assert fused == []


def test_stops_on_a_printed_failure_not_only_on_exceptions(srv, fused):
    srv.run_batch(ops("print('fine')",
                      "print('*** JOINT NOT CREATED ***')",
                      "print('SHOULD NOT RUN')"))
    out, err = execute(fused[0])
    assert isinstance(err, RuntimeError) and "batch STOPPED at op 1" in str(err)
    assert "fine" in out and "SHOULD NOT RUN" not in out


def test_stops_on_an_exception(srv, fused):
    srv.run_batch(ops("raise ValueError('boom')", "print('SHOULD NOT RUN')"))
    out, err = execute(fused[0])
    assert isinstance(err, ValueError)
    assert "op 0 (run_fusion_code) FAILED" in out and "SHOULD NOT RUN" not in out


def test_continue_mode_runs_everything_and_lists_the_failures(srv, fused):
    srv.run_batch(ops("print('ERROR: no component')", "raise ValueError('x')",
                      "print('last')"), stop_on_error=False)
    out, err = execute(fused[0])
    assert err is None and "last" in out
    assert "op(s) [0, 1] FAILED or flagged" in out


def test_clean_summaries_do_not_trip_the_stop(srv, fused):
    # lowercase counters in a clean summary must not read as failures
    srv.run_batch(ops("print('wrap_cut done: ok=3 no-op=0 failed=0')",
                      "print('CONFIRMED: exported STEP')", "print('last')"))
    out, err = execute(fused[0])
    assert err is None and "all 3 op(s) ok" in out


def test_ops_are_not_reindented(srv, fused):
    srv.run_batch(ops('s = """line1\nline2"""\nprint(repr(s))'))
    out, _ = execute(fused[0])
    assert repr("line1\nline2") in out


def test_a_malformed_op_is_an_error_message(srv, fused):
    for bad in ('["create_box"]', '[{"tool":"create_box","args":[1]}]'):
        assert srv.run_batch(bad).startswith("ERROR: op 0: each operation must be")
    assert fused == []


def test_continue_mode_survives_sys_exit(srv, fused):
    srv.run_batch(ops("import sys; sys.exit()", "print('last')"), stop_on_error=False)
    out, err = execute(fused[0])
    assert err is None and "last" in out and "op(s) [0] FAILED" in out


def _bound(code):
    """names that running this code leaves behind (a comprehension's are its own)"""
    out, inner = set(), set()
    for n in ast.walk(ast.parse(code)):
        if isinstance(n, ast.comprehension):
            inner |= {(m.lineno, m.col_offset) for m in ast.walk(n.target) if isinstance(m, ast.Name)}
    for top in ast.parse(code).body:
        local = isinstance(top, (ast.FunctionDef, ast.ClassDef))
        for n in [top] if local else ast.walk(top):
            if isinstance(n, (ast.FunctionDef, ast.ClassDef)):
                out.add(n.name)
            elif (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                  and (n.lineno, n.col_offset) not in inner):
                out.add(n.id)
            elif isinstance(n, (ast.Import, ast.ImportFrom)):
                out |= {a.asname or a.name for a in n.names}
    return out


def test_no_tool_overwrites_the_batch_runners_own_variables(srv, fused):
    """The operations share one namespace with the code that runs them: a helper called
    _mcp_name once replaced the tool's name in every progress line."""
    batch = json.dumps([{"tool": t, "args": ARGS.get(t, {})} for t in sorted(srv.BATCHABLE)])
    res = srv.run_batch(batch)
    assert len(fused) == 1, res
    runner = _bound(fused[0])
    assert {"_mcp_name", "_mcp_src", "_MCP_OPS"} <= runner
    line = next(ln for ln in fused[0].splitlines() if ln.startswith("_MCP_OPS = "))
    done = ast.literal_eval(line[len("_MCP_OPS = "):])
    assert len(done) == len(srv.BATCHABLE)
    for _i, tool, code in done:
        assert _bound(code) & runner == set(), tool


def test_a_stopped_batch_says_what_went_wrong_once(srv, monkeypatch):
    """nine lines of traceback stood under every batch that had stopped"""
    trace = 'Traceback (most recent call last):\n  File "MCPListener.py", line 761\n  File "<mcp>", line 99\n'
    stop = "batch STOPPED at op 1 (x): its output reports '***'. Ops after it were NOT run."

    def answer(text):
        class Failed(FakeResponse):
            def json(self):
                return dict(FakeResponse.json(self), status="error", stdout="--- [1] x ---\n*** NO ***\n",
                            traceback=trace + text)
        monkeypatch.setattr(srv.requests, "post", lambda *a, **kw: Failed())
        return srv.run_batch(ops("print(1)", "print(2)"))
    text = answer("RuntimeError: " + stop + "\n")
    assert "*** NO ***" in text and text.rstrip().endswith(stop)
    assert "Traceback" not in text and "TRACEBACK" not in text and "RuntimeError" not in text
    # an error in the program itself keeps the way to it
    text = answer("ValueError: boom\n")
    assert "Traceback" in text and "line 99" in text and "ValueError: boom" in text
    assert text.count("*** NO ***") == 1
