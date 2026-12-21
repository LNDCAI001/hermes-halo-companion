"""Korean WAV or microphone to Halo framebuffer and host audio."""

import argparse
import asyncio
import json
from contextlib import AsyncExitStack
from pathlib import Path

from .audio import Player
from .errors import diagnostic
from .interpreter import Captions, Interpreter, Translator, whisper_asr
from .metrics import summarize
from .sockets import Scribe, Speaker
from .usage import Ledger, api_key


async def run(args):
    ledger = Ledger("live")
    key = api_key()
    decode = await asyncio.to_thread(whisper_asr) if args.local_asr else None

    def report(row):
        print(
            json.dumps(
                {
                    "event": "interrupted" if "barge" in row else "turn",
                    "stt_region": row.get("stt_region"),
                    "tts_region": row.get("tts_region"),
                    "times_ms": summarize([row]),
                    **({"code": row["stop_error"]} if "stop_error" in row else {}),
                }
            ),
            flush=True,
        )

    with Player(args.device) as player, Captions(args.frame) as display:
        async with AsyncExitStack() as stack:
            enter = stack.enter_async_context
            translate = await enter(Translator())
            speaker = await enter(Speaker(key, ledger, player, prepay=True))
            pipeline = await enter(
                Interpreter(
                    speaker,
                    translate,
                    display,
                    early=args.early,
                    report=report,
                    manual_ms=getattr(args, "manual_ms", 0),
                )
            )
            if not decode:
                pipeline.scribe = await enter(
                    Scribe(
                        key,
                        ledger,
                        pipeline.transcript,
                        on_drop=pipeline.dropped,
                        manual=bool(pipeline.manual_ms),
                    )
                )
            await pipeline.feed(args.file, decode)
            # File EOF supplies VAD silence. Allow pending recognition and synthesis to drain.
            if not decode:
                await asyncio.sleep(1)
                await pipeline.scribe.online()
            async with asyncio.timeout(45):
                await pipeline.drain()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--mic", action="store_true")
    source.add_argument("--file", type=Path)
    parser.add_argument("--device", type=int, help="sounddevice output device index")
    parser.add_argument("--frame", type=Path, help="optional latest emulator PNG")
    parser.add_argument(
        "--manual-ms",
        choices=(0, 120, 160, 200),
        type=int,
        default=0,
        help="local silence gate with stability check, 0 for server VAD",
    )
    parser.add_argument("--early", action="store_true", help="prefetch local MT on partials")
    parser.add_argument(
        "--local-asr", action="store_true", help="use cached faster-whisper base instead of Scribe"
    )
    try:
        asyncio.run(run(parser.parse_args()))
    except Exception as exc:
        raise SystemExit(json.dumps(diagnostic(exc))) from None


if __name__ == "__main__":
    main()
