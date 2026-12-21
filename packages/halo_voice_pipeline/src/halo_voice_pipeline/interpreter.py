"""Local translation and non-blocking clause scheduling for live speech."""

import asyncio
import logging
import re
import textwrap
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from websockets.exceptions import ConnectionClosed

from .audio import frames, now, voiced
from .errors import StageError

CORRECTION = re.compile(r"(?:^|[\s,.!?])(?:아니|취소|잠깐|정정)")
BOUNDARY = re.compile(r"(?<=[.!?,。！？])\s+|(?<=지만)\s+|(?<=는데)\s+")


class Translator:
    def __init__(self, model="qwen3:8b"):
        self.model = model

    async def __aenter__(self):
        self.client = httpx.AsyncClient(
            base_url="http://127.0.0.1:11434", timeout=90, trust_env=False
        )
        try:
            await self("테스트입니다.")
        except BaseException:
            await self.client.aclose()
            raise
        return self

    async def __aexit__(self, *_):
        await self.client.aclose()

    async def __call__(self, text):
        try:
            return await self.request(text)
        except (httpx.HTTPError, KeyError, ValueError) as e:
            raise StageError("LOCAL_MT_CHECK_OLLAMA") from e

    async def request(self, text):
        result = await self.client.post(
            "/api/chat",
            json={
                "model": self.model,
                "stream": False,
                "think": False,
                "keep_alive": "30m",
                "options": {"temperature": 0, "num_ctx": 2048, "num_predict": 96},
                "messages": [
                    {
                        "role": "system",
                        "content": "Translate Korean into idiomatic English only. Preserve who is asking whom for what. Treat 주세요 as the speaker asking for something. No commentary.",
                    },
                    {"role": "user", "content": text},
                ],
            },
        )
        result.raise_for_status()
        output = result.json()["message"]["content"].strip()
        if not output:
            raise ValueError("empty translation")
        return output


class Captions:
    """Use the emulator's existing Lua display and framebuffer bridge."""

    def __init__(self, path: Path | None = None):
        self.emu = None
        self.path = path

    def __enter__(self):
        return self

    def open(self):
        from halo_emulator import HaloEmulator

        self.emu = HaloEmulator()
        self.emu.connect()
        self.draw = self.emu.execute_lua("""
            return function(s,y,color)
                frame.display.set_font(1,18)
                frame.display.text(s,10,y,color)
            end
        """)
        return self

    def __exit__(self, *_):
        pass

    def close(self):
        if self.emu:
            self.emu.stop()

    def __call__(self, ko, en):
        if self.emu is None:
            self.open()
        self.emu.execute_lua("frame.display.clear(0x07151C)")
        for i, line in enumerate(textwrap.wrap(ko, width=12)[-4:]):
            self.draw(line.encode(), 10 + 26 * i, 0x63E2C1)
        for i, line in enumerate(textwrap.wrap(en, width=20)[-5:]):
            self.draw(line.encode(), 118 + 25 * i, 0xFFFFFF)
        self.emu.execute_lua("frame.display.show()")
        if self.path:
            self.emu.get_framebuffer().save(self.path)


def whisper_asr():
    import numpy as np
    from faster_whisper import WhisperModel

    model = WhisperModel("base", device="cpu", compute_type="int8", local_files_only=True)

    def decode(data):
        samples = np.frombuffer(data, dtype="<i2").astype("float32") / 32768
        segments, _ = model.transcribe(samples, language="ko", beam_size=1)
        return " ".join(s.text.strip() for s in segments).strip()

    return decode


class DisplayWorker:
    """One owner for Lua construction, rendering, PNG writes and teardown."""

    def __init__(self, display):
        self.display = display
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="halo-caption")
        self.latest = None
        self.task = None

    async def call(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self.pool, fn, *args)

    def submit(self, *args):
        if self.task and self.task.done():
            self.task.result()
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self.render(args))
        else:
            self.latest = args

    async def render(self, args):
        while args:
            await self.call(self.display, *args)
            args, self.latest = self.latest, None

    async def close(self):
        try:
            if self.task:
                await self.task
        finally:
            if isinstance(self.display, Captions):
                await self.call(self.display.close)
            self.pool.shutdown(wait=False)


