"""Explicit live v2.1 study. Predefined arm order and the same shuffled fixture blocks."""

import argparse
import asyncio
import json
import random
import re
import wave

from .audio import FRAME, RATE, Player, now, voiced
from .errors import diagnostic
from .fixtures import RUNS, clip, sources
from .interpreter import Captions, Interpreter, Translator
from .metrics import save, summarize
from .sockets import Scribe, Speaker
from .usage import Ledger, api_key

# manual quiet time, prefix speculation, standby, MT
BIG = "qwen3:8b"
ARMS = {
    "base": (0, False, False, BIG),
    "endpoint": (160, False, False, BIG),
    "prefix": (0, True, False, BIG),
    "standby": (0, False, True, BIG),
    "small": (0, False, False, "qwen3:0.6b"),
    "combined": (160, True, True, BIG),
    "fast": (160, True, True, BIG),
    "barge": (160, True, True, BIG),
}
STAGES = {
    "fixture_device": ("fixture_end", "device"),
    "rms_device": ("vad_end", "device"),
    "rms100_device": ("rms100", "device"),
    "rms600_device": ("rms600", "device"),
    "fixture_commit": ("fixture_end", "commit"),
    "mt": ("mt_start", "translation"),
    "gap": ("first_translation", "tts_start"),
    "setup": ("context_start", "context_ready"),
    "request_device": ("request", "device"),
    "send_chunk": ("tts_start", "chunk"),
    "chunk_device": ("chunk", "device"),
    "stop_silence": ("barge", "silence"),
    "onset_silence": ("barge_onset", "silence"),
}


def read(i):
    with wave.open(str(clip(i)), "rb") as f:
        return f.readframes(f.getnframes())


def order(n):
    rng = random.Random(21)
    ids = [1]
    while len(ids) <= n:
        ids += rng.sample(range(1, 13), 12)
    return ids[: n + 1]


def norm(text):
    return re.sub(r"[^가-힣a-z0-9]", "", text.lower())


def describe(rows):
    stats = summarize(rows, STAGES)
    return dict(
        n=len(rows),
        unique=len({r["id"] for r in rows}),
        stats=stats,
        hits=sum(bool(r.get("prefetched")) for r in rows),
        attempts=sum(r.get("attempts", 0) > 0 for r in rows),
        early=sum(r["early"] for r in rows),
        split=sum(len(r["commits"]) != 1 for r in rows),
        mismatch=sum(r["mismatch"] for r in rows),
    )


async def drive(pipe, pcm, info):
    start = now()
    info.update(start=start, fixture_end=start + len(pcm) / (2 * RATE))
    for k in range(0, len(pcm) + 40 * FRAME, FRAME):
        block = pcm[k : k + FRAME].ljust(FRAME, b"\0")
        due = start + (k + FRAME) / (2 * RATE)
        await asyncio.sleep(max(0, due - now()))
        if k < len(pcm):
            for level in (100, 600):
                if voiced(block, level):
                    info[f"rms{level}"] = now()
        await pipe.input(block)


async def overlap(pipe, info):
    # Inject the first voiced frame of a different cached file at the interpreter's
    # local onset boundary. End the trial at silence, before sending replacement STT.
    p = pipe.speaker.player
    async with asyncio.timeout(8):
        while not pipe.active.get("device") or not p.size:
            await asyncio.sleep(0.002)
        await asyncio.sleep(0.04)
        info["interrupt_id"] = info["id"] % 12 + 1
        pcm = await asyncio.to_thread(read, info["interrupt_id"])
        row = pipe.active
        info["queued_bytes"] = p.size
        assert p.size and pipe.quiet >= 15
        block = next(
            b for b in (pcm[i : i + FRAME] for i in range(0, len(pcm), FRAME)) if voiced(b)
        )
        info["barge_onset"] = now()
        await pipe.observe(block)
        while "silence" not in row:
            await asyncio.sleep(0.002)
        pipe.quiet = 100
        while not pipe.completed.empty():
            pipe.completed.get_nowait()
        return row


async def run(name, device, out):
    ms, prefix, standby, model = ARMS[name]
    ledger = Ledger("study-" + name)
    key = api_key()
    rows = []
    report = dict(
        arm=name,
        run=ledger.run,
        manual_ms=ms,
        prefix=prefix,
        standby=standby,
        model=model,
        rows=rows,
    )
    items = sources()
    commits = []
    with Player(device) as player, Captions() as display:
        report["output_latency"] = player.stream.latency
        async with (
            Translator(model) as mt,
            Speaker(key, ledger, player, prepay=name == "fast") as sp,
        ):

            async def checked(text):
                output = await mt(text)
                # Never voice a long commentary from the small-model ablation.
                if len(output) > 80:
                    report["rejected"] = report.get("rejected", 0) + 1
                    return "Translation unavailable."
                return output

            async with Interpreter(
                sp, checked, display, early=prefix, standby=standby, manual_ms=ms
            ) as pipe:

                async def hear(text, final, stamp):
                    if final:
                        commits.append(dict(text=text, at=stamp))
                    await pipe.transcript(text, final, stamp)

                async with Scribe(key, ledger, hear, on_drop=pipe.dropped, manual=bool(ms)) as stt:
                    pipe.scribe = stt
                    for index, i in enumerate(
                        order(30 if name in ("combined", "barge", "fast") else 12)
                    ):
                        info = dict(id=i, index=index)
                        commits.clear()
                        pcm = await asyncio.to_thread(read, i)
                        await drive(pipe, pcm, info)
                        row = await overlap(pipe, info) if name == "barge" else await pipe.result()
                        row.update(info, commits=commits.copy())
                        row["mismatch"] = norm(row["ko"]) != norm(items[i - 1]["ko"])
                        row["early"] = row.get("manual", row["commit"]) < info["fixture_end"]
                        rows.append(row)
                        report.update(
                            cold=describe(rows[:1]),
                            warm=describe(rows[1:]),
                            frames=stt.sent,
                            unused_credit=sp.credit,
                            underruns=player.underruns,
                            regions=[stt.regions, sp.regions],
                        )
                        await asyncio.to_thread(save, out / (name + ".json"), report)
                        print(
                            name,
                            index,
                            i,
                            round(1000 * (row["device"] - info["fixture_end"])),
                            flush=True,
                        )
                        if len(commits) != 1 or not pipe.completed.empty():
                            raise RuntimeError("split segment")
    print(name, report["warm"]["stats"]["fixture_device"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--device", type=int)
    parser.add_argument("arms", nargs="+", choices=list(ARMS))
    args = parser.parse_args()
    for arm in args.arms:
        try:
            asyncio.run(run(arm, args.device, RUNS))
        except Exception as exc:
            print(json.dumps(diagnostic(exc)), flush=True)
            raise SystemExit(1) from None
