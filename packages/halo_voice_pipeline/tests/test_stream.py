"""Real loopback WebSocket frames, no credentials, model weights or audio hardware."""

import asyncio
import base64
import json
import threading
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from halo_voice_pipeline.audio import ZERO, Player, frames, now
from halo_voice_pipeline.benchmark import buffered
from halo_voice_pipeline.interpreter import Interpreter
from halo_voice_pipeline.metrics import save, table
from halo_voice_pipeline.sockets import Scribe, Speaker
from halo_voice_pipeline.speech import SpeechOutput
from halo_voice_pipeline.usage import Ledger, api_key
from websockets.asyncio.server import serve

PCM = b"\x01\x10" * 640
ENC = base64.b64encode(PCM).decode()


def callback(player):
    dest = bytearray(320)
    player.render(dest, 160, None, None)
    return bytes(dest)


@pytest.fixture
def ledger(tmp_path):
    return Ledger("test", tmp_path / "test.db")


@pytest.fixture
async def wire():
    state = SimpleNamespace(
        messages=[], paths=[], drop=set(), closed=[], late=asyncio.Event(), release=asyncio.Event()
    )

    async def handler(ws):
        assert ws.request.headers["xi-api-key"] == "dummy"
        path = urlsplit(ws.request.path)
        query = parse_qs(path.query)
        state.paths.append(path.path)
        stt = path.path.endswith("realtime")
        if stt:
            assert query["model_id"] == ["scribe_v2_realtime"] and query["commit_strategy"] == [
                "vad"
            ]
        else:
            assert path.path.endswith("/multi-stream-input")
            assert query["auto_mode"] == ["true"] and query["output_format"] == ["pcm_16000"]
        if stt in state.drop:
            state.drop.remove(stt)
            await ws.close(1011)
            return
        async for raw in ws:
            m = json.loads(raw)
            state.messages.append(m)
            if stt:
                assert len(base64.b64decode(m["audio_base_64"])) == 640
                for kind, text in [("partial", "안녕, 친구"), ("committed", "안녕, 친구야.")]:
                    await ws.send(json.dumps(dict(message_type=kind + "_transcript", text=text)))
            elif m.get("close_socket"):
                break
            else:
                cid = m["context_id"]
                assert cid not in state.closed
                if m.get("flush"):
                    await ws.send(json.dumps(dict(contextId=cid, audio=ENC)))
                if m.get("close_context"):
                    state.closed.append(cid)
                    if state.late.is_set():
                        await asyncio.wait_for(state.release.wait(), 3)
                        await ws.send(json.dumps(dict(context_id=cid, audio=ENC)))
                    await ws.send(json.dumps(dict(contextId=cid, isFinal=True)))

    async with serve(handler, "127.0.0.1", 0, server_header=None) as server:
        state.url = "ws://127.0.0.1:" + str(server.sockets[0].getsockname()[1])
        yield state


async def until(condition):
    async with asyncio.timeout(4):
        while not condition():
            await asyncio.sleep(0.005)


async def test_partial_clause_commit_and_streaming(wire, ledger):
    p = Player()
    captions = []

    async def translate(text):
        return {"안녕,": "Hello,", "친구야.": "friend."}[text]

    async with (
        Speaker("dummy", ledger, p, wire.url) as speaker,
        Interpreter(speaker, translate, lambda *s: captions.append(s)) as pipeline,
    ):
        async with Scribe("dummy", ledger, pipeline.transcript, base=wire.url) as stt:
            pipeline.scribe = stt
            await pipeline.observe(PCM[:640])
            await stt.audio(ZERO)
            await until(lambda: p.size)
            assert callback(p) == PCM[:320]
            await until(lambda: not pipeline.completed.empty())
            while p.size:
                callback(p)
            row = await pipeline.result()
            assert row["en"] == "Hello, friend."
            assert captions[0] == ("안녕, 친구", "")
            assert row["partial"] <= row["commit"] and row["device"] >= row["chunk"]
    assert len(wire.closed) == 1
    assert [m["text"] for m in wire.messages if m.get("flush")] == ["Hello, ", "friend. "]
    assert wire.messages[-1] == {"close_socket": True}


