"""Join pre-labelled sample positions to existing warm rows. No live transport."""

import argparse
import hashlib
import json
from pathlib import Path

from halo_voice_pipeline.metrics import save, summarize

ROOT = Path(__file__).resolve().parents[1] / "artifacts"


def audit():
    clips = json.loads((ROOT / "v22/labels.json").read_text(encoding="utf8"))["clips"]
    ends = {}
    for clip in clips:
        path = ROOT / "v21/clips" / f"{clip['id']:02}.wav"
        if hashlib.sha256(path.read_bytes()).hexdigest() != clip["sha256"]:
            raise ValueError("Label does not match WAV")
        ends[clip["id"]] = clip["end_ms"]
    data = json.loads((ROOT / "v21/fast.json").read_text(encoding="utf8"))
    rows = []
    for r in data["rows"][1:]:
        rows.append(
            {
                **{
                    k: r[k]
                    for k in ("index", "id", "start", "vad_end", "fixture_end", "manual", "device")
                },
                "label_end": r["start"] + ends[r["id"]] / 1000,
            }
        )
    stages = {
        "rms_device": ("vad_end", "device"),
        "label_device": ("label_end", "device"),
        "fixture_device": ("fixture_end", "device"),
        "rms_fixture": ("vad_end", "fixture_end"),
        "label_fixture": ("label_end", "fixture_end"),
    }
    return dict(
        source=data["run"],
        unique=len({r["id"] for r in rows}),
        requests_before_label=sum(r["manual"] < r["label_end"] for r in rows),
        rows=rows,
        stats=summarize(rows, stages),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=Path("runs/endpoints.json"))
    save(parser.parse_args().out, audit())
