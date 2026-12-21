"""One-shot fixture capture. A reservation marker prevents ambiguous retries."""

import hashlib
import json
import wave
from pathlib import Path

import httpx

from .metrics import save
from .speech import FORMAT, MODEL, VOICE
from .usage import Ledger, api_key

ROOT = Path("artifacts/v21")
RUNS = Path("runs")


def sources():
    return json.loads((ROOT / "references.json").read_text(encoding="utf8"))


def clip(i):
    return ROOT / "clips" / f"{i:02}.wav"


def capture():
    from elevenlabs.client import ElevenLabs

    if (ROOT / "manifest.json").exists():
        prior = json.loads((ROOT / "manifest.json").read_text(encoding="utf8"))
        if len(prior["clips"]) == len(sources()):
            for item in prior["clips"]:
                if hashlib.sha256(clip(item["id"]).read_bytes()).hexdigest() != item["sha256"]:
                    raise ValueError("Fixture checksum mismatch")
            return
    ledger = Ledger("fixtures")
    manifest = []
    with httpx.Client(timeout=30, trust_env=False) as http:
        client = ElevenLabs(api_key=api_key(), httpx_client=http)
        for item in sources():
            path = clip(item["id"])
            if not path.exists():
                path.parent.mkdir(exist_ok=True)
                marker = path.with_suffix(".pending")
                marker.touch(exist_ok=False)
                ledger.reserve(chars=len(item["ko"]))
                pcm = b"".join(
                    client.text_to_speech.stream(
                        voice_id=VOICE,
                        model_id=MODEL,
                        output_format=FORMAT,
                        text=item["ko"],
                        request_options={"max_retries": 0, "timeout_in_seconds": 30},
                    )
                )
                if not pcm or len(pcm) % 2:
                    raise ValueError("bad PCM")
                with wave.open(str(marker), "wb") as out:
                    out.setparams((1, 2, 16000, 0, "NONE", ""))
                    out.writeframes(pcm)
                marker.replace(path)
            with wave.open(str(path), "rb") as f:
                manifest.append(
                    dict(
                        id=item["id"],
                        samples=f.getnframes(),
                        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                    )
                )
            save(
                ROOT / "manifest.json",
                dict(run=ledger.run, voice=VOICE, model=MODEL, clips=manifest),
            )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--capture", action="store_true", required=True)
    parser.parse_args()
    try:
        capture()
    except Exception as exc:
        raise SystemExit(type(exc).__name__) from None
