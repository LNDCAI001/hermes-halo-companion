"""All raw times use perf_counter seconds. Summaries are milliseconds."""

import json
import math
import statistics
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

STAGES = dict(
    end_commit=("vad_end", "commit"),
    translation=("mt_start", "translation"),
    tts_chunk=("tts_start", "chunk"),
    tts_complete=("tts_start", "final"),
    tts_device=("tts_start", "device"),
    end_device=("vad_end", "device"),
    barge_silence=("barge", "silence"),
)


def summarize(rows, stages=STAGES):
    result = {}
    for name, (start, end) in stages.items():
        values = sorted(
            (r[end] - r[start]) * 1000
            for r in rows
            if r.get(start) is not None and r.get(end) is not None
        )
        if values:
            result[name] = dict(
                n=len(values),
                p50=round(statistics.median(values), 2),
                p95=round(values[math.ceil(0.95 * len(values)) - 1], 2),
                max=round(values[-1], 2),
            )
    return result


def save(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf8", delete=False, dir=path.parent) as tmp:
        json.dump(data, tmp, ensure_ascii=False, indent=2)
        tmp.write("\n")
    for attempt in range(8):
        try:
            Path(tmp.name).replace(path)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.02 * 2**attempt)


def table(summary):
    lines = ["| Interval (ms) | N | p50 | p95 | max |", "|---|---:|---:|---:|---:|"]
    for group, metrics in summary.items():
        for name, r in metrics.items():
            lines.append(
                f"| {group} {name} | {r['n']} | {r['p50']:.2f} | {r['p95']:.2f} | {r['max']:.2f} |"
            )
    return "\n".join(lines)
