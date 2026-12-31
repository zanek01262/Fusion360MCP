"""MCPListener outside Fusion: the request guard over real HTTP, the job
store and watchdog, the token file, and the injected lookup helpers."""
import http.client
import json
import os
import socket
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from conftest import volume_of

TOKEN = "test-token-123"


@pytest.fixture
def server(lst):
    """The real RequestHandler on a random localhost port."""
    lst._token[0] = TOKEN
    httpd = lst.ThreadingHTTPServer(("127.0.0.1", 0), lst.RequestHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()
    lst._token[0] = None


def call(port, method, path, body=None, headers=None, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest(method, path, skip_host=True)
    conn.putheader("Host", host or "127.0.0.1:%d" % port)
    for k, v in (headers or {}).items():
        conn.putheader(k, v)
    data = body.encode("utf-8") if body is not None else b""
    conn.putheader("Content-Length", str(len(data)))
    conn.endheaders(data)
    r = conn.getresponse()
    out = r.status, json.loads(r.read() or b"{}")
    conn.close()
    return out


AUTH = {"X-MCP-Token": TOKEN}
CODE = json.dumps({"code": "print(1)"})


def test_ping_needs_no_token(server):
    status, d = call(server, "GET", "/ping")
    assert status == 200 and d["protocol"] == 3


def test_state_and_jobs_need_the_token(server):
    assert call(server, "GET", "/state")[0] == 401
    assert call(server, "GET", "/job/1")[0] == 401
    assert call(server, "GET", "/state", headers=AUTH)[0] == 200


def test_browser_style_post_without_token_is_refused_and_not_queued(server, lst):
    """What a web page can send with no CORS preflight: text/plain, no custom
    header. It used to be executed."""
    n = len(lst._jobs)
    status, d = call(server, "POST", "/exec", CODE,
                     headers={"Content-Type": "text/plain;charset=UTF-8"})
    assert status == 401 and d["error"] == "bad_token"
    assert d["protocol"] == 3        # so the server can explain the refusal
    assert len(lst._jobs) == n


def test_wrong_token_is_refused(server):
    assert call(server, "POST", "/exec", CODE, headers={"X-MCP-Token": "guess"})[0] == 401


def test_dns_rebinding_host_is_refused_even_with_the_token(server):
    status, d = call(server, "POST", "/exec", CODE, headers=AUTH,
                     host="attacker.example:8765")
    assert status == 403 and d["error"] == "forbidden_host"
    assert call(server, "GET", "/ping", host="attacker.example")[0] == 403


def test_authorised_post_is_queued(server, lst):
    status, d = call(server, "POST", "/exec", CODE, headers=AUTH)
    assert status == 200 and d["status"] == "queued"
    assert d["job_id"] in lst._jobs
    status, _ = call(server, "POST", "/exec", CODE, headers=AUTH,
                     host="localhost:%d" % server)
    assert status == 200


def test_no_token_configured_refuses_everything(server, lst):
    lst._token[0] = None             # listener not fully started
    assert call(server, "POST", "/exec", CODE, headers=AUTH)[0] == 401


# ---------------------------------------------------------------- job store

def test_overrun_is_flagged_but_the_job_still_finishes_ok(lst):
    job = {"id": "t1", "status": "running", "code": "print('done')",
           "started": time.time() - 100, "budget_s": 1.0, "stdout": [],
           "traceback": "", "finished": None, "elapsed_ms": None}
    lst._jobs["t1"] = job
    try:
        lst._flag_overruns(time.time())
        assert job["budget_exceeded"] and job["status"] == "running"
        job["status"] = "queued"
        lst._execute_job(job)
        assert job["status"] == "ok"        # used to stay 'timeout' forever
        env = lst._envelope(job)
        assert env["status"] == "ok" and env["budget_exceeded"] is True
        assert "done" in env["stdout"]
    finally:
        lst._jobs.pop("t1", None)


def test_watchdog_exits_when_stopped(lst):
    ev = threading.Event()
    t = threading.Thread(target=lst._watchdog, args=(ev,), daemon=True)
    t.start()
    ev.set()
    t.join(timeout=3)
    assert not t.is_alive()


def test_token_file_is_written_and_removed(lst, tmp_path, monkeypatch):
    monkeypatch.setattr(lst, "TOKEN_DIR", str(tmp_path / ".fusion_mcp"))
    monkeypatch.setattr(lst, "TOKEN_PATH", str(tmp_path / ".fusion_mcp" / "listener_token"))
    tok = lst._write_token()
    with open(lst.TOKEN_PATH, encoding="utf-8") as f:
        assert f.read() == tok and len(tok) >= 32
    if sys.platform != "win32":
        assert (os.stat(lst.TOKEN_PATH).st_mode & 0o777) == 0o600
    lst._remove_token()
    assert not os.path.exists(lst.TOKEN_PATH) and lst._token[0] is None


# ---------------------------------------------------------------- helpers

def occ(name, comp, path=None):
    return SimpleNamespace(name=name, fullPathName=path or name,
                           component=SimpleNamespace(name=comp))


@pytest.fixture
def helpers(lst):
    """The helper source exactly as injected into every job, against a fake
    design with one Lid and two copies of Screw."""
    root = SimpleNamespace(name="root", allOccurrences=[
        occ("Lid:1", "Lid"), occ("Screw:1", "Screw"),
        occ("Screw:2", "Screw", path="Sub:1+Screw:2")])
    ns = {"adsk": None, "app": None}
    exec(compile(lst._HELPER_SOURCE, "<helpers>", "exec"), ns)
    ns["_require_design"] = lambda: SimpleNamespace(rootComponent=root)
    ns["root"] = root
    return ns


def test_find_occurrence_picks_one_copy_by_name(helpers):
    assert helpers["find_occurrence"]("Screw:2").name == "Screw:2"
    assert helpers["find_occurrence"]("Sub:1+Screw:2").name == "Screw:2"
    assert helpers["find_occurrence"]("Lid").name == "Lid:1"   # unambiguous


def test_find_occurrence_refuses_an_ambiguous_component_name(helpers):
    with pytest.raises(RuntimeError, match=r"2 occurrences \(Screw:1, Screw:2\)"):
        helpers["find_occurrence"]("Screw")


def test_find_occurrence_miss_lists_what_exists(helpers):
    with pytest.raises(RuntimeError, match="Available: Lid:1"):
        helpers["find_occurrence"]("Lidd")


def test_find_component_never_falls_back_to_root(helpers):
    assert helpers["find_component"]("") is helpers["root"]
    assert helpers["find_component"]("Screw:2").name == "Screw"
    with pytest.raises(RuntimeError, match="no component named 'lid'"):
        helpers["find_component"]("lid")


# ---------------------------------------------------------------- active doc

class Doc:
    """Identity equality, like distinct Fusion documents."""


def test_active_index_uses_names_when_unique(lst):
    docs = [Doc(), Doc()]
    ids = [{"name": "A"}, {"name": "B"}]
    assert lst._active_index(docs, ids, docs[1], "B") == 1


def test_active_index_breaks_a_name_tie_by_identity(lst):
    docs = [Doc(), Doc()]
    ids = [{"name": "Untitled"}, {"name": "Untitled"}]
    assert lst._active_index(docs, ids, docs[1], "Untitled") == 1


def test_active_index_reports_ambiguity_instead_of_guessing(lst):
    class NeverEqual:
        def __eq__(self, other):
            return False
    docs = [NeverEqual(), NeverEqual()]
    ids = [{"name": "Untitled"}, {"name": "Untitled"}]
    assert lst._active_index(docs, ids, object(), "Untitled") == -1


# ---------------------------------------------------------------- other clients
# Two chats once drove one Fusion document at the same time; one deleted
# features the other had just built, and the only clue was a skipped job id.

def client(cid):
    return {"X-MCP-Token": TOKEN, "X-MCP-Client": "%s pid %s" % (cid, cid)}


def test_another_clients_jobs_are_reported(server, lst):
    lst._client_log.clear()
    call(server, "POST", "/exec", CODE, headers=client("aaa"))
    call(server, "POST", "/exec", CODE, headers=client("bbb"))
    call(server, "POST", "/exec", CODE, headers=client("bbb"))
    status, d = call(server, "POST", "/exec", CODE, headers=client("aaa"))
    (other,) = d["other_clients"]
    assert other["client"] == "pid bbb" and other["jobs"] == 2


def test_only_jobs_since_your_last_call_count(server, lst):
    lst._client_log.clear()
    call(server, "POST", "/exec", CODE, headers=client("bbb"))
    call(server, "POST", "/exec", CODE, headers=client("aaa"))
    status, d = call(server, "POST", "/exec", CODE, headers=client("aaa"))
    assert d["other_clients"] == []     # bbb's job came before aaa's last one


def test_a_new_client_sees_recent_activity(server, lst):
    lst._client_log.clear()
    call(server, "POST", "/exec", CODE, headers=client("bbb"))
    status, d = call(server, "POST", "/exec", CODE, headers=client("new"))
    assert [o["client"] for o in d["other_clients"]] == ["pid bbb"]


def test_ping_and_state_report_recent_other_clients(server, lst):
    lst._client_log.clear()
    call(server, "POST", "/exec", CODE, headers=client("bbb"))
    _, ping = call(server, "GET", "/ping", headers=client("aaa"))
    _, state = call(server, "GET", "/state", headers=client("aaa"))
    assert ping["other_clients"][0]["client"] == "pid bbb"
    assert state["other_clients"][0]["jobs"] == 1
    _, own = call(server, "GET", "/ping", headers=client("bbb"))
    assert own["other_clients"] == []


def test_a_client_without_an_id_is_still_tracked(server, lst):
    lst._client_log.clear()
    call(server, "POST", "/exec", CODE, headers=AUTH)          # older server
    _, d = call(server, "POST", "/exec", CODE, headers=client("aaa"))
    assert "no id" in d["other_clients"][0]["client"]


def test_raw_code_has_math_without_an_import(lst):
    ns = {"adsk": None, "app": None}
    exec(compile(lst._HELPER_SOURCE, "<helpers>", "exec"), ns)
    assert ns["math"].pi > 3.14


# ---------------------------------------------------------------- running jobs

@pytest.fixture
def queue(lst):
    """Add queued jobs the way /exec does, minus the custom event."""
    ids = []

    def add(jid, code):
        lst._jobs[jid] = {"id": jid, "status": "queued", "code": code, "stdout": [],
                          "traceback": "", "started": None, "finished": None,
                          "budget_s": 60.0, "elapsed_ms": None}
        ids.append(jid)
        return lst._jobs[jid]
    yield add
    for jid in ids:
        lst._jobs.pop(jid, None)
    lst._busy[0] = False


def test_sys_exit_in_a_job_ends_it_and_does_not_escape(lst, queue):
    """SystemExit is not an Exception: it escaped into Fusion's event loop and
    the job stayed 'running' forever."""
    job = queue("exit", "import sys\nprint('before')\nsys.exit('stop here')")
    lst._execute_job(job)
    assert job["status"] == "error" and "SystemExit: stop here" in job["traceback"]
    assert "before" in lst._envelope(job)["stdout"]
    assert lst._busy[0] is False


def test_a_job_arriving_during_doevents_waits_its_turn(lst, queue, monkeypatch):
    """adsk.doEvents() inside a job delivers the next job's event. It used to
    run nested, clear the outer job's output and report busy=False."""
    seen = {}
    outer = queue("outer", "print('outer start')\nadsk.doEvents()\nprint('outer end')")
    inner = queue("inner", "print('inner')")

    def do_events():
        lst._dispatch("inner")
        seen.update(inner=inner["status"], busy=lst._busy[0], current=lst._current_job[0],
                    live="".join(lst._live_stdout))
    monkeypatch.setattr(lst.adsk, "doEvents", do_events, raising=False)
    lst._dispatch("outer")
    assert seen == {"inner": "queued", "busy": True, "current": "outer",
                    "live": "outer start\n"}
    assert "".join(outer["stdout"]) == "outer start\nouter end\n"
    assert inner["status"] == "ok" and "".join(inner["stdout"]) == "inner\n"
    assert inner["started"] >= outer["finished"]


def test_only_an_exception_means_a_job_was_not_dispatched(server, lst, monkeypatch):
    """Live Fusion returns False from fireCustomEvent even though it queues and
    delivers the event, whatever its documentation says. Trusting that value
    failed every job."""
    app = SimpleNamespace(fireCustomEvent=lambda *a: False)
    monkeypatch.setattr(lst.adsk.core.Application, "get", lambda: app)
    _, d = call(server, "POST", "/exec", CODE, headers=AUTH)
    assert lst._jobs[d["job_id"]]["status"] == "queued"

    def refuse(*a):
        raise RuntimeError("not registered")
    app.fireCustomEvent = refuse
    _, d = call(server, "POST", "/exec", CODE, headers=AUTH)
    assert lst._jobs[d["job_id"]]["status"] == "error"


# ---------------------------------------------------------------- responses

def test_every_response_carries_the_protocol(server):
    """A missing protocol reads as 'old listener'. The stability guard left it
    out, so refusing a dangerous call was reported as PROTOCOL MISMATCH."""
    danger = json.dumps({"code": "f.defineAsFreeMove(x)"})
    for args in (("POST", "/exec", danger), ("POST", "/exec", "not json"),
                 ("GET", "/job/none")):
        _, d = call(server, *args, headers=AUTH)
        assert d["protocol"] == 3 and d["listener_version"], args


@pytest.mark.parametrize("body", [
    {"code": 5}, {"code": "1", "wait_s": "soon"}, ["code"]])
def test_malformed_requests_get_a_400_not_a_dropped_connection(server, lst, body):
    n = len(lst._jobs)
    status, d = call(server, "POST", "/exec", json.dumps(body), headers=AUTH)
    assert status == 400 and d["status"] == "error" and len(lst._jobs) == n


def test_null_budget_means_the_default(server, lst):
    status, d = call(server, "POST", "/exec", json.dumps({"code": "1", "budget_s": None}),
                     headers=AUTH)
    assert status == 200
    assert lst._jobs[d["job_id"]]["budget_s"] == lst.DEFAULT_BUDGET_S


def test_a_refused_request_with_a_large_body_still_gets_its_401(server):
    # unread data in a closing socket resets it: the client saw a connection
    # error instead of the message saying how to fix the token
    big = json.dumps({"code": "#" * 4_000_000})
    for _ in range(5):
        assert call(server, "POST", "/exec", big, headers={"X-MCP-Token": "old"})[0] == 401


# ---------------------------------------------------------------- start / stop

@pytest.fixture
def startable(lst, tmp_path, monkeypatch):
    """run() / stop() for real, on a free port, with a private token file."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    boxes = []
    monkeypatch.setattr(lst, "PORT", port)
    monkeypatch.setattr(lst, "TOKEN_DIR", str(tmp_path))
    monkeypatch.setattr(lst, "TOKEN_PATH", str(tmp_path / "listener_token"))
    monkeypatch.setattr(lst, "ui", SimpleNamespace(messageBox=boxes.append))
    yield port, boxes
    lst.stop(None)


def test_stop_then_run_serves_again(lst, startable):
    port, boxes = startable
    for _ in range(2):
        lst.run(None)
        assert call(port, "GET", "/ping")[0] == 200
        lst.stop(None)
        assert not os.path.exists(lst.TOKEN_PATH)
    assert not any("failed" in b for b in boxes)


def test_a_second_listener_fails_without_disturbing_the_first(lst, startable):
    """Windows let two processes share the port; the second also replaced the
    token file, locking out the first one's clients."""
    port, boxes = startable
    first = lst.ListenerServer(("127.0.0.1", port), lst.RequestHandler)
    try:
        with open(lst.TOKEN_PATH, "w", encoding="utf-8") as f:
            f.write("the-first-listeners-token")
        lst.run(None)
        assert "failed to start" in boxes[-1] and "another Fusion window" in boxes[-1]
        with open(lst.TOKEN_PATH, encoding="utf-8") as f:
            assert f.read() == "the-first-listeners-token"
        assert lst._httpd is None and lst._stop_event[0] is None
    finally:
        first.server_close()


# ---------------------------------------------------------------- fillet check

def test_an_ordinary_fillet_is_within_the_expected_volume(lst, capsys):
    """A 90-degree edge loses (1 - pi/4)*r^2 per mm. The old 'maximum' of
    0.1*r^2 was exceeded by every normal fillet."""
    ns = {"adsk": None, "app": None}
    exec(compile(lst._HELPER_SOURCE, "<helpers>", "exec"), ns)
    real_mm3 = (1 - ns["math"].pi / 4) * 2.0 ** 2 * 50.0
    assert ns["fillet_volume_sanity"](2.0, 50.0, -real_mm3 / 1000.0) is True
    assert "volume delta 42.92 mm^3 (expected ~43.00 mm^3" in capsys.readouterr().out
    assert ns["fillet_volume_sanity"](2.0, 50.0, 10 * real_mm3 / 1000.0) is False


# ---------------------------------------------------------------- volume

class FastBody:
    """A design body: the cheap property works, the exact one is slow."""

    def __init__(self, low, exact=None):
        self.low, self.exact = low, exact

    def getPhysicalProperties(self, accuracy):
        return SimpleNamespace(volume=self.low)

    @property
    def volume(self):
        if self.exact is None:
            raise AssertionError("read the slow exact volume")
        return self.exact


def test_volume_comes_from_the_fast_property():
    assert volume_of(FastBody(28.475783602)) == 28.475783602


def test_a_temporary_body_falls_back_to_the_exact_volume():
    """Measured live: the fast property is 0 for a TemporaryBRepManager body."""
    assert volume_of(FastBody(0.0, exact=1.5)) == 1.5


def test_an_unreadable_volume_is_zero():
    assert volume_of(SimpleNamespace()) == 0.0


# ---------------------------------------------------------------- waiting

@pytest.fixture
def fusion(lst, monkeypatch):
    """Run each fired job at once on another thread, as Fusion's main thread does."""
    monkeypatch.setattr(lst, "_cheap_state_snapshot", lambda: {})
    monkeypatch.setattr(lst, "_fire", lambda jid: threading.Thread(
        target=lst._dispatch, args=(jid,), daemon=True).start() or True)


def sync(port, code, **kw):
    return call(port, "POST", "/exec_sync", json.dumps(dict(code=code, **kw)), headers=AUTH)[1]


def test_a_finished_job_is_answered_at_once(server, lst, fusion):
    """The result was looked for every 0.1 s, so 20 jobs of 5 ms took over 2 s."""
    t = time.perf_counter()
    for i in range(20):
        d = sync(server, "import time\ntime.sleep(0.005)\nprint(%d)" % i)
        assert d["status"] == "ok" and d["stdout"] == "%d\n" % i
    assert time.perf_counter() - t < 1.0


def test_the_answer_does_not_wait_for_the_state_snapshot(server, lst, fusion, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(lst, "_cheap_state_snapshot", lambda: release.wait(5) or {})
    try:
        t = time.perf_counter()
        d = sync(server, "print(1)")
        assert d["status"] == "ok" and d["stdout"] == "1\n" and time.perf_counter() - t < 2
    finally:
        release.set()


def test_a_failed_job_is_answered_at_once(server, lst, fusion):
    t = time.perf_counter()
    assert "ZeroDivisionError" in sync(server, "1/0", wait_s=30)["traceback"]
    assert time.perf_counter() - t < 2


def test_a_job_that_cannot_be_dispatched_does_not_use_up_the_wait(server, lst, monkeypatch):
    monkeypatch.setattr(lst, "_fire", lambda jid: False)
    t = time.perf_counter()
    d = sync(server, "print(1)", wait_s=30)
    assert d["status"] == "error" and "could not fire" in d["traceback"]
    assert time.perf_counter() - t < 2


@pytest.mark.parametrize("wait", [0.05, 0, -3, float("nan")])
def test_a_job_still_going_is_reported_when_the_wait_ends(server, lst, monkeypatch, wait):
    monkeypatch.setattr(lst, "_fire", lambda jid: True)         # Fusion never gets to it
    d = sync(server, "print(1)", wait_s=wait)
    assert d["status"] == "queued" and "STILL RUNNING" in d["output"]


def test_an_endless_wait_is_accepted(server, lst, fusion):
    assert sync(server, "print(1)", wait_s=float("inf"))["status"] == "ok"
