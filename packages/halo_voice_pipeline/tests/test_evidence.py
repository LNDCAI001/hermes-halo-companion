"""Independent audit of clocks, coverage of the fixture set and nearest-rank tails."""

import hashlib
import json
import subprocess
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "artifacts/v21"
PAIRS = dict(
    end_commit=("vad_end", "commit"),
    translation=("mt_start", "translation"),
    tts_chunk=("tts_start", "chunk"),
    tts_complete=("tts_start", "final"),
    tts_device=("tts_start", "device"),
    end_device=("vad_end", "device"),
    fixture_device=("fixture_end", "device"),
    rms_device=("vad_end", "device"),
    rms100_device=("rms100", "device"),
    rms600_device=("rms600", "device"),
    fixture_commit=("fixture_end", "commit"),
    mt=("mt_start", "translation"),
    gap=("first_translation", "tts_start"),
    setup=("context_start", "context_ready"),
    request_device=("request", "device"),
    send_chunk=("tts_start", "chunk"),
    chunk_device=("chunk", "device"),
    label_device=("label_end", "device"),
    rms_fixture=("vad_end", "fixture_end"),
    label_fixture=("label_end", "fixture_end"),
    stop_silence=("barge", "silence"),
    onset_silence=("barge_onset", "silence"),
)


def verify(rows, stats):
    for label, reported in stats.items():
        a, b = PAIRS[label]
        samples = sorted(1000 * (r[b] - r[a]) for r in rows)
        n = len(samples)
        mid = (samples[n // 2] + samples[(n - 1) // 2]) / 2
        upper = samples[(95 * n + 99) // 100 - 1]
        assert reported == dict(
            n=n, p50=round(mid, 2), p95=round(upper, 2), max=round(samples[-1], 2)
        ), label


def read(name):
    return json.loads((ROOT / (name + ".json")).read_text(encoding="utf8"))


def test_fixture_timeline_and_summaries():
    files = read("manifest")["clips"]
    assert len({f["sha256"] for f in files}) >= 12
    for item in files:
        path = ROOT / "clips" / f"{item['id']:02}.wav"
        assert hashlib.sha256(path.read_bytes()).hexdigest() == item["sha256"]
        with wave.open(str(path)) as f:
            assert f.getnframes() == item["samples"] and f.getparams()[:3] == (1, 2, 16000)
    baseline = read("base")["rows"][1:]
    for name in ("base", "endpoint", "prefix", "standby", "small", "combined", "barge", "fast"):
        data = read(name)
        rows = data["rows"]
        assert [r["id"] for r in rows[1:13]] == [r["id"] for r in baseline]
        assert data["warm"]["unique"] == len({r["id"] for r in rows[1:]}) == 12
        assert data["warm"]["n"] == len(rows) - 1
        verify(rows[1:], data["warm"]["stats"])
        verify(rows[:1], data["cold"]["stats"])
        for r in rows:
            assert abs(r["fixture_end"] - r["start"] - files[r["id"] - 1]["samples"] / 16000) < 1e-7
            assert (
                r["context_start"]
                <= r["context_ready"]
                <= r["tts_start"]
                <= r["chunk"]
                <= r["device"]
            )
            assert r["request"] <= r["tts_start"]
            if name == "barge":
                assert (
                    r["queued_bytes"] > 0
                    and r["device"] < r["barge_onset"] <= r["barge"] <= r["silence"]
                )
        if name in ("fast", "combined", "barge"):
            assert len(rows) >= 31
        assert data["warm"]["hits"] == sum(bool(r.get("prefetched")) for r in rows[1:])
    for model in read("models").values():
        verify(model["rows"], model["summary"])


def test_comparison_clocks():
    data = read("paired")
    for arm in ("ws", "http"):
        rows = [r for r in data["rows"] if r["path"] == arm and r["index"]]
        assert len(rows) == 30 and len({r["id"] for r in rows}) == 12
        verify(rows, data["stats"][arm])
        for row in rows:
            assert row["request"] <= row["tts_start"] <= row["chunk"] <= row["device"]
            if arm == "ws":
                assert row["context_start"] <= row["context_ready"] <= row["tts_start"]
                # Idle keepalive can prepare a context during the preceding HTTP arm.
                if row["context_start"] < row["request"]:
                    assert row["context_ready"] <= row["request"]
            original = read("fast")["rows"][row["index"]]
            assert row["en"] == original["en"] and row["id"] == original["id"]
    route = read("us")
    verify(route["rows"][1:], route["stats"])


def test_hygiene():
    root = ROOT.parents[1]
    # A clean clone has no archive. An existing checkout may keep an ignored copy.
    if (root / ".git").exists():
        tracked = subprocess.check_output(
            ["git", "ls-files", "--", "archive", "scripts/diagnostics"], cwd=root
        )
        assert not tracked
        subprocess.run(["git", "check-ignore", "-q", "archive/probe.wav"], cwd=root, check=True)
    assert not list((root / "artifacts").glob("t6*"))
    ignored = (root / ".gitignore").read_text().splitlines()
    assert all(
        pattern in ignored for pattern in ("/latest.png", "/my-run*.json", "/runs/", "/archive/")
    )


def test_spectral_label_audit():
    folder = ROOT.parent / "v22"
    labels = json.loads((folder / "labels.json").read_text())["clips"]
    report = json.loads((folder / "endpoints.json").read_text())
    source = read("fast")
    assert report["source"] == source["run"]
    assert len({c["sha256"] for c in labels}) == report["unique"] == 12
    by_id = {c["id"]: c for c in labels}
    for clip in read("manifest")["clips"]:
        label = by_id[clip["id"]]
        assert label["sha256"] == clip["sha256"]
        assert 0 < label["end_ms"] * 16 <= clip["samples"]
    for row, prior in zip(report["rows"], source["rows"][1:], strict=True):
        assert all(prior[key] == value for key, value in row.items() if key != "label_end")
        expected = prior["start"] + by_id[prior["id"]]["end_ms"] / 1000
        assert abs(row["label_end"] - expected) < 1e-8
    verify(report["rows"], report["stats"])
    assert report["requests_before_label"] == sum(
        r["manual"] < r["label_end"] for r in report["rows"]
    )
