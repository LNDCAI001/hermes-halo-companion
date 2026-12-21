# Halo voice pipeline

From the last observed input frame above RMS 300 to the first Windows host callback, the [warm timing study](../../artifacts/v21/fast.json) measured **921.24 ms median, 1171.31 ms p95 and 1808.49 ms max** over 30 turns and 12 unique synthetic clips. This local detector measures energy. Audible onset and physical glasses were outside the test.

See the [workspace guide](../../README.md) for commands, diagrams, [raw results](../../artifacts/v21/) and latency definitions. Run from the workspace root. The guard ships a copy of the shared runtime.

## Input and translation

- [Audio](src/halo_voice_pipeline/audio.py) paces mono PCM16 at 16 kHz in 20 ms blocks. Mic reads and WAV I/O run off the event loop. A voiced block after 300 ms of quiet changes generation. The live RMS endpoint marks the last observed frame above 300. The study derives an independent file endpoint from the exact sample count.
- [Scribe](https://elevenlabs.io/docs/api-reference/speech-to-text/v-1-speech-to-text-realtime) defaults to server VAD with 300 ms silence, threshold 0.45 and minimum speech and silence of 100 ms. `--manual-ms 160` switches to manual commit. After that much local quiet, a partial must have been unchanged for 60 ms and end in punctuation, 요 or 다. A 300 ms fallback handles missing or unstable partials. The other selectable gates are 120 and 200 ms. Only 160 was measured live.
- [Interpreter](src/halo_voice_pipeline/interpreter.py) sends clauses on a boundary followed by whitespace or on commit. `--early` starts speculative MT after 45 ms without a change. A revised tail cancels the request. The worker requires generation and clause equality for reuse. Earlier complete clauses may already be audible if the prefix changes. Lua, PIL and PNG writes share a dedicated thread that keeps only the latest pending frame.
- New speech, a revised spoken prefix, correction markers such as 아니, 취소 and 잠깐, and a Scribe drop immediately clear the audio generation, detached work and local ASR buffer. A replacement worker can proceed while the old context closes. Overloading the bounded clause queue discards that generation with a warning. Local Whisper buffers up to 15 seconds or a silence boundary and decodes off-loop.

## Playback and recovery

[Transport](src/halo_voice_pipeline/sockets.py) keeps one Flash v2.5 multi-context connection with auto mode and automatic normalization. It primes a context, sends empty keepalives to open contexts and flushes each clause. Context close and final events share the writer lock. A normal close accepts queued audio until final. Revocation drops late chunks by generation. Timeouts and socket loss retire uncertain work. Reconnects use exponential backoff. No ambiguous text is replayed.

The host requests 10 ms output callbacks after 40 ms of pre-roll or a shorter finished tail. A 240 ms application FIFO backpressures the reader during PCM bursts. Additional audio may reside in transport or device buffers.

Both demos use a shared SQLite ledger. Set `ELEVENLABS_LEDGER` to a persistent private file outside the checkout. Keep it across runs. `ELEVENLABS_CHAR_LIMIT` and `ELEVENLABS_FRAME_LIMIT` lower the ceilings for all reservations in that file. A frame is 20 ms. STT reserves whole seconds in advance. TTS counts initialization and trailing spaces and can reserve blocks of 64 characters at speech onset. Unused reservations remain charged after shutdown. With an explicit path set, run `python -m halo_voice_pipeline.usage` to inspect totals.

Diagnostics carry a correlation ID and a code. Check the local model service for `LOCAL_MT_CHECK_OLLAMA`, ledger totals for `LIVE_BUDGET_EXHAUSTED`, account access for `SCRIBE_AUTH_ERROR` and output health for `NO_OUTPUT_CALLBACK`. The command logs omit provider response bodies and request headers. Study rows contain transcripts and translations. Use synthetic inputs.

The [v1 replay](../../scripts/spoken_translation.py) reads a separate cache. Historical `tts_first_byte_ms` measures SDK call to first PCM and `end_to_end_ms` measures ASR start to saved WAV. After a capture crash, verify the collector is stopped before clearing any stale reservation marker. Inspect the ledger and provider history first. Preserve ambiguous reservations.

## Timing details

[Raw monotonic rows](../../artifacts/v21/fast.json) use the first copy of PCM into the Windows callback, including any leading silence. The cold turn follows socket setup and an Ollama warm-up prompt. Other rows are warm. Setup begins before reserving the initialization space and ends after the local send. Request begins before acquiring a context. Intervals overlap. p50 is the median and p95 uses nearest rank.

| Interval in ms | N | Unique clips | p50 | p95 | Max |
|---|---:|---:|---:|---:|---:|
| Last voiced frame (RMS 300) → first host callback | 30 | 12 | 921.24 | 1171.31 | 1808.49 |
| Spectrogram label → first host callback | 30 | 12 | 887.54 | 1161.12 | 1799.82 |
| Fixture end → first host callback | 30 | 12 | 617.75 | 836.56 | 1475.26 |
| Last voiced frame (RMS 300) → fixture end | 30 | 12 | 315.69 | 352.78 | 353.10 |

Fixture end includes trailing WAV silence. For the independent label check, [generate spectrograms](../../scripts/endpoint_plots.py) from the cached clips and compare the [marked end of each final vowel](../../artifacts/v22/labels.json) to the time scale. The assistant picked one mark per clip from a 32 ms Hann window with a 1 ms hop and a 10 ms tick grid. A low-frequency residual after the vowel was excluded. The labels are subjective. They describe the source file and carry no information about device buffering.

| Interval in ms | N | Unique clips | p50 | p95 | Max |
|---|---:|---:|---:|---:|---:|
| Cold last voiced frame (RMS 300) → first host callback | 1 | 1 | 1099.54 | 1099.54 | 1099.54 |
| Cold fixture end → first host callback | 1 | 1 | 764.87 | 764.87 | 764.87 |
| Last voiced frame (RMS 100) → first host callback | 30 | 12 | 892.03 | 1150.71 | 1788.78 |
| Last voiced frame (RMS 600) → first host callback | 30 | 12 | 951.60 | 1190.45 | 1828.71 |
| Fixture end → Scribe commit | 30 | 12 | 160.71 | 204.93 | 218.29 |
| MT request → translation complete | 30 | 12 | 350.77 | 557.89 | 1086.30 |
| First translation ready → text send | 30 | 12 | 0.10 | 0.16 | 0.18 |
| Context setup start → init sent | 30 | 12 | 54.12 | 121.33 | 123.85 |
| TTS request → first host callback | 30 | 12 | 185.75 | 202.55 | 203.21 |
| Text send → first PCM | 30 | 12 | 180.07 | 197.64 | 200.32 |
| First PCM → first host callback | 30 | 12 | 4.74 | 10.06 | 10.53 |

## Warm ablations

These [study arms](../../artifacts/v21/) time the last observed frame above RMS 300 to the first host callback. The single-change arms each use one shuffled block. The longer runs repeat that order. Sessions ran sequentially, which leaves network and local load as possible confounders.

| Interval in ms | N | Unique clips | p50 | p95 | Max |
|---|---:|---:|---:|---:|---:|
| Base · server VAD, 8B | 12 | 12 | 1372.29 | 1512.67 | 1512.67 |
| Manual endpoint only | 12 | 12 | 1051.64 | 1224.71 | 1224.71 |
| Speculative translation only | 12 | 12 | 1161.18 | 1309.19 | 1309.19 |
| Standby only | 12 | 12 | 1286.36 | 1400.56 | 1400.56 |
| 0.6B only | 12 | 12 | 1256.28 | 1678.30 | 1678.30 |
| Endpoint + speculation + standby, 8B | 30 | 12 | 981.31 | 1356.65 | 1563.52 |
| Same combination + advance usage reservation | 30 | 12 | 921.24 | 1171.31 | 1808.49 |

- [Endpoint](../../artifacts/v21/endpoint.json) uses a local silence gate and stable Korean ending with a longer fallback. In the final run, 13 of 30 warm requests met the stability check. 27 requests preceded file end, all after the last voiced frame. No final transcript arrived before file end and no clip produced multiple commits. The station question was misrecognized on all three repetitions. It also failed in the baseline.
- [Speculation](../../artifacts/v21/prefix.json) starts local MT on a stable partial. Revisions cancel stale work. Only an exact clause and generation match can reach speech. The final run reused work started before commit on 12 of 27 turns with an attempt, or 12 of 30 warm turns.
- [Standby](../../artifacts/v21/standby.json) moves context creation toward speech onset. The final path also reserves a block of usage before translation finishes. Unused credit stays charged to the local ledger.
- [Small-model run](../../artifacts/v21/small.json) included one substituted “Translation unavailable” after overlong commentary. On [fixed scripts](../../artifacts/v21/references.json), [direct translations](../../artifacts/v21/models.json) preserved intent on [10 of 12 for 8B and 4 of 12 for 0.6B](../../artifacts/v21/intent.json) under a single subjective check. The final path keeps 8B.
- The global and [explicit US](../../artifacts/v21/us.json) recognition sockets both reported `x-region=us-central1`. Flash reported `asia-southeast1`. This test establishes no closer recognition route.

## Paired synthesis

[Paired rows](../../artifacts/v21/paired.json) reuse the final run’s English text, voice, PCM format and device with randomized arm order per pair. Request timing begins before usage reservation and any on-demand setup. Three warm WS contexts had already been initialized. HTTP uses Multilingual v2 with full buffering and a temporary WAV round trip. Flash v2.5 uses a persistent [multi-context WebSocket](https://elevenlabs.io/docs/api-reference/text-to-speech/v-1-text-to-speech-voice-id-multi-stream-input). This measures a bundle of changes to model, transport and playback. It excludes recognition, translation and WS handshake.

| Interval in ms | N | Unique clips | p50 | p95 | Max |
|---|---:|---:|---:|---:|---:|
| Buffered HTTP · request → callback | 30 | 12 | 335.94 | 632.00 | 649.38 |
| Streaming WS · request → callback | 30 | 12 | 206.75 | 295.74 | 509.54 |
| WS · context setup start → init sent | 30 | 12 | 12.21 | 90.96 | 93.07 |
| HTTP · SDK call → first bytes | 30 | 12 | 286.84 | 593.78 | 595.06 |
| WS · text send → first PCM | 30 | 12 | 178.81 | 198.51 | 446.33 |

## Reproduce the study

Run at the repository root. Install both Ollama models for the small-model comparison. Only the first command below runs entirely locally. Each `--live` command consumes provider budget. Configure the [shared ledger](#playback-and-recovery) first. Outputs go to ignored `runs/` and replace earlier runs there. The paired command reads `runs/fast.json`.

```sh
uv run --no-sync python -m halo_voice_pipeline.mt_check
uv run --no-sync python -m halo_voice_pipeline.study --live base endpoint prefix standby small combined barge fast
uv run --no-sync python -m halo_voice_pipeline.compare --live --route
uv run --no-sync python -m halo_voice_pipeline.compare --live
```

Recreate the endpoint audit locally without live calls. Outputs stay under `runs/`.

```sh
uv run --no-sync python scripts/endpoint_plots.py
uv run --no-sync python scripts/audit_endpoints.py
```

### Other workspace tests

Run suites separately because package names overlap. Real Bluetooth integration requires glasses.

```sh
uv run --no-sync python -m pytest -q packages/halo_emulator/tests
uv run --no-sync python -m pytest -q packages/halo_companion/tests
uv run --no-sync python -m pytest -q packages/brilliant_msg/tests packages/brilliant_ble/tests/test_smp.py packages/brilliant_ble/tests/test_chunk_lua_string.py
```
