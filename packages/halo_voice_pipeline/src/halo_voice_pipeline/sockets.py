"""Session-scoped ElevenLabs transports. Never replay ambiguous writes."""

import asyncio
import base64
import json
import logging
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from urllib.parse import urlencode

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .audio import now
from .errors import RUN, StageError
from .voice import VOICE

BASE = "wss://api.elevenlabs.io/v1"
FLASH = "eleven_flash_v2_5"
KEEPALIVE = 15
VAD = dict(
    model_id="scribe_v2_realtime",
    audio_format="pcm_16000",
    commit_strategy="vad",
    vad_silence_threshold_secs=0.3,
    vad_threshold=0.45,
    min_speech_duration_ms=100,
    min_silence_duration_ms=100,
)
log = logging.getLogger(__name__)


class Transport:
    def __init__(self, url, key, ledger):
        self.url = url
        self._key = key
        self.ledger = ledger
        self.ws = None
        self.reader = None
        self.regions = []
        self.ready = asyncio.Event()
        self.stopping = False

    async def _run(self):
        attempts = 0
        while True:
            try:
                async with connect(
                    self.url,
                    additional_headers={"xi-api-key": self._key},
                    proxy=None,
                    open_timeout=6,
                    close_timeout=1,
                    ping_interval=12,
                ) as ws:
                    self.ws = ws
                    self.regions.append(ws.response.headers.get("x-region"))
                    await self.start()
                    self.ready.set()
                    try:
                        async for raw in ws:
                            await self.receive(json.loads(raw))
                            attempts = 0
                    finally:
                        self.ready.clear()
                        self.disconnected()
            except InvalidStatus as exc:
                if exc.response.status_code < 500:
                    raise StageError(f"WS_HANDSHAKE_{exc.response.status_code}") from None
            except (ConnectionClosed, OSError, TimeoutError):
                pass
            if self.stopping:
                return
            attempts += 1
            if attempts > 4:
                raise ConnectionError("reconnect limit")
            log.warning(
                json.dumps(
                    dict(event="reconnect", service=type(self).__name__, attempt=attempts, run=RUN)
                )
            )
            await asyncio.sleep(0.15 * 2 ** (attempts - 1))

    async def online(self):
        async with asyncio.timeout(12):
            await self.ready.wait()
        if self.reader.done():
            await self.reader
            raise ConnectionError("reader stopped")

    async def __aenter__(self):
        self.reader = asyncio.create_task(self._run())

        def reader_done(task):
            self.ready.set()
            if not self.stopping and not task.cancelled() and task.exception():
                from .errors import diagnostic

                log.error(json.dumps(diagnostic(task.exception())))

        self.reader.add_done_callback(reader_done)
        try:
            await self.online()
        except BaseException:
            await self.stop()
            raise
        return self

    async def stop(self):
        self.stopping = True
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)

    async def __aexit__(self, *_):
        await self.stop()

    async def send(self, **data):
        await self.ws.send(json.dumps(data))

    async def start(self):
        pass

    def disconnected(self):
        pass

    @property
    def region(self):
        return self.regions[-1]