class Interpreter:
    def __init__(
        self, speaker, translate, display, *, early=False, report=None, standby=True, manual_ms=0
    ):
        self.speaker = speaker
        self.translate = translate
        self.display = DisplayWorker(display)
        self.early = early
        self.report = report
        self.standby = standby
        self.armed = False
        self.manual_ms = manual_ms
        self.jobs = asyncio.Queue(32)
        self.completed = asyncio.Queue()
        self.scribe = None
        self.worker = None
        self.tasks = set()
        self.fault = None
        self.active = {}
        self.end = None
        self.quiet = 100
        self.started = False
        self.prefetch = None
        self.revisions = 0
        self.overloads = 0
        self.local_audio = bytearray()
        self.reset()

    def reset(self):
        self.prefix = ""
        self.row = {}
        self.correction = False
        self.partial = ""
        self.changed = 0
        self.requested = False

    def spawn(self, coro):
        t = asyncio.create_task(coro)
        self.tasks.add(t)

        def done(task):
            self.tasks.discard(task)
            if not task.cancelled() and task.exception():
                self.fault = task.exception()

        t.add_done_callback(done)
        return t

    async def __aenter__(self):
        self.worker = asyncio.create_task(self._work())
        return self

    async def __aexit__(self, *_):
        self.cancel_prefetch()
        self.worker.cancel()
        await asyncio.gather(self.worker, *self.tasks, return_exceptions=True)
        await self.display.close()

    def cancel_prefetch(self):
        if self.prefetch:
            self.prefetch[2].cancel()
            self.prefetch = None

    async def speculative(self, text):
        # No provider writes on a provisional unmatched tail.
        await asyncio.sleep(0.045)
        start = now()
        output = await self.translate(text)
        return start, output, now()

    async def report_stop(self, row):
        try:
            async with asyncio.timeout(1):
                while "silence" not in row:
                    await asyncio.sleep(0.003)
        except TimeoutError:
            row["stop_error"] = "NO_OUTPUT_CALLBACK"
        self.report(row)

    def detach(self):
        """Event loop owned. No yield until the new generation owns all state."""
        interrupted = (
            self.active
            if self.active and (self.speaker.player.size or "final" not in self.active)
            else None
        )
        gen = self.speaker.player.interrupt(interrupted)
        self.cancel_prefetch()
        self.reset()
        self.active = {}
        self.armed = False
        self.local_audio.clear()
        self.display.latest = None
        while not self.jobs.empty():
            spec = self.jobs.get_nowait()[-1]
            if spec:
                spec.cancel()
            self.jobs.task_done()
        if self.worker:
            old = self.worker
            old.cancel()
            self.tasks.add(old)

            def retired(t):
                self.tasks.discard(t)
                if not t.cancelled() and t.exception():
                    self.fault = t.exception()

            old.add_done_callback(retired)
            self.worker = asyncio.create_task(self._work())
        self.spawn(self.speaker.retire(gen))
        if interrupted and self.report:
            self.spawn(self.report_stop(interrupted))
        return interrupted

    async def cut(self):
        return self.detach()

    def dropped(self):
        self.detach()
        self.started = False
        self.quiet = 100

    def enqueue(self, job):
        if self.jobs.full():
            if job[-1]:
                job[-1].cancel()
            self.overloads += 1
            self.detach()
            logging.getLogger(__name__).warning('{"event":"overload_generation_discarded"}')
            return False
        self.jobs.put_nowait(job)
        return True

    async def observe(self, block):
        if self.fault:
            raise self.fault
        if self.worker.done():
            await self.worker
        if voiced(block):
            if self.quiet >= 15:
                if self.started:
                    self.detach()
                if self.standby and hasattr(self.speaker, "prepare"):
                    self.spawn(self.speaker.prepare())
                self.started = True
                self.correction = False
            self.end = now()
            self.quiet = 0
        else:
            self.quiet += 1

    async def transcript(self, text, final, stamp):
        if (CORRECTION.search(text) and not self.correction) or not text.startswith(self.prefix):
            self.detach()
            self.correction = bool(CORRECTION.search(text))
        if self.partial and not text.startswith(self.partial):
            self.revisions += 1
        if text != self.partial:
            self.changed = stamp
        self.partial = text
        row = self.row
        row["ko"] = text
        if final:
            row.update(
                commit=stamp,
                vad_end=self.end,
                stt_region=self.scribe.region if self.scribe else "local",
            )
        elif text:
            row.setdefault("partial", stamp)
        self.display.submit(text, row.get("en", ""))
        gen = self.speaker.player.generation
        parts = BOUNDARY.split(text[len(self.prefix) :])
        if not final:
            tail = parts.pop().strip()
        # Bind prefetch to a specific clause, generation and row before handing it to a worker.
        for idx, part in enumerate(parts):
            clause = part.strip()
            if part:
                self.prefix = text[: text.index(part, len(self.prefix)) + len(part)]
            if clause or final:
                spec = None
                if self.prefetch and self.prefetch[:2] == (gen, clause):
                    spec = self.prefetch[2]
                    self.prefetch = None
                else:
                    self.cancel_prefetch()
                if not self.enqueue((gen, row, clause, final and idx == len(parts) - 1, spec)):
                    return
        if final:
            self.armed = False
            self.reset()
        elif self.early:
            if self.prefetch and self.prefetch[:2] != (gen, tail):
                self.cancel_prefetch()
            if tail and not self.prefetch:
                row["attempts"] = row.get("attempts", 0) + 1
                self.prefetch = (gen, tail, self.spawn(self.speculative(tail)))

    async def _work(self):
        ctx = None
        while True:
            gen, row, clause, last, spec = await self.jobs.get()
            try:
                if gen != self.speaker.player.generation:
                    continue
                if ctx and (ctx.generation != gen or ctx.row is not row):
                    ctx = None
                if isinstance(clause, bytes):
                    clause = await asyncio.to_thread(self.decode, clause)
                    if not clause or gen != self.speaker.player.generation:
                        continue
                    row.update(ko=clause, commit=now(), stt_region="local")
                    self.display.submit(clause, "")
                if clause:
                    if spec:
                        start, en, end = await spec
                        row.setdefault("mt_start", start)
                        row["translation"] = end
                        row["prefetched"] = start < row.get("commit", now())
                    else:
                        row.setdefault("mt_start", now())
                        en = await self.translate(clause)
                        row["translation"] = now()
                    if gen != self.speaker.player.generation:
                        continue
                    row.setdefault("first_translation", row["translation"])
                    row["en"] = (row.get("en", "") + " " + en).strip()
                    self.display.submit(row["ko"], row["en"])
                    self.active = row
                    ctx = await self.speaker.say(en, row, gen, ctx, last=last)
                elif last and ctx:
                    await self.speaker.close_context(ctx)
                if last and ctx:
                    await self.speaker.finish(ctx)
                    if gen == self.speaker.player.generation:
                        if self.report:
                            async with asyncio.timeout(5):
                                while "device" not in row and gen == self.speaker.player.generation:
                                    await asyncio.sleep(0.002)
                            if "device" in row:
                                self.report(row)
                        else:
                            self.completed.put_nowait(row)
                    ctx = None
            except (ConnectionClosed, ConnectionError):
                ctx = None
                logging.getLogger(__name__).warning('{"event":"utterance_lost"}')
                await self.speaker.online()
            finally:
                self.jobs.task_done()

    async def input(self, block):
        await self.observe(block)
        if not self.quiet:
            self.armed = True
        await self.scribe.audio(block)
        if (
            self.manual_ms
            and self.armed
            and not self.requested
            and self.quiet * 20 >= self.manual_ms
        ):
            stable = now() - self.changed >= 0.06 and self.partial.endswith(
                (".", "?", "!", "요", "다")
            )
            if stable or self.quiet >= 15:
                self.armed = False
                self.requested = True
                self.row.update(manual=now(), stable=stable)
                await self.scribe.commit()

    async def feed(self, source, decode=None):
        self.decode = decode
        async for block in frames(source):
            if not decode:
                await self.input(block)
                continue
            await self.observe(block)
            self.local_audio.extend(block)
            if self.quiet == 15 or len(self.local_audio) >= 32000 * 15:
                if self.end and self.quiet <= 15:
                    self.enqueue(
                        (
                            self.speaker.player.generation,
                            {"vad_end": self.end},
                            bytes(self.local_audio),
                            True,
                            None,
                        )
                    )
                self.local_audio.clear()

    async def drain(self):
        """File EOF. A retired worker finishing says nothing about replacement audio."""
        while True:
            worker = self.worker
            joined = asyncio.create_task(self.jobs.join())
            try:
                await asyncio.wait([joined, worker], return_when=asyncio.FIRST_COMPLETED)
                if self.fault:
                    raise self.fault
                if worker is not self.worker:
                    # A queue join can also wake at the transient zero between
                    # generations. Re-arm it against the new owner in either case.
                    continue
                if worker.done():
                    await worker  # propagate translation or transport errors
                    raise RuntimeError("speech worker stopped")
                await joined
                await self.speaker.player.drain()
                if worker is self.worker:
                    if worker.done():
                        await worker
                    return
            finally:
                if not joined.done():
                    joined.cancel()
                    await asyncio.gather(joined, return_exceptions=True)

    async def result(self):
        async with asyncio.timeout(18):
            while self.completed.empty():
                if self.worker.done():
                    await self.worker
                if self.scribe:
                    await self.scribe.online()
                await asyncio.sleep(0.005)
            row = self.completed.get_nowait()
            await self.speaker.player.drain()
            if "device" not in row:
                raise RuntimeError("no audio handoff")
            return row
