# Hermes Halo Companion · Korean to spoken English

**921.24 ms median, 1171.31 ms p95, 1808.49 ms max** from the last Korean input frame above RMS 300 to the first Windows audio callback. [30 warm turns across 12 synthetic clips](artifacts/v21/fast.json) on one Seoul host. This measures local energy detection and a host buffer handoff. Acoustic speech end, audible output and physical glasses were outside the measurement.

The interpreter streams Korean captions to a Halo emulator, translates clauses locally and plays English as audio arrives. New speech revokes the old audio generation before the network close. The companion [Voice Correction Guard](https://github.com/LNDCAI001/voice-correction-guard) uses the same playback code to interrupt a spoken confirmation and veto a pending SQLite write.

```mermaid
flowchart LR
    IN[Mic or paced WAV] --> V[Local speech detector]
    IN --> S[Scribe v2 Realtime · ko]
    IN -. optional .-> W[Local faster-whisper]
    S -->|partials| H[Halo emulator]
    S -->|clauses and commits| M[Local Qwen3 via Ollama]
    W --> M
    M -->|English| H
    M --> T[Flash v2.5 · one multi-context socket]
    T --> J[Generation check and PCM queue]
    J --> P[PortAudio output callback]
    V -->|new speech| X[Revoke generation and clear queue]
    S -->|correction| X
    X --> J
    X -->|close context| T
```

## Try it

Run from the repository root with Python 3.11 and uv. Install once, then run the offline tests with loopback WebSockets and simulated audio. The silent v1 replay uses cached captions and WAVs.

```sh
uv sync --locked --all-packages
uv run --no-sync python -m pytest -q packages/halo_voice_pipeline/tests
uv run --no-sync python -X utf8 scripts/spoken_translation.py --silent
```

For live interpretation, start local Ollama with `qwen3:8b`. Supply `ELEVENLABS_API_KEY` privately or select a private file with `ELEVENLABS_KEY_FILE`. Set `ELEVENLABS_LEDGER` to a persistent path shared with Guard. Live use sends input audio and translated text to ElevenLabs and consumes provider credits. Use headphones with the mic.

```sh
uv run --no-sync python -m halo_voice_pipeline.live --file artifacts/v21/clips/03.wav --manual-ms 160 --early --frame latest.png
uv run --no-sync python -m halo_voice_pipeline.live --mic
```

The file example uses the measured configuration. Mic mode defaults to server VAD. Use `--device` for an output index. `--local-asr` uses a cached faster-whisper model on complete utterances. Synthesis remains online.

## Where the clock starts

| Interval in ms | N | Unique clips | p50 | p95 | Max |
|---|---:|---:|---:|---:|---:|
| Last voiced frame (RMS 300) → first host callback | 30 | 12 | 921.24 | 1171.31 | 1808.49 |
| Spectrogram label → first host callback | 30 | 12 | 887.54 | 1161.12 | 1799.82 |
| Fixture end → first host callback | 30 | 12 | 617.75 | 836.56 | 1475.26 |
| Last voiced frame (RMS 300) → fixture end | 30 | 12 | 315.69 | 352.78 | 353.10 |

The first callback copies generated PCM, including possible leading silence. The primary clock starts when the last 20 ms block above RMS 300 was observed. For an independent check I marked the last coherent vowel bands on [spectrograms](scripts/endpoint_plots.py) without using timing data. The [labels](artifacts/v22/labels.json) are assistant estimates to the nearest 10 ms. [The offline audit](artifacts/v22/endpoints.json) aligns them with the original warm rows.

Fixture end uses the scheduled start plus the exact sample count. It **includes trailing WAV silence**, so it yields a shorter interval. The final row is computed from paired timestamps. p50 is the median and p95 uses nearest rank. The [underlying run](artifacts/v21/fast.json) predates the file shutdown fix. The benchmark uses a separate result path and its timed stages are unchanged.

## Interruption

In the [overlap trials](artifacts/v21/barge.json), a different clip’s first voiced frame entered the local onset detector while PCM was queued and playing. Silence means the next zero-filled host callback. The test ended before sending replacement speech to Scribe.

| Interval in ms | N | Unique clips | p50 | p95 | Max |
|---|---:|---:|---:|---:|---:|
| Local stop → silent callback | 30 | 12 | 5.12 | 10.29 | 10.82 |
| Injected onset → silent callback | 30 | 12 | 5.17 | 10.34 | 10.86 |

[The shutdown regression](packages/halo_voice_pipeline/tests/test_file_drain.py) blocks replacement translation during file drain. The live runner follows the active worker across interruption, waits for replacement playback and surfaces translation failures.

## Limits and supporting code

The short clips use one synthetic voice. They cannot establish performance in noise or on long, overlapping conversations. The station question was misrecognized on each repetition. A spoken clause cannot be taken back.

- [Pipeline guide](packages/halo_voice_pipeline/README.md) covers timing stages, ablations, the HTTP comparison, budgets and reproduction commands.
- The [Halo emulator](packages/halo_emulator/) renders the captions. [SDK](packages/brilliant_sdk/) and [companion](packages/halo_companion/) code support the wider hardware project.
- Historical t6 media and diagnostics remain available in v1 commit `9987caf`. Generated outputs and local archives are ignored.

[MIT license](LICENSE) for original code. Vendored components retain their licenses.
