"""Exercise the CLI and paired benchmark with a loopback provider and dummy PortAudio."""

import asyncio
import base64
import json
import wave
from types import SimpleNamespace

import httpx
import pytest
import sounddevice
from halo_voice_pipeline import benchmark, live, sockets
from halo_voice_pipeline.audio import frames
from halo_voice_pipeline.interpreter import whisper_asr
from websockets.asyncio.server import serve

PCM = b"\x01\x10" * 320


class Output:
    latency = 0.01

    def __init__(self, callback, **kwargs):
        self.callback = callback

    def tick(self):
        self.callback(bytearray(320), 160, None, False)
        self.timer = asyncio.get_running_loop().call_later(0.005, self.tick)

    def start(self):
        self.tick()

    def abort(self):
        self.timer.cancel()

    def close(self):
        pass


async def test_full_benchmark_and_live(tmp_path, monkeypatch):
    async def fake(ws):
        utterance = False
        async for raw in ws:
            m = json.loads(raw)
            if m.get("message_type") == "input_audio_chunk":
                if any(base64.b64decode(m["audio_base_64"])):
                    utterance = True
                    await ws.send(json.dumps(dict(message_type="partial_transcript", text="안녕")))
                elif utterance:
                    utterance = False
                    await ws.send(
                        json.dumps(dict(message_type="committed_transcript", text="안녕"))
                    )
            elif m.get("flush"):
                await ws.send(
                    json.dumps(
                        dict(context_id=m["context_id"], audio=base64.b64encode(PCM * 3).decode())
                    )
                )
            elif m.get("close_context"):
                await ws.send(json.dumps(dict(context_id=m["context_id"], is_final=True)))

    def http(request):
        if request.url.host == "127.0.0.1":
            assert request.url.path == "/api/chat"
            return httpx.Response(200, json={"message": {"content": "Hi."}})
        assert request.url.path.endswith("/stream")
        return httpx.Response(200, content=PCM * 3, headers={"x-region": "fake"})

    sync, asyn = httpx.Client, httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: sync(transport=httpx.MockTransport(http), **kw)
    )
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: asyn(transport=httpx.MockTransport(http), **kw)
    )
    monkeypatch.setattr(sounddevice, "RawOutputStream", Output)
    monkeypatch.setenv("ELEVENLABS_API_KEY", "dummy")
    monkeypatch.setenv("ELEVENLABS_LEDGER", str(tmp_path / "ledger"))
    (tmp_path / "audio").mkdir()
    source = tmp_path / "audio" / "source.wav"
    with wave.open(str(source), "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(PCM)
    (tmp_path / "measurements.json").write_text(
        json.dumps({"rows": [{"input_file": source.name, "script": "hello"}]})
    )
    async with serve(fake, "127.0.0.1", 0) as server:
        base = "ws://127.0.0.1:" + str(server.sockets[0].getsockname()[1])

        def connect(url, **kw):
            from websockets.asyncio.client import connect as local

            return local(url.replace(sockets.BASE, base), **kw)

        monkeypatch.setattr(sockets, "connect", connect)
        await benchmark.run(1, tmp_path / "result", None, tmp_path)
        legacy = json.loads((tmp_path / "result").read_text())
        assert len(legacy["rows"]) == 6
        assert legacy["summary"]["ws warm"]["setup"]["n"] == 1
        assert legacy["summary"]["http warm"]["request_device"]["n"] == 1
        args = SimpleNamespace(
            device=None, local_asr=False, file=source, early=True, frame=tmp_path / "display.png"
        )
        await live.run(args)
        assert args.frame.is_file()
        from halo_voice_pipeline import compare, fixtures, mt_check, study

        monkeypatch.setattr(fixtures, "ROOT", tmp_path)
        monkeypatch.setattr(compare, "RUNS", tmp_path)
        monkeypatch.setattr(mt_check, "RUNS", tmp_path)
        (tmp_path / "references.json").write_text(
            json.dumps([{"ko": "안녕", "id": 1}]), encoding="utf8"
        )
        await asyncio.to_thread(fixtures.capture)
        await asyncio.to_thread(fixtures.capture)
        await mt_check.main()
        monkeypatch.setattr(study, "order", lambda n: [1, 1])
        monkeypatch.setattr(compare, "order", lambda n: [1, 1])
        monkeypatch.setattr(study, "read", lambda i: PCM)
        monkeypatch.setattr(compare, "read", lambda i: PCM)
        await study.run("fast", None, tmp_path)
        await compare.paired(None)
        assert len(json.loads((tmp_path / "paired.json").read_text())["rows"]) == 4
        monkeypatch.setattr(
            sockets,
            "connect",
            lambda url, **kw: connect(sockets.BASE + "/speech-to-text/realtime", **kw),
        )
        await compare.route()
        assert json.loads((tmp_path / "us.json").read_text())["frames"] > 0


async def test_mic_overflow_and_local_whisper(monkeypatch):
    import faster_whisper

    class Input:
        def __init__(self, **kw):
            assert kw["blocksize"] == 320
            self.overflow = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, n):
            old = self.overflow
            self.overflow = True
            return PCM, old

    monkeypatch.setattr(sounddevice, "RawInputStream", Input)
    mic = frames(None)
    assert await anext(mic) == PCM
    with pytest.raises(BufferError):
        await anext(mic)

    def model(*args, **kw):
        assert kw["local_files_only"]
        return SimpleNamespace(transcribe=lambda *a, **k: ([SimpleNamespace(text=" 안녕")], None))

    monkeypatch.setattr(faster_whisper, "WhisperModel", model)
    assert whisper_asr()(PCM) == "안녕"


def test_live_cli_routes_without_network(monkeypatch):
    import sys

    selected = []

    async def inspect(args):
        selected.append(args)

    monkeypatch.setattr(live, "run", inspect)
    monkeypatch.setattr(sys, "argv", ["live", "--mic", "--local-asr", "--early"])
    live.main()
    assert selected[0].mic and selected[0].local_asr and selected[0].early
