"""File EOF must follow the currently owned worker, including after interruption."""

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from halo_voice_pipeline import live
from halo_voice_pipeline.audio import Player, now
from halo_voice_pipeline.interpreter import Interpreter
from halo_voice_pipeline.sockets import Context


@pytest.mark.parametrize("fail", [False, True], ids=["speech", "worker_error"])
async def test_live_drain_blocked_replacement_mt(monkeypatch, fail):
    old_started = asyncio.Event()
    join_entered = asyncio.Event()
    replacement_started = asyncio.Event()
    release = asyncio.Event()
    player = Player()
    sent = []
    drained = []

    async def translate(text):
        if text == "old":
            old_started.set()
            await asyncio.Event().wait()
        replacement_started.set()
        await release.wait()
        if fail:
            raise RuntimeError("replacement MT failed")
        return text

    async def say(text, row, gen, ctx, last):
        sent.append(text)
        player.push(gen, b"\x01\x11" * 640, row)
        player.render(bytearray(320), 160, None, False)
        return Context(gen, row)

    async def drain():
        drained.append(list(sent))
        while player.size:
            player.render(bytearray(320), 160, None, False)

    async def feed(pipe, *_):
        nonlocal active
        active = pipe
        join = pipe.jobs.join

        async def tracked_join():
            join_entered.set()
            await join()

        monkeypatch.setattr(pipe.jobs, "join", tracked_join)
        await pipe.transcript("old", True, now())
        await old_started.wait()

    active = None
    player.drain = drain
    speaker = SimpleNamespace(player=player, say=say, retire=AsyncMock(), finish=AsyncMock())
    monkeypatch.setattr(live, "api_key", lambda: "dummy")
    monkeypatch.setattr(live, "Ledger", lambda _: None)
    monkeypatch.setattr(live, "Player", lambda _: nullcontext(player))
    monkeypatch.setattr(live, "Captions", lambda _: nullcontext(lambda *_: None))
    monkeypatch.setattr(live, "Speaker", lambda *a, **kw: nullcontext(speaker))
    monkeypatch.setattr(live, "Translator", lambda: nullcontext(translate))
    monkeypatch.setattr(live, "whisper_asr", lambda: object())
    monkeypatch.setattr(Interpreter, "feed", feed)
    args = SimpleNamespace(local_asr=True, file="fixture.wav", early=False, frame=None, device=None)
    async with asyncio.timeout(4):
        task = asyncio.create_task(live.run(args))
        try:
            await join_entered.wait()
            old = active.worker
            await active.cut()
            await active.transcript("new", True, now())
            await replacement_started.wait()
            await asyncio.gather(old, return_exceptions=True)
            # Process callbacks triggered by retirement, with replacement MT still held.
            for _ in range(10):
                await asyncio.sleep(0)
            assert not drained, "playback drained while replacement MT was still blocked"
            assert not task.done()
            release.set()
            if fail:
                with pytest.raises(RuntimeError, match="replacement MT failed"):
                    await task
                assert not drained
            else:
                await task
                assert sent == ["new"] and drained == [["new"]]
                assert not player.size
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