class Scribe(Transport):
    def __init__(self, key, ledger, handler, language="ko", base=BASE, on_drop=None, manual=False):
        options = (
            {"model_id": VAD["model_id"], "audio_format": "pcm_16000", "commit_strategy": "manual"}
            if manual
            else VAD
        )
        super().__init__(
            base + "/speech-to-text/realtime?" + urlencode(dict(options, language_code=language)),
            key,
            ledger,
        )
        self.handler = handler
        self.on_drop = on_drop
        self.credit = 0
        self.sent = 0

    def disconnected(self):
        if self.on_drop and not self.stopping:
            self.on_drop()

    async def commit(self):
        await self.online()
        await self.send(
            message_type="input_audio_chunk", audio_base_64="", sample_rate=16000, commit=True
        )

    async def audio(self, frame):
        if len(frame) != 640:
            raise ValueError("Expected 20 ms frame")
        if not self.credit:
            await asyncio.to_thread(self.ledger.reserve, frames=50)
            self.credit = 50
        await self.online()
        self.credit -= 1
        self.sent += 1
        try:
            await self.send(
                message_type="input_audio_chunk",
                audio_base_64=base64.b64encode(frame).decode(),
                sample_rate=16000,
            )
        except ConnectionClosed:
            # Drop the ambiguous frame. The next send waits for a new connection.
            await asyncio.sleep(0)

    async def receive(self, m):
        kind = m["message_type"]
        if kind in ("partial_transcript", "committed_transcript"):
            if m["text"].strip() or kind == "partial_transcript":
                await self.handler(m["text"].strip(), kind == "committed_transcript", now())
        elif kind in {
            "rate_limited",
            "quota_exceeded",
            "auth_error",
            "input_error",
            "transcriber_error",
            "session_time_limit_exceeded",
            "unaccepted_terms_error",
            "insufficient_audio_activity",
        }:
            raise StageError("SCRIBE_" + kind.upper())
        elif "error" in m or kind.endswith("_error") or kind == "error":
            raise StageError("SCRIBE_REJECTED_AUDIO")


@dataclass
class Context:
    generation: int
    row: dict
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    state: str = "open"
    done: asyncio.Event = field(default_factory=asyncio.Event)
    closed_at: float | None = None
    setup_start: float = 0
    setup_done: float = 0


