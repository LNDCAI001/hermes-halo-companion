"""Deterministic schedules for the independent review reproductions."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from halo_voice_pipeline.audio import Player, now
from halo_voice_pipeline.interpreter import Interpreter
from halo_voice_pipeline.sockets import Context, Scribe, Speaker

PCM = b"\x01\x10" * 320


class Fake:
    def __init__(self):
        self.player = Player()
        self.sent = []
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.finish = AsyncMock()

    async def retire(self, gen):
        self.started.set()
        await self.release.wait()

    async def interrupt(self, row=None):
        await self.retire(self.player.interrupt(row))

    async def say(self, text, row, gen, ctx=None, last=True):
        self.sent.append(text)
        return Context(gen, row)


async def identity(t):
    return t


async def test_detach_before_close():
    s = Fake()
    async with Interpreter(s, identity, lambda *_: None) as i:
        i.started = True
        task = asyncio.create_task(i.observe(PCM))
        await asyncio.wait_for(s.started.wait(), 1)
        await i.transcript("new", False, now())
        s.release.set()
        await task
        assert i.row.get("ko") == "new"


@pytest.mark.parametrize("block", ["mt", "ack"])
async def test_replacement_before_old_work_finishes(block):
    s = Fake()
    s.release.set()
    busy = asyncio.Event()
    gate = asyncio.Event()

    async def stall():
        busy.set()
        await gate.wait()

    async def translate(text):
        if text == "old" and block == "mt":
            await stall()
        return text

    async def finish(ctx):
        if ctx.generation == 0 and block == "ack":
            await stall()

    s.finish = finish
    async with Interpreter(s, translate, lambda *_: None) as i:
        await i.transcript("old", True, now())
        await asyncio.wait_for(busy.wait(), 1)
        await i.cut()
        await i.transcript("new", True, now())
        try:
            async with asyncio.timeout(0.4):
                while "new" not in s.sent:
                    await asyncio.sleep(0.005)
        finally:
            gate.set()


async def test_recognition_drop_without_next_frame():
    s = Fake()
    s.release.set()
    async with Interpreter(s, identity, lambda *_: None) as i:
        s.player.push(0, PCM, {})
        i.dropped()
        assert not s.player.size and s.player.generation == 1
        await asyncio.wait_for(s.started.wait(), 1)


async def test_saturated_control_path():
    s = Fake()
    s.release.set()
    async with Interpreter(s, identity, lambda *_: None) as i:
        for _ in range(80):
            await i.transcript("x", True, now())
        assert i.jobs.qsize() <= 32 and i.overloads > 0
        await asyncio.wait_for(i.cut(), 0.1)
        assert i.jobs.empty()


async def test_setup_timestamp():
    s = Speaker("dummy", SimpleNamespace(reserve=lambda **kw: None), Player())
    s.online = AsyncMock()
    s.send = AsyncMock()
    s.regions = ["local"]
    row = {}
    await s.say("hello", row, 0)
    assert row["request"] <= row["context_start"] <= row["context_ready"] <= row["tts_start"]


async def test_display_isolated_and_coalesced():
    caller = threading.get_ident()
    seen = []
    gate = threading.Event()

    def display(ko, en):
        seen.append((ko, threading.get_ident()))
        gate.wait(0.3)

    s = Fake()
    s.release.set()
    async with Interpreter(s, identity, display) as i:
        start = now()
        await i.transcript("first", False, now())
        await asyncio.sleep(0.02)
        for k in range(12):
            await i.transcript(str(k), False, now())
        await i.cut()
        gate.set()
        assert now() - start < 0.2
    assert len(seen) <= 2 and len({t for _, t in seen}) == 1 and seen[0][1] != caller


async def test_final_clears_standby_under_lock():
    s = Speaker("dummy", None, Player())
    ctx = s.standby = Context(0, {})
    s.contexts[ctx.id] = ctx
    async with s.lock:
        task = asyncio.create_task(s.receive(dict(contextId=ctx.id, isFinal=True)))
        await asyncio.sleep(0)
        assert not ctx.done.is_set()
    await task
    assert s.standby is None and ctx.done.is_set()
    await s.receive(dict(contextId=ctx.id, isFinal=True))


async def test_output_backpressure_interrupts_burst():
    p = Player()
    task = asyncio.create_task(p.enqueue(0, PCM * 200, {}))
    await asyncio.sleep(0.02)
    assert 0 < p.size <= 12 * 640 and not task.done()
    p.interrupt()
    await asyncio.wait_for(task, 0.2)
    assert not p.size


async def test_local_capture_detached():
    s = Fake()
    s.release.set()
    async with Interpreter(s, identity, lambda *_: None) as i:
        i.local_audio.extend(PCM)
        await i.cut()
        assert not i.local_audio


async def test_prefix_revision_cancels_prefetch():
    s = Fake()
    s.release.set()
    blocked = asyncio.Event()

    async def mt(text):
        if text == "old.":
            blocked.set()
            await asyncio.Event().wait()
        return text

    async with Interpreter(s, mt, lambda *_: None, early=True) as i:
        await i.transcript("old.", False, now())
        await asyncio.wait_for(blocked.wait(), 0.5)
        await i.transcript("new.", True, now())
        await asyncio.wait_for(i.jobs.join(), 0.5)
        assert s.sent == ["new."] and i.revisions >= 1


def test_safe_error_codes():
    from halo_voice_pipeline.errors import diagnostic

    a = diagnostic(TimeoutError("secretxyz"))
    assert "secretxyz" not in str(a) and a["code"] and a["run"]


def test_independent_evidence():
    import inspect

    from . import test_stream

    assert "summary(rows)" not in inspect.getsource(test_stream.test_results_recompute)


async def test_missing_silence_callback_reports_failure():
    s = Fake()
    s.release.set()
    rows = []
    async with Interpreter(s, identity, lambda *_: None, report=rows.append) as i:
        i.active = {"ko": "old"}
        await i.cut()
        async with asyncio.timeout(1.5):
            while not rows:
                await asyncio.sleep(0.01)
        assert rows[0]["stop_error"] == "NO_OUTPUT_CALLBACK"


@pytest.mark.parametrize("error", [OSError, BufferError, TimeoutError])
async def test_keepalive_recovers(monkeypatch, error):
    from halo_voice_pipeline import sockets

    monkeypatch.setattr(sockets, "KEEPALIVE", 0.005)
    sp = Speaker("dummy", None, Player())
    sp.ws = SimpleNamespace(close=AsyncMock())
    sp.online = AsyncMock(side_effect=error)
    task = asyncio.create_task(sp._keepalive())
    try:
        await asyncio.sleep(0.04)
        assert sp.ws.close.await_count > 0 and not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_supervised_fault_and_error_frames():
    s = Speaker("dummy", None, Player())

    async def fail():
        raise RuntimeError("private payload")

    s.spawn(fail())
    await asyncio.sleep(0.01)
    with pytest.raises(RuntimeError, match="TTS_BACKGROUND_FAILED"):
        await s.online()
    with pytest.raises(RuntimeError, match="TTS_REJECTED_TEXT"):
        await s.receive({"error": "invalid"})
    stt = Scribe("dummy", None, AsyncMock())
    with pytest.raises(RuntimeError, match="SCRIBE_QUOTA_EXCEEDED"):
        await stt.receive({"message_type": "quota_exceeded"})
    await stt.receive({"message_type": "partial_transcript", "text": ""})
    stt.handler.assert_awaited_once()


async def test_empty_revision_aborts_prefetch():
    s = Fake()
    s.release.set()
    async with Interpreter(s, identity, lambda *_: None, early=True) as i:
        await i.transcript("stop", False, now())
        await i.transcript("", False, now())
        assert i.prefetch is None
        await i.transcript("next", True, now())
        await i.jobs.join()
        assert s.sent == ["next"]


async def test_manual_commit_stability_gate():
    from halo_voice_pipeline.audio import ZERO

    s = Fake()
    async with Interpreter(s, identity, lambda *_: None, manual_ms=160) as pipe:
        pipe.scribe = SimpleNamespace(audio=AsyncMock(), commit=AsyncMock(), region="test")
        await pipe.input(PCM)
        await pipe.transcript("미완성", False, now())
        for _ in range(8):
            await pipe.input(ZERO)
        pipe.scribe.commit.assert_not_awaited()
        await pipe.transcript("문장입니다.", False, now() - 0.1)
        for _ in range(15):
            await pipe.input(ZERO)
        pipe.scribe.commit.assert_awaited_once()
        assert pipe.row["stable"]


async def test_overlap_uses_real_onset_path(monkeypatch):
    from halo_voice_pipeline import study

    s = Fake()
    s.release.set()
    monkeypatch.setattr(study, "read", lambda _: PCM)
    assert study.order(12)[0] == 1
    assert study.norm("안 녕.") == "안녕"
    async with Interpreter(s, identity, lambda *_: None) as pipe:
        pipe.started = True
        pipe.active = {"device": now()}
        s.player.push(0, PCM, pipe.active)

        async def callback():
            while not s.player.stops:
                await asyncio.sleep(0.002)
            s.player.render(bytearray(320), 160, None, False)

        data = {"id": 1}
        row, _ = await asyncio.gather(study.overlap(pipe, data), callback())
        assert data["barge_onset"] <= row["barge"] <= row["silence"]
        assert not s.player.size


@pytest.mark.parametrize("kind", [ValueError, FileNotFoundError, ConnectionError, BufferError])
def test_no_exception_bodies(kind):
    from halo_voice_pipeline.errors import diagnostic

    detail = diagnostic(ExceptionGroup("private", [kind("private")]))
    assert "private" not in str(detail) and detail["code"] != "PIPELINE_FAILURE"
