"""Replay stored captions and audio by default. Only --measure allows API calls."""
import argparse
import asyncio
import json
import os
import textwrap
from datetime import datetime, timezone
from pathlib import Path

from halo_emulator import HaloEmulator
from halo_voice_pipeline.samples import PHRASES
from halo_voice_pipeline.speech import FORMAT, MODEL, VOICE, SpeechOutput

OUT = Path(__file__).resolve().parents[1] / "artifacts/spoken"
RECORD = OUT / "measurements.json"
TRANSLATOR = "qwen3:8b"


def display(emu, index, row):
    """Send text as Lua function arguments, preserving UTF-8 through the byte bridge."""
    emu.execute_lua("frame.display.clear(0x07151C)")
    draw = emu.execute_lua("""
        return function(s, y, size, color)
            frame.display.set_font(1, size)
            frame.display.text(s, 13, y, color)
        end
    """)
    draw(f"KOREAN     {index:02d} / {len(PHRASES):02d}", 11, 15, 0x63E2C1)
    draw(row["korean_text"].encode(), 43, 21, 0xEDF4FB)
    draw("ENGLISH", 98, 15, 0x63E2C1)
    for i, line in enumerate(textwrap.wrap(row["english_text"], width=17)):
        draw(line.encode(), 127 + 31*i, 23, 0xFFFFFF)
    emu.execute_lua("frame.display.show()")
    return emu.get_framebuffer()


async def measure(speech):
    # Repeated invocations resume after complete rows. Never replace live times
    # with hits or present a cache read as a network measurement.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    import httpx
    from halo_voice_pipeline.translator import KoreanVoiceTranslator, VoicePipelineConfig

    class LocalTranslator(KoreanVoiceTranslator):
        async def _translate_text(self, korean_text):
            response = await client.post("/api/chat", json={
                "model": TRANSLATOR, "think": False, "stream": False,
                "options": {"temperature": 0, "num_ctx": 2048, "num_predict": 64},
                "messages": [
                    {"role": "system", "content": "Translate Korean to natural English. "
                     "Preserve the speaker's intent and point of view. Return only the translation."},
                    {"role": "user", "content": korean_text},
                ],
            })
            response.raise_for_status()
            return response.json()["message"]["content"].strip()

    report = json.loads(RECORD.read_text(encoding="utf-8")) if RECORD.exists() else {
        "asr": "faster-whisper base / CPU int8 / ko / VAD",
        "translation": f"Ollama {TRANSLATOR} / local / think=false",
        "tts": MODEL, "voice": VOICE, "format": FORMAT, "rows": [],
    }
    rows = report["rows"]
    if [row["script"] for row in rows] != list(PHRASES[:len(rows)]):
        raise ValueError("Unexpected inputs in saved measurements")
    if len(rows) == len(PHRASES):
        return rows
    speech.connect()
    inputs = [speech.render(line).path for line in PHRASES]
    async with httpx.AsyncClient(base_url="http://127.0.0.1:11434", timeout=180,
                                 trust_env=False) as client:
        translator = LocalTranslator(VoicePipelineConfig(whisper_model="base"),
                                     speech=speech, play=False)
        try:
            # Construct ASR and load the local LLM outside the measured loop.
            _ = translator.asr_model
            await translator._translate_text("테스트입니다.")
            for line, path in list(zip(PHRASES, inputs))[len(rows):]:
                caption, row = await translator.translate(path)
                if not caption or row["tts_cached"]:
                    raise RuntimeError("Expected a nonempty caption and a fresh stream")
                row.update(script=line, input_file=path.name,
                           recorded_utc=datetime.now(timezone.utc).isoformat())
                rows.append(row)
                tmp = RECORD.with_suffix(".part")
                tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
                tmp.replace(RECORD)
                print(row, flush=True)
        finally:
            await translator.close()
    return rows


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--measure", action="store_true", help="Enable live synthesis on misses")
    parser.add_argument("--silent", action="store_true", help="Skip host playback")
    parser.add_argument("--korean", action="store_true", help="Play source before translation")
    args = parser.parse_args()
    if args.measure:
        online = SpeechOutput(OUT / "audio", online=True)
        try:
            await measure(online)
        finally:
            online.close()
    rows = json.loads(RECORD.read_text(encoding="utf-8"))["rows"]
    # Offline by construction, including playback after measurement.
    speech = SpeechOutput(OUT / "audio")
    emu = HaloEmulator()
    emu.connect()
    try:
        for index, row in enumerate(rows, start=1):
            image = display(emu, index, row)
            if args.measure:
                image.save(OUT / f"caption-{index}.png")
            print(f"{index}  {row['korean_text']}  ->  {row['english_text']}", flush=True)
            audio = speech.render(row["english_text"])
            if not args.silent:
                if args.korean:
                    speech.render(row["script"]).play()
                audio.play()
    finally:
        emu.stop()


if __name__ == "__main__":
    asyncio.run(main())