class Speaker(Transport):
    def __init__(self, key, ledger, player, base=BASE, model=FLASH, prepay=False):
        params = dict(
            model_id=model,
            output_format="pcm_16000",
            auto_mode="true",
            inactivity_timeout=60,
            apply_text_normalization="auto",
        )
        super().__init__(
            f"{base}/text-to-speech/{VOICE}/multi-stream-input?" + urlencode(params), key, ledger
        )
        self.player = player
        self.contexts = {}
        self.lock = asyncio.Lock()
        self.keep = None
        self.background = set()
        self.prepay = prepay
        self.credit = 0
        self.fault = None
        self.standby = None
        self.dropped = 0

    async def start(self):
        async with self.lock:
            self.standby = await self._open()
        if self.keep is None:
            self.keep = self.spawn(self._keepalive())

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.background.add(task)

        def done(t):
            self.background.discard(t)
            if not self.stopping and not t.cancelled() and t.exception():
                self.fault = StageError("TTS_BACKGROUND_FAILED")
                self.player.interrupt()
                self.ready.set()
                log.error(json.dumps(dict(code=self.fault.code, run=RUN)))

        task.add_done_callback(done)
        return task

    async def online(self):
        if self.fault:
            raise self.fault
        await super().online()
        if self.fault:
            raise self.fault

    async def prepare(self):
        await self.online()
        async with self.lock:
            # Pay ahead off the translation path. Unused credit stays reserved on shutdown.
            if self.prepay and self.credit < 40:
                await asyncio.to_thread(self.ledger.reserve, chars=64)
                self.credit += 64
            if self.standby is None and len(self.contexts) < 5:
                self.standby = await self._open()

    async def _open(self):
        if len(self.contexts) >= 5:
            raise BufferError("too many unacknowledged contexts")
        ctx = Context(self.player.generation, {}, setup_start=now())
        await asyncio.to_thread(self.ledger.reserve, chars=1)
        await self.send(context_id=ctx.id, text=" ")
        ctx.setup_done = now()
        self.contexts[ctx.id] = ctx
        return ctx

    async def _keepalive(self):
        while True:
            await asyncio.sleep(KEEPALIVE)
            try:
                await self.online()
                async with self.lock:
                    # An interrupted utterance may have no waiter left. Never leak its slot.
                    if any(
                        c.closed_at and now() - c.closed_at > 12 for c in self.contexts.values()
                    ):
                        await self.ws.close()
                        continue
                    if not self.contexts:
                        self.standby = await self._open()
                    for ctx in list(self.contexts.values()):
                        if ctx.state == "open":
                            await self.send(context_id=ctx.id, text="")

            except (ConnectionClosed, TimeoutError, OSError, BufferError):
                if self.stopping:
                    return
                log.warning(json.dumps(dict(code="TTS_KEEPALIVE_RECONNECT", run=RUN)))
                await self.ws.close()

    async def say(self, text, row, generation, ctx=None, last=True):
        """A normal close drains flushed audio. An interruption revokes its generation."""
        row.setdefault("request", now())
        text = text.strip() + " "
        if not text.strip():
            raise ValueError("empty speech")
        await self.online()
        async with self.lock:
            if generation != self.player.generation:
                return None
            if ctx is None:
                ctx = self.standby or await self._open()
                self.standby = None
                ctx.generation = generation
                ctx.row = row
                row.update(context_start=ctx.setup_start, context_ready=ctx.setup_done)
            if ctx.state != "open" or ctx.generation != generation:
                raise ValueError("inactive context")
            if self.credit >= len(text):
                self.credit -= len(text)
            else:
                await asyncio.to_thread(self.ledger.reserve, chars=len(text))
            if generation != self.player.generation or ctx.state != "open":
                return None
            row.setdefault("tts_start", now())
            row["tts_region"] = self.region
            await self.send(context_id=ctx.id, text=text, flush=True)
            if last:
                await self._close(ctx)
            return ctx

    async def _close(self, ctx):
        if ctx.state == "open":
            ctx.state = "closing"
            ctx.closed_at = now()
            await self.send(context_id=ctx.id, close_context=True)

    async def close_context(self, ctx):
        async with self.lock:
            await self._close(ctx)

    async def interrupt(self, row=None):
        gen = self.player.interrupt(row)
        await self.retire(gen)
        return gen

    async def retire(self, gen):
        async with self.lock:
            for ctx in list(self.contexts.values()):
                if ctx is not self.standby and ctx.generation < gen:
                    with suppress(ConnectionClosed):
                        await self._close(ctx)
        return gen

    async def receive(self, m):
        if m.get("error") or m.get("message") and not m.get("audio"):
            raise StageError("TTS_REJECTED_TEXT")
        ctx = self.contexts.get(m.get("contextId") or m.get("context_id"))
        if m.get("audio"):
            if not ctx or ctx is self.standby or ctx.generation != self.player.generation:
                self.dropped += 1
            else:
                ctx.row.setdefault("chunk", now())
                await self.player.enqueue(
                    ctx.generation, base64.b64decode(m["audio"], validate=True), ctx.row
                )
        if ctx and (m.get("isFinal") or m.get("is_final")):
            async with self.lock:
                if self.contexts.pop(ctx.id, None) is not ctx:
                    return
                if self.standby is ctx:
                    self.standby = None
                ctx.row["final"] = now()
                ctx.state = "closed"
                ctx.done.set()

    def disconnected(self):
        for ctx in self.contexts.values():
            ctx.state = "lost"
            ctx.done.set()
        self.contexts.clear()
        self.standby = None
        self.player.interrupt()

    async def finish(self, ctx, timeout=12):
        if ctx:
            try:
                async with asyncio.timeout(timeout):
                    await ctx.done.wait()
            except TimeoutError:
                await self.ws.close()
                raise StageError("TTS_FINAL_TIMEOUT") from None
            if ctx.state == "lost":
                raise ConnectionError("TTS connection lost")

    async def __aexit__(self, *_):
        self.stopping = True
        try:
            for task in self.background:
                task.cancel()
            await asyncio.gather(*self.background, return_exceptions=True)
            if self.ready.is_set() and not self.reader.done():
                with suppress(ConnectionClosed, TimeoutError):
                    async with self.lock:
                        pending = list(self.contexts.values())
                        for ctx in pending:
                            await self._close(ctx)
                    try:
                        async with asyncio.timeout(2):
                            await asyncio.gather(*(c.done.wait() for c in pending))
                    finally:
                        await self.send(close_socket=True)
        finally:
            await self.stop()