async def test_close_race_and_barge(wire, ledger):
    p = Player()
    row = {}
    wire.late.set()
    async with Speaker("dummy", ledger, p, wire.url) as sp:
        ctx = await sp.say("old", row, 0, last=False)
        await until(lambda: p.size)
        assert callback(p) == PCM[:320] and not ctx.done.is_set()
        await asyncio.gather(sp.interrupt(row), sp.interrupt())
        assert not p.size and callback(p) == bytes(320)
        assert row["silence"] >= row["barge"]
        assert await sp.say("forbidden", {}, 0, ctx) is None
        with pytest.raises(ValueError):
            await sp.say("bad", {}, p.generation, ctx)
        assert not ctx.done.is_set()
        wire.release.set()
        await sp.finish(ctx)
        assert ctx.state == "closed" and sp.dropped == 1 and p.size == 0
        new = await sp.say("replacement", {}, p.generation)
        await sp.finish(new)
        assert callback(p) == PCM[:320]
        assert new.id != ctx.id and wire.closed.count(ctx.id) == 1


@pytest.mark.parametrize("stt", [True, False])
async def test_backoff_reconnect(wire, ledger, stt):
    wire.drop.add(stt)
    p = Player()
    received = []

    async def hear(*args):
        received.append(args)

    service = (
        Scribe("dummy", ledger, hear, base=wire.url)
        if stt
        else Speaker("dummy", ledger, p, wire.url)
    )
    async with service:
        await until(lambda: len(service.regions) == 2 or service.reader.done())
        await service.online()
        if stt:
            await service.audio(ZERO)
            await until(lambda: len(received) == 2)
        else:
            ctx = await service.say("ok", {}, p.generation)
            await service.finish(ctx)
            assert p.size
    assert len(wire.paths) == 2


async def test_revised_partial_and_correction(wire, ledger):
    async def translate(text):
        await asyncio.sleep(0.005)
        return text

    p = Player()
    async with (
        Speaker("dummy", ledger, p, wire.url) as sp,
        Interpreter(sp, translate, lambda *_: None, early=True) as pipeline,
    ):
        await pipeline.transcript("먼저", False, now())
        await pipeline.transcript("두번째", False, now())
        await pipeline.transcript("두번째", True, now())
        await until(lambda: p.size)
        await pipeline.transcript("아니 취소", False, now())
        assert not p.size
        await pipeline.transcript("아니 취소", True, now())
        await until(lambda: p.size)
        assert [m["text"] for m in wire.messages if m.get("flush")] == ["두번째 ", "아니 취소 "]


