"""Retirement must also be safe during output drain and threaded fallback decode."""

import asyncio
import threading
from unittest.mock import AsyncMock

from halo_voice_pipeline import interpreter
from halo_voice_pipeline.audio import ZERO, now
from halo_voice_pipeline.interpreter import Interpreter

from .test_revision import PCM, Fake, identity


async def test_rotation_during_playback_drain():
    speaker = Fake()
    speaker.release.set()
    translating = asyncio.Event()
    release = asyncio.Event()

    async def translate(text):
        translating.set()
        await release.wait()
        return text

    async with Interpreter(speaker, translate, lambda *_: None) as pipe:

        async def rotate_once():
            if not translating.is_set():
                await pipe.cut()
                await pipe.transcript("replacement", True, now())
                await translating.wait()

        speaker.player.drain = AsyncMock(side_effect=rotate_once)
        async with asyncio.timeout(3):
            task = asyncio.create_task(pipe.drain())
            await translating.wait()
            release.set()
            await task
            assert speaker.player.drain.await_count == 2
            assert speaker.sent == ["replacement"]


async def test_interrupted_fallback_decode_cannot_leak_into_next_turn(monkeypatch):
    speaker = Fake()
    speaker.release.set()
    started = threading.Event()
    release = threading.Event()
    ended = threading.Event()
    decoded = []
    replacement = b"\x33\x11" * 320

    def decode(data):
        decoded.append(data)
        if data.startswith(PCM):
            started.set()
            try:
                assert release.wait(3)
                return "old"
            finally:
                ended.set()
        return "new"

    async def feed(_):
        yield PCM
        for _ in range(15):
            yield ZERO
        assert await asyncio.to_thread(started.wait, 2)
        yield ZERO
        # This new onset revokes the old generation during its noncancelable decode.
        yield replacement
        for _ in range(15):
            yield ZERO

    monkeypatch.setattr(interpreter, "frames", feed)
    async with Interpreter(speaker, identity, lambda *_: None) as pipe:
        try:
            async with asyncio.timeout(3):
                await pipe.feed(None, decode)
                await pipe.drain()
                assert speaker.sent == ["new"]
                assert decoded == [PCM + ZERO * 15, replacement + ZERO * 15]
        finally:
            release.set()
            assert await asyncio.to_thread(ended.wait, 2)
        assert speaker.sent == ["new"]
