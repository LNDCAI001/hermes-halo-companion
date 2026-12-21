"""Cache-first speech output. Only explicit online calls can spend credits."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
import wave
from dataclasses import dataclass
from pathlib import Path

from .usage import api_key
from .voice import VOICE

MODEL = "eleven_multilingual_v2"
FORMAT = "pcm_16000"


@dataclass(frozen=True)
class Audio:
    path: Path
    first_byte_ms: float | None = None
    total_ms: float | None = None

    @property
    def cached(self) -> bool:
        return self.total_ms is None

    def play(self) -> None:
        """Play on the companion host. Never open the microphone."""
        if sys.platform == "win32":
            import winsound

            winsound.PlaySound(str(self.path), winsound.SND_FILENAME | winsound.SND_NODEFAULT)
        else:
            subprocess.run(
                ["ffplay", "-v", "error", "-nodisp", "-autoexit", str(self.path)], check=True
            )


class SpeechOutput:
    def __init__(self, cache: Path, *, online: bool = False):
        self.cache = cache
        self.online = online
        self.client = None
        self.http = None

    def connect(self):
        if not self.online:
            raise PermissionError("Offline speech only")
        if self.client is None:
            import httpx
            from elevenlabs.client import ElevenLabs

            key = api_key()
            self.http = httpx.Client(trust_env=False)
            self.client = ElevenLabs(api_key=key, httpx_client=self.http)

    def close(self):
        if self.http is not None:
            self.http.close()
            self.http = self.client = None

    def path_for(self, text: str) -> Path:
        spec = json.dumps([VOICE, MODEL, FORMAT, text.strip()])
        return self.cache / (hashlib.sha256(spec.encode()).hexdigest() + ".wav")

    def _reserve(self, path: Path, count: int):
        # Exclusive lock across processes. On interruption fail closed.
        lock = self.cache / ".generating"
        lock.touch(exist_ok=False)
        try:
            log = self.cache / "usage.json"
            rows = json.loads(log.read_text()) if log.exists() else []
            if any(row["file"] == path.name for row in rows):
                raise RuntimeError("Already requested this clip. Check the cache.")
            if sum(row["characters"] for row in rows) + count > 2000:
                raise RuntimeError("Speech demo budget exhausted")
            rows.append({"file": path.name, "characters": count})
            tmp = log.with_suffix(".part")
            tmp.write_text(json.dumps(rows, indent=2) + "\n")
            tmp.replace(log)
        finally:
            lock.unlink()

    def render(self, text: str) -> Audio:
        text = text.strip()
        if not text:
            raise ValueError("Empty caption")
        path = self.path_for(text)
        if path.is_file():
            with wave.open(str(path), "rb") as wav:
                frames = wav.getnframes()
                spec = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
                if spec != (1, 2, 16000) or not frames or len(wav.readframes(frames)) != frames * 2:
                    raise ValueError("Invalid cached speech")
            return Audio(path)
        if not self.online:
            raise FileNotFoundError(f"No cached speech for {path.name}")
        self.connect()
        self.cache.mkdir(parents=True, exist_ok=True)
        self._reserve(path, len(text))
        pcm = bytearray()
        first = None
        start = time.perf_counter()
        try:
            # In SDK 2.85 None passes through HTTPX's native chunks, avoiding
            # the SDK's 1024-byte rechunking before the first yield.
            chunks = self.client.text_to_speech.stream(
                voice_id=VOICE,
                text=text,
                model_id=MODEL,
                output_format=FORMAT,
                request_options={"max_retries": 0, "timeout_in_seconds": 45, "chunk_size": None},
            )
            for chunk in chunks:
                if chunk and first is None:
                    first = time.perf_counter()
                pcm.extend(chunk)
            end = time.perf_counter()
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            status = status if isinstance(status, int) else "unknown"
            raise RuntimeError(
                f"Speech request failed ({type(exc).__name__}, status={status})"
            ) from None
        if first is None or len(pcm) % 2:
            raise ValueError("Missing or incomplete PCM")
        tmp = path.with_suffix(".part")
        with wave.open(str(tmp), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(pcm)
        tmp.replace(path)
        return Audio(path, round((first - start) * 1000, 2), round((end - start) * 1000, 2))