async def test_wav_and_offline_fallback(tmp_path, wire, ledger):
    path = tmp_path / "source.wav"
    with wave.open(str(path), "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(PCM + bytes(4))
    blocks = [b async for b in frames(path, tail=1)]
    assert len(blocks) == 4 and all(len(b) == 640 for b in blocks)

    async def translate(text):
        return "hello"

    p = Player()
    async with (
        Speaker("dummy", ledger, p, wire.url) as sp,
        Interpreter(sp, translate, lambda *_: None) as pipeline,
    ):
        await pipeline.feed(path, lambda data: "안녕")
        await until(lambda: p.size)
        while p.size:
            callback(p)
        row = await pipeline.result()
        assert row["stt_region"] == "local"


def test_jitter_threshold_and_generation():
    p = Player()
    row = {}
    p.push(0, PCM[:640], row)
    assert callback(p) == bytes(320)
    p.push(0, PCM[640:], row)
    assert callback(p) == PCM[:320]
    p.interrupt()
    assert not p.push(0, PCM, row)
    with pytest.raises(ValueError):
        p.push(1, b"x", row)
    assert callback(p) == bytes(320)


def test_limits_and_credentials(ledger, tmp_path, monkeypatch):
    path = tmp_path / "value"
    path.write_text("fixture")
    monkeypatch.setenv("ELEVENLABS_KEY_FILE", str(path))
    assert api_key() == "fixture"
    monkeypatch.setenv("ELEVENLABS_API_KEY", "env")
    assert api_key() == "env"
    ledger.reserve(chars=14499, frames=56999)
    other = Ledger("second", ledger.path)
    with pytest.raises(RuntimeError):
        other.reserve(chars=2)
    with pytest.raises(RuntimeError):
        other.reserve(frames=2)
    assert Ledger.report(ledger.path)["chars"] == 14499


def test_http_stream_contract(tmp_path, monkeypatch, ledger):
    from halo_voice_pipeline import speech

    output = SpeechOutput(tmp_path, online=True)
    sdk = output.client = Mock()
    http = output.http = Mock()
    stream = sdk.text_to_speech.stream
    stream.return_value = [b"", PCM]
    monkeypatch.setattr(speech, "time", SimpleNamespace(perf_counter=iter([1, 1.125, 2]).__next__))
    audio = output.render("Hello")
    assert audio.first_byte_ms == 125 and audio.total_ms == 1000
    assert output.render("Hello").cached
    assert stream.call_count == 1
    opts = stream.call_args.kwargs
    assert opts["output_format"] == "pcm_16000" and opts["request_options"]["max_retries"] == 0
    assert opts["request_options"]["chunk_size"] is None
    assert buffered(sdk, ledger, "other", {}) == PCM
    output.close()
    http.close.assert_called_once()


@pytest.mark.parametrize("chunks", [[], [b"x"], RuntimeError("sensitive body")])
def test_failed_http_is_reserved(tmp_path, chunks):
    out = SpeechOutput(tmp_path, online=True)
    out.client = Mock()
    stream = out.client.text_to_speech.stream
    if isinstance(chunks, Exception):
        stream.side_effect = chunks
    else:
        stream.return_value = chunks
    with pytest.raises((ValueError, RuntimeError)) as exc:
        out.render("test")
    assert "sensitive" not in str(exc)
    with pytest.raises(RuntimeError, match="Already requested"):
        out.render("test")
    assert not (tmp_path / ".generating").exists()


async def test_asr_concurrency_and_temp_paths(tmp_path):
    from halo_voice_pipeline.translator import KoreanVoiceTranslator

    translator = KoreanVoiceTranslator()
    translator.config.temp_dir = tmp_path
    paths = []
    gate = threading.Event()

    def recognize(path, **kwargs):
        paths.append(path)
        assert gate.wait(2)
        return [], SimpleNamespace(language="ko")

    translator._asr_model = SimpleNamespace(transcribe=recognize)
    jobs = [asyncio.create_task(translator.translate_bytes(b"wav")) for _ in range(2)]
    await until(lambda: len(paths) == 2)
    assert paths[0] != paths[1]
    gate.set()
    await asyncio.gather(*jobs)
    assert not list(tmp_path.iterdir())
    await translator.close()


def test_results_recompute(tmp_path):
    path = Path(__file__).resolve().parents[3] / "artifacts/realtime.json"
    data = json.loads(path.read_text(encoding="utf8"))
    rows = data["rows"]
    from .test_evidence import verify

    for group, reported in data["summary"].items():
        path, phase = group.split()
        verify([r for r in rows if r["path"] == path and r["phase"] == phase], reported)
    assert data["summary"]["live warm"]["end_device"]["n"] >= 30
    for row in rows:
        assert row["tts_start"] <= row["chunk"] <= row["device"]
        assert (
            sum(
                r["index"] == row["index"] and r["en"] == row["en"] and r["clip"] == row["clip"]
                for r in rows
            )
            == 3
        )
    assert "p95" in table(data["summary"])
    save(tmp_path / "out.json", data)


async def test_keepalive_and_stale_ack(wire, ledger, monkeypatch):
    from halo_voice_pipeline import sockets

    monkeypatch.setattr(sockets, "KEEPALIVE", 0.025)
    p = Player()
    async with Speaker("dummy", ledger, p, wire.url) as sp:
        await until(lambda: any(m.get("text") == "" for m in wire.messages))
        assert all("context_id" in m for m in wire.messages)
        wire.late.set()
        ctx = await sp.say("first", {}, p.generation)
        await until(lambda: ctx.id in wire.closed)
        await asyncio.sleep(0.09)
        assert not ctx.done.is_set()
        wire.release.set()
        await sp.finish(ctx)
        await until(lambda: sp.standby is not None)
        assert sp.standby.id != ctx.id


async def test_drop_during_speech_retires_generation(wire, ledger):
    p = Player()
    async with Speaker("dummy", ledger, p, wire.url) as sp:
        ctx = await sp.say("abandoned", {}, 0, last=False)
        await until(lambda: p.size)
        await sp.ws.close()
        with pytest.raises(ConnectionError):
            await sp.finish(ctx)
        assert not p.size and p.generation == 1
        assert await sp.say("never", {}, 0) is None
        fresh = await sp.say("recovered", {}, p.generation)
        await sp.finish(fresh)
        assert callback(p) == PCM[:320]
        assert [m["text"] for m in wire.messages if m.get("flush")] == ["abandoned ", "recovered "]


async def test_stale_mt_cannot_start_speech(wire, ledger):
    p = Player()
    waiting = asyncio.Event()
    go = asyncio.Event()

    async def translate(text):
        waiting.set()
        await go.wait()
        return "old"

    async with (
        Speaker("dummy", ledger, p, wire.url) as sp,
        Interpreter(sp, translate, lambda *_: None) as pipeline,
    ):
        await pipeline.observe(PCM[:640])
        await pipeline.transcript("old", True, now())
        await asyncio.wait_for(waiting.wait(), 2)
        for _ in range(15):
            await pipeline.observe(ZERO)
        await pipeline.observe(PCM[:640])
        go.set()
        await pipeline.jobs.join()
        assert p.generation == 1 and not any(m.get("flush") for m in wire.messages)


def test_legacy_median_and_stale_lock(tmp_path):
    import statistics

    root = Path(__file__).resolve().parents[3] / "artifacts/spoken"
    rows = json.loads((root / "measurements.json").read_text(encoding="utf8"))["rows"]
    assert statistics.median(r["tts_first_byte_ms"] for r in rows) == 312.19
    (tmp_path / ".generating").touch()
    with pytest.raises(FileExistsError):
        SpeechOutput(tmp_path)._reserve(tmp_path / "a.wav", 1)
    assert not (tmp_path / "usage.json").exists()


async def test_keepalive_failure_reconnects_and_streams(wire, ledger, monkeypatch):
    from halo_voice_pipeline import sockets

    monkeypatch.setattr(sockets, "KEEPALIVE", 0.02)
    player = Player()
    async with Speaker("dummy", ledger, player, wire.url) as speaker:
        first = speaker.standby
        send = speaker.send
        injected = asyncio.Event()

        async def fail_first_ping(**message):
            if message.get("text") == "" and not injected.is_set():
                injected.set()
                raise OSError("dropped keepalive")
            await send(**message)

        monkeypatch.setattr(speaker, "send", fail_first_ping)
        await asyncio.wait_for(injected.wait(), 2)
        await until(lambda: len(speaker.regions) > 1)
        await speaker.online()
        assert first.state == "lost" and first.done.is_set()
        assert speaker.standby.id != first.id
        assert not speaker.keep.done()
        ctx = await speaker.say("fresh", {}, player.generation)
        await speaker.finish(ctx)
        assert ctx.state == "closed" and callback(player) == PCM[:320]
        assert [m["text"] for m in wire.messages if m.get("flush")] == ["fresh "]
