"""Tools running while another one waits.

Measured live: ping_fusion sent during a 4 s job was answered after 3.6 s,
although the add-in itself replied in 9 ms. FastMCP calls a plain function on
its event loop, so one long tool call held up every other one. Tools now run in
worker threads - which must not let two edits overtake each other."""
import asyncio
import json
import threading
import time

import pytest


def text(result):
    blocks = result[0] if isinstance(result, tuple) else result
    return "".join(getattr(b, "text", "") for b in blocks)


async def until(condition):
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("nothing happened for 5 s")


@pytest.fixture
def long_job(srv, monkeypatch):
    """run_fusion_code blocks, as during a long Fusion job, until released."""
    started, release = threading.Event(), threading.Event()

    def send(code, compact=True):
        started.set()
        assert release.wait(10)
        return "STATUS: OK"
    monkeypatch.setattr(srv, "_send", send)
    yield started, release
    release.set()


def test_status_tools_answer_during_a_long_job(srv, long_job, monkeypatch):
    started, release = long_job

    class Answer:
        status_code = 200

        def json(self):
            return {"protocol": 3, "listener_version": srv.SERVER_VERSION, "alive": True,
                    "busy": True, "current_job": "7", "idle_seconds": 1, "output": "alive",
                    "status": "running", "stdout": "", "traceback": "", "job_id": "7",
                    "elapsed_ms": 1}
    monkeypatch.setattr(srv.requests, "get", lambda *a, **k: Answer())
    args = {"job_status": {"job_id": "7"}, "explain_fillet_error": {"message": "ASM_X"}}

    async def go():
        job = asyncio.create_task(srv.mcp.call_tool("run_fusion_code", {"code": "slow"}))
        await until(started.is_set)
        for name in sorted(srv.STATUS_TOOLS):
            answer = await asyncio.wait_for(srv.mcp.call_tool(name, args.get(name, {})), 3)
            assert text(answer), name
        assert not job.done()
        release.set()
        assert "OK" in text(await job)
    asyncio.run(go())


def test_edits_run_one_at_a_time_in_the_order_they_arrived(srv, monkeypatch):
    """create_box and drill_hole sent together must not reach Fusion swapped."""
    log = []

    def send(code, compact=True):
        n = int(code)
        log.append(("start", n))
        time.sleep(0.02 if n % 2 else 0.001)      # the later one would finish first
        log.append(("end", n))
        return "STATUS: OK"
    monkeypatch.setattr(srv, "_send", send)

    async def go():
        await asyncio.gather(*(srv.mcp.call_tool("run_fusion_code", {"code": str(i)})
                               for i in range(8)))
    asyncio.run(go())
    assert log == [(what, i) for i in range(8) for what in ("start", "end")]


def test_a_tool_that_fails_does_not_block_the_next_one(srv, monkeypatch):
    def send(code, compact=True):
        if code == "bad":
            raise RuntimeError("boom")
        return "STATUS: OK"
    monkeypatch.setattr(srv, "_send", send)

    async def go():
        with pytest.raises(Exception, match="boom"):
            await srv.mcp.call_tool("run_fusion_code", {"code": "bad"})
        return await asyncio.wait_for(srv.mcp.call_tool("run_fusion_code", {"code": "ok"}), 3)
    assert "OK" in text(asyncio.run(go()))


def test_status_tools_exist_and_send_nothing_to_fusions_main_thread(srv, captured, monkeypatch):
    names = {t.name for t in asyncio.run(srv.mcp.list_tools())}
    assert srv.STATUS_TOOLS <= names and len(names) >= 60

    def no_post(*a, **k):
        raise AssertionError("a status tool queued a job")
    monkeypatch.setattr(srv.requests, "post", no_post)

    def offline(*a, **k):
        raise srv.requests.exceptions.ConnectionError("offline")
    monkeypatch.setattr(srv.requests, "get", offline)
    for name, args in (("ping_fusion", ()), ("heartbeat", ()), ("get_state", ()),
                       ("job_status", ("1",)), ("fusion_help", ()),
                       ("explain_fillet_error", ("ASM_X",))):
        getattr(srv, name)(*args)
    assert captured == []


def test_tools_keep_their_parameters_and_descriptions(srv):
    """Each tool is registered through a wrapper; the schema must not show it."""
    tools = {t.name: t for t in asyncio.run(srv.mcp.list_tools())}
    box = tools["create_box"]
    assert box.inputSchema["required"] == ["length_mm", "width_mm", "height_mm"]
    assert box.description.startswith(srv.create_box.__doc__.strip()[:30])
    assert not asyncio.iscoroutinefunction(srv.create_box)       # run_batch calls it plainly


def test_a_call_made_while_a_batch_is_collected_still_reaches_fusion(srv, monkeypatch):
    """The capture buffer was global: another thread's call would have been
    added to the batch and answered 'BATCHED' without ever running."""
    sent, answer = [], []

    class Ok:
        status_code = 200

        def json(self):
            return {"protocol": 3, "status": "ok", "stdout": "", "traceback": "",
                    "job_id": "1", "elapsed_ms": 1}

    def post(url, json=None, headers=None, timeout=None):
        sent.append(json["code"])
        return Ok()
    monkeypatch.setattr(srv.requests, "post", post)
    real = srv.create_box

    def box(**kw):
        t = threading.Thread(target=lambda: answer.append(srv.run_fusion_code("other = 1")))
        t.start()
        t.join(5)
        return real(**kw)
    box.__module__ = srv.__name__
    monkeypatch.setattr(srv, "create_box", box)
    srv.run_batch(json.dumps([{"tool": "create_box", "args": {
        "length_mm": 1, "width_mm": 1, "height_mm": 1}}]))
    assert sent[0].strip() == "other = 1" and "STATUS: OK" in answer[0]
    assert len(sent) == 2 and "other = 1" not in sent[1]
