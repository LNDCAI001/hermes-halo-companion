"""20 ms capture, 10 ms render callbacks. The callback owns the device handoff clock."""

import asyncio
import threading
import time
import wave
from array import array
from collections import deque
from pathlib import Path

RATE = 16000
FRAME = 640
ZERO = bytes(FRAME)
now = time.perf_counter


def voiced(pcm, threshold=300):
    samples = array("h", pcm)
    return sum(x * x for x in samples) > len(samples) * threshold**2


async def frames(path: Path | None, tail=40):
    """Pace from an absolute clock. Fail on mic overrun instead of silently lagging."""
    if path is None:
        import sounddevice as sd

        with sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=320) as stream:
            while True:
                block, overflow = await asyncio.to_thread(stream.read, 320)
                if overflow:
                    raise BufferError("capture overrun")
                yield bytes(block)
    else:
        wav = await asyncio.to_thread(wave.open, str(path), "rb")
        with wav:
            if wav.getparams()[:3] != (1, 2, RATE):
                raise ValueError("Expected mono PCM16 16 kHz WAV")
            due = now()
            while True:
                block = await asyncio.to_thread(wav.readframes, 320)
                if not block:
                    if tail <= 0:
                        break
                    tail -= 1
                due += 0.02
                await asyncio.sleep(max(0, due - now()))
                yield block.ljust(FRAME, b"\0")


class Player:
    """Jitter pre-roll plus bounded FIFO for bursts of faster-than-realtime PCM."""

    def __init__(self, device=None):
        self.device = device
        self.lock = threading.Lock()
        self.pending = deque()
        self.stops = []
        self.generation = 0
        self.size = 0
        self.playing = False
        self.stream = None
        self.underruns = 0

    def __enter__(self):
        import sounddevice as sd

        settings = None
        if (
            self.device is not None
            and sd.query_hostapis(sd.query_devices(self.device)["hostapi"])["name"]
            == "Windows WASAPI"
        ):
            settings = sd.WasapiSettings(auto_convert=True)
        self.stream = sd.RawOutputStream(
            samplerate=RATE,
            channels=1,
            dtype="int16",
            blocksize=160,
            latency="low",
            device=self.device,
            extra_settings=settings,
            callback=self.render,
        )
        self.stream.start()
        return self

    def __exit__(self, *_):
        self.stream.abort()
        self.stream.close()

    def push(self, gen, pcm, row):
        if not pcm or len(pcm) % 2:
            raise ValueError("invalid PCM16")
        with self.lock:
            if gen != self.generation:
                return False
            if self.size + len(pcm) > 12 * FRAME:
                raise BufferError("playback overrun")
            self.pending.append((gen, memoryview(pcm), row))
            self.size += len(pcm)
            return True

    async def enqueue(self, gen, pcm, row):
        """Throttle the WS reader on bursts. Never wait with the callback lock held."""
        for offset in range(0, len(pcm), FRAME):
            block = pcm[offset : offset + FRAME]
            async with asyncio.timeout(2):
                while self.size + len(block) > 12 * FRAME and gen == self.generation:
                    await asyncio.sleep(0.003)
            if not self.push(gen, block, row):
                return False
        return True

    def interrupt(self, row=None):
        with self.lock:
            self.generation += 1
            self.pending.clear()
            self.size = 0
            self.playing = False
            if row is not None:
                row["barge"] = now()
                self.stops.append(row)
            return self.generation

    def render(self, out, frames, clock, status):
        with self.lock:
            dest = memoryview(out).cast("B")
            dest[:] = bytes(len(dest))
            if self.stops:
                for r in self.stops:
                    r["silence"] = now()
                self.stops.clear()
                return
            if (
                not self.playing
                and self.size < 2 * FRAME
                and not (self.pending and "final" in self.pending[0][2])
            ):
                return
            n = 0
            while self.pending and n < len(dest):
                gen, block, row = self.pending.popleft()
                if gen != self.generation:
                    self.size -= len(block)
                    continue
                length = min(len(block), len(dest) - n)
                dest[n : n + length] = block[:length]
                if "device" not in row:
                    row["device"] = now()
                self.size -= length
                n += length
                if length < len(block):
                    self.pending.appendleft((gen, block[length:], row))
            self.playing = bool(self.size)
            if status:
                self.underruns += 1

    async def drain(self):
        async with asyncio.timeout(40):
            while self.size or self.stops:
                await asyncio.sleep(0.005)
