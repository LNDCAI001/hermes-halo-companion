"""Output crossover and STT route control. Reuse the same fixture IDs as the main study."""

import argparse
import asyncio
import json
import random

from .audio import Player, now
from .benchmark import buffered
from .errors import diagnostic
from .fixtures import RUNS
from .metrics import save, summarize
from .sockets import Scribe, Speaker
from .study import drive, order, read
from .usage import Ledger, api_key


async def route():
    from elevenlabs.environment import ElevenLabsEnvironment

    ledger = Ledger("us-control")
    rows = []
    base = ElevenLabsEnvironment.PRODUCTION_US.value.replace("https://", "wss://") + "/v1"

    async def handler(text, final, stamp):
        if final:
            row.update(ko=text, commit=stamp)

    class Input:
        async def input(self, block):
            await stt.audio(block)

    async with Scribe(api_key(), ledger, handler, base=base) as stt:
        for i in order(12):
            row = {"id": i, "stt_region": stt.region}
            await drive(Input(), await asyncio.to_thread(read, i), row)
            async with asyncio.timeout(3):
                while "commit" not in row:
                    await asyncio.sleep(0.005)
            rows.append(row)
            await asyncio.to_thread(
                save,
                RUNS / "us.json",
                dict(
                    run=ledger.run,
                    base=base,
                    rows=rows,
                    frames=stt.sent,
                    stats=summarize(rows[1:], {"fixture_commit": ("fixture_end", "commit")}),
                ),
            )


async def paired(device):
    import httpx
    from elevenlabs.client import ElevenLabs

    key = api_key()
    ledger = Ledger("crossover")
    rng = random.Random(21)
    # Check for a saved warm turn before opening any paid transport.
    raw = json.loads((RUNS / "fast.json").read_text(encoding="utf8"))
    source = raw["rows"]
    if not source or not raw.get("warm", {}).get("n"):
        raise ValueError("missing warm turns")
    regions = []
    rows = []
    with (
        Player(device) as p,
        httpx.Client(
            trust_env=False,
            timeout=30,
            event_hooks={"response": [lambda res: regions.append(res.headers.get("x-region"))]},
        ) as client,
    ):
        sdk = ElevenLabs(api_key=key, httpx_client=client)
        async with Speaker(key, ledger, p) as speaker:
            for r in source:
                for arm in rng.sample(["ws", "http"], 2):
                    row = dict(path=arm, id=r["id"], index=r["index"], en=r["en"], request=now())
                    if arm == "http":
                        pcm = await asyncio.to_thread(buffered, sdk, ledger, row["en"], row)
                        row["tts_region"] = regions[-1]
                        await p.enqueue(p.generation, pcm, row)
                    else:
                        ctx = await speaker.say(row["en"], row, p.generation)
                        await speaker.finish(ctx)
                    await p.drain()
                    assert "device" in row
                    rows.append(row)
                stats = {
                    k: summarize(
                        [r for r in rows if r["path"] == k and r["index"] > 0],
                        {
                            "request_device": ("request", "device"),
                            "setup": ("context_start", "context_ready"),
                            "send_chunk": ("tts_start", "chunk"),
                        },
                    )
                    for k in ("ws", "http")
                }
                await asyncio.to_thread(
                    save, RUNS / "paired.json", dict(run=ledger.run, rows=rows, stats=stats)
                )
                print(r["index"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--route", action="store_true")
    parser.add_argument("--device", type=int)
    args = parser.parse_args()
    try:
        asyncio.run(route() if args.route else paired(args.device))
    except Exception as exc:
        raise SystemExit(json.dumps(diagnostic(exc))) from None
