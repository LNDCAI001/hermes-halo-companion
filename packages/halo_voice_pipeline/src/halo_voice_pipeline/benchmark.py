"""Live file benchmark. Run from the workspace root with explicit --live."""

import argparse
import asyncio
import json
import random
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from .audio import Player, now
from .errors import diagnostic
from .interpreter import Captions, Interpreter, Translator
from .metrics import STAGES, save, summarize, table
from .sockets import Scribe, Speaker
from .speech import FORMAT, MODEL, VOICE
from .usage import Ledger, api_key


def buffered(client, ledger, text, row):
    ledger.reserve(chars=len(text))
    row["tts_start"] = now()
    stream = client.text_to_speech.stream(
        voice_id=VOICE,
        text=text,
        model_id=MODEL,
        output_format=FORMAT,
        request_options={"max_retries": 0, "timeout_in_seconds": 30, "chunk_size": None},
    )
    pcm = bytearray()
    for chunk in stream:
        if chunk:
            row.setdefault("chunk", now())
            pcm.extend(chunk)
    row["final"] = now()
    if not pcm or len(pcm) % 2:
        raise ValueError("missing or incomplete audio")
    with TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "buffer.wav")
        with wave.open(path, "wb") as f:
            f.setparams((1, 2, 16000, 0, "NONE", ""))
            f.writeframes(pcm)
        with wave.open(path, "rb") as f:
            return f.readframes(f.getnframes())


def summary(rows):
    # Sequential benchmark clips never intentionally interrupt. Barge-in has its own workload.
    stages = {k: v for k, v in STAGES.items() if k != "barge_silence"}
    stages.update(request_device=("request", "device"), setup=("context_start", "context_ready"))
    return {
        arm + " " + phase: summarize(
            [r for r in rows if r["path"] == arm and r["phase"] == phase], stages
        )
        for arm in ("live", "http", "ws")
        for phase in ("cold", "warm")
    }


async def run(n, out, device, clips=Path("artifacts/spoken")):
    from elevenlabs.client import ElevenLabs

    ledger = Ledger("interpreter")
    key = api_key()
    rng = random.Random(42)
    inputs = json.loads((clips / "measurements.json").read_text(encoding="utf8"))["rows"]
    rows = []
    data = dict(run=ledger.run, rows=rows, exact_partial_prefetch=True)

    def record(row):
        rows.append(row)
        data.update(summary=summary(rows), stt_frames=stt.sent, underruns=player.underruns)
        save(out, data)
        print(row["path"], row["index"], summarize([row]).get("tts_device"), flush=True)

    with Player(device) as player, Captions() as display:
        data["output_latency_s"] = player.stream.latency
        async with (
            Translator() as mt,
            Speaker(key, ledger, player) as tts,
            Interpreter(tts, mt, display, early=True) as pipeline,
        ):
            async with Scribe(key, ledger, pipeline.transcript, on_drop=pipeline.dropped) as stt:
                pipeline.scribe = stt
                order = []
                while len(order) < n + 1:
                    order += rng.sample(inputs, len(inputs))
                for i, item in enumerate(order[: n + 1]):
                    await pipeline.feed(clips / "audio" / item["input_file"])
                    row = await pipeline.result()
                    row.update(
                        path="live",
                        index=i,
                        clip=item["input_file"],
                        script=item["script"],
                        phase="cold" if i == 0 else "warm",
                    )
                    record(row)
        # Paired output-only crossover. One additional first request per connection.
        regions = []

        def region(response):
            regions.append(response.headers.get("x-region"))

        with httpx.Client(
            trust_env=False, timeout=30, event_hooks={"response": [region]}
        ) as client:
            sdk = ElevenLabs(api_key=key, httpx_client=client)
            async with Speaker(key, ledger, player) as paired:
                for source in rows.copy():
                    for arm in rng.sample(["http", "ws"], 2):
                        row = {k: source[k] for k in ("clip", "en", "phase", "index")}
                        row.update(path=arm, request=now())
                        if arm == "http":
                            pcm = await asyncio.to_thread(buffered, sdk, ledger, row["en"], row)
                            row["tts_region"] = regions[-1]
                            await player.enqueue(player.generation, pcm, row)
                        else:
                            ctx = await paired.say(row["en"], row, player.generation)
                            await paired.finish(ctx)
                        await player.drain()
                        if "device" not in row:
                            raise RuntimeError("missing device handoff")
                        record(row)
        print(table(data["summary"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--turns", type=int, default=30)
    parser.add_argument("--device", type=int)
    parser.add_argument("--out", type=Path, default=Path("runs/realtime.json"))
    args = parser.parse_args()
    try:
        asyncio.run(run(args.turns, args.out, args.device))
    except Exception as exc:
        raise SystemExit(json.dumps(diagnostic(exc))) from None
