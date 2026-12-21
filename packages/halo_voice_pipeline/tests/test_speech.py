"""Check the captured WAVs, playback routing and latency provenance offline."""
import json
from pathlib import Path
from types import SimpleNamespace
import wave

import pytest

from halo_voice_pipeline.samples import PHRASES
from halo_voice_pipeline.speech import Audio, SpeechOutput
from halo_voice_pipeline.translator import KoreanVoiceTranslator

ROOT = Path(__file__).resolve().parents[3] / "artifacts/spoken"
CACHE = ROOT / "audio"
ROWS = json.loads((ROOT / "measurements.json").read_text(encoding="utf-8"))["rows"]


def test_measured_rows_cover_five_live_streams():
    assert len(ROWS) == 5
    assert tuple(row["script"] for row in ROWS) == PHRASES
    for row in ROWS:
        assert row["tts_cached"] is False
        assert row["korean_text"] and row["english_text"]
        assert 0 < row["tts_first_byte_ms"] <= row["tts_total_ms"]
        stages_ms = 1000 * (row["asr_duration_s"] + row["translation_duration_s"])
        # Input durations round to 0.1 ms.
        assert row["end_to_end_ms"] + 0.11 >= stages_ms + row["tts_total_ms"]


@pytest.mark.parametrize("row", ROWS, ids=range(1, 6))
def test_source_and_caption_are_cached_without_contacting_sdk(row, monkeypatch):
    output = SpeechOutput(CACHE, online=True)
    monkeypatch.setattr(output, "connect", lambda: pytest.fail("Tried to synthesize"))
    for field, filename in (("script", "input_file"), ("english_text", "tts_file")):
        clip = output.render(row[field])
        assert clip.cached
        assert clip.first_byte_ms is None and clip.total_ms is None
        assert clip.path == CACHE / row[filename]
        with wave.open(str(clip.path), "rb") as wav:
            assert wav.getnframes() > 0 and wav.getframerate() == 16000
            assert any(wav.readframes(wav.getnframes()))


def test_usage_log_matches_all_wavs():
    rows = json.loads((CACHE / "usage.json").read_text())
    recorded = {r["file"]: r["characters"] for r in rows}
    assert len(recorded) == len(rows)
    expected = {
        row[filename]: len(row[field])
        for row in ROWS
        for field, filename in (("script", "input_file"), ("english_text", "tts_file"))
    }
    assert len(expected) == 10
    assert expected.items() <= recorded.items()


def test_miss_does_not_substitute_an_unrelated_caption():
    output = SpeechOutput(CACHE)
    with pytest.raises(FileNotFoundError):
        output.render("Different text.")
    with pytest.raises(ValueError):
        output.render("  ")
    assert output.client is None


def test_corrupt_cache_fails_closed(tmp_path):
    output = SpeechOutput(tmp_path)
    path = output.path_for("Hello.")
    path.write_bytes((CACHE / ROWS[0]["tts_file"]).read_bytes()[:50])
    with pytest.raises(ValueError, match="Invalid cached speech"):
        output.render("Hello.")


def test_budget_includes_previous_runs_and_refuses_retries(tmp_path):
    output = SpeechOutput(tmp_path)
    output._reserve(tmp_path / "a.wav", 1900)
    with pytest.raises(RuntimeError, match="Already requested"):
        SpeechOutput(tmp_path)._reserve(tmp_path / "a.wav", 10)
    with pytest.raises(RuntimeError, match="budget"):
        SpeechOutput(tmp_path)._reserve(tmp_path / "b.wav", 101)


@pytest.mark.asyncio
async def test_caption_routes_to_host_player(monkeypatch):
    row = ROWS[0]
    played = []

    class ASR:
        def transcribe(self, path, **kwargs):
            assert Path(path).name == row["input_file"]
            return [SimpleNamespace(text=row["korean_text"])], SimpleNamespace(language="ko")

    async def translate(text):
        assert text == row["korean_text"]
        return row["english_text"]

    translator = KoreanVoiceTranslator(speech=SpeechOutput(CACHE))
    translator._asr_model = ASR()
    monkeypatch.setattr(translator, "_translate_text", translate)
    monkeypatch.setattr(Audio, "play", lambda self: played.append(self.path))
    caption, meta = await translator.translate(CACHE / row["input_file"])
    assert played == [CACHE / row["tts_file"]]
    assert caption == row["english_text"]
    assert meta["tts_cached"] and meta["tts_first_byte_ms"] is None
    assert meta["tts_total_ms"] is None and meta["end_to_end_ms"] >= 0


@pytest.mark.asyncio
async def test_silence_skips_speech():
    translator = KoreanVoiceTranslator(speech=SpeechOutput(CACHE))
    translator._asr_model = SimpleNamespace(
        transcribe=lambda *a, **kw: ([], SimpleNamespace(language="ko"))
    )
    caption, meta = await translator.translate(CACHE / ROWS[0]["input_file"])
    assert caption == "" and "tts_file" not in meta
