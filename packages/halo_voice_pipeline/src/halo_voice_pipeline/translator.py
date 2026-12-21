"""Korean ASR and translation through a model-backed pipeline."""

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path
from typing import Any

from faster_whisper import WhisperModel
from litellm import acompletion

from halo_voice_pipeline.config import VoicePipelineConfig
from halo_voice_pipeline.speech import SpeechOutput


class VoicePipelineError(Exception):
    """Base pipeline error."""


class ASRError(VoicePipelineError):
    """ASR stage failed."""


class TranslationError(VoicePipelineError):
    """Translation stage failed."""


class KoreanVoiceTranslator:
    """Convert Korean audio to English text via ASR + translation."""

    def __init__(
        self,
        config: VoicePipelineConfig | None = None,
        *,
        speech: SpeechOutput | None = None,
        play: bool = True,
    ) -> None:
        self.speech = speech
        self.play = play
        self.config = config or VoicePipelineConfig()
        self._asr_model: WhisperModel | None = None

    @property
    def asr_model(self) -> WhisperModel:
        if self._asr_model is None:
            self._asr_model = WhisperModel(
                self.config.whisper_model,
                device=self.config.whisper_device,
                compute_type=self.config.whisper_compute_type,
            )
        return self._asr_model

    async def translate(self, audio_path: Path | str) -> tuple[str, dict[str, Any]]:
        """Return English caption and stage timing/result metadata."""
        start = time.perf_counter()
        audio_path = Path(audio_path)
        if not audio_path.exists():
            raise ASRError(f"audio not found: {audio_path}")

        def transcribe():
            segments, info = self.asr_model.transcribe(
                str(audio_path),
                language=self.config.source_language,
                task="transcribe",
                vad_filter=True,
            )
            return " ".join(segment.text for segment in segments).strip(), info

        korean_text, info = await asyncio.to_thread(transcribe)
        asr_duration = time.perf_counter() - start

        metadata: dict[str, Any] = {
            "source_language": info.language,
            "asr_duration_s": round(asr_duration, 4),
        }

        if not korean_text:
            metadata["translation_duration_s"] = 0.0
            metadata["english_text"] = ""
            return "", metadata

        translation_start = time.perf_counter()
        english_text = await self._translate_text(korean_text)
        metadata["translation_duration_s"] = round(time.perf_counter() - translation_start, 4)
        metadata["korean_text"] = korean_text
        metadata["english_text"] = english_text
        if self.speech is not None and english_text:
            audio = await asyncio.to_thread(self.speech.render, english_text)
            metadata.update(
                end_to_end_ms=round((time.perf_counter() - start) * 1000, 2),
                tts_file=audio.path.name,
                tts_cached=audio.cached,
                tts_first_byte_ms=audio.first_byte_ms,
                tts_total_ms=audio.total_ms,
            )
            if self.play:
                await asyncio.to_thread(audio.play)
        return english_text, metadata

    async def _translate_text(self, korean_text: str) -> str:
        system_prompt = (
            "You are a professional Korean-to-English translator. "
            "Preserve meaning, tone, and domain-specific wording. "
            "Output only the English translation, without explanations."
        )
        try:
            response = await acompletion(
                model=self.config.litellm_model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": korean_text},
                ],
                api_key=self.config.litellm_api_key,
                api_base=self.config.litellm_api_base,
            )
            english_text = (response.choices[0].message.content or "").strip()
            if not english_text:
                raise TranslationError("empty translation output")
            return english_text
        except Exception as exc:
            raise TranslationError(f"translation failed ({type(exc).__name__})") from None

    async def translate_bytes(
        self, audio_bytes: bytes, suffix: str = ".wav"
    ) -> tuple[str, dict[str, Any]]:
        temp_dir = self.config.ensure_temp_dir()
        with tempfile.NamedTemporaryFile(dir=temp_dir, suffix=suffix, delete=False) as f:
            temp_path = Path(f.name)
            f.write(audio_bytes)
        try:
            return await self.translate(temp_path)
        finally:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass

    async def close(self) -> None:
        if self.speech is not None:
            await asyncio.to_thread(self.speech.close)
        if self._asr_model is not None:
            self._asr_model = None
