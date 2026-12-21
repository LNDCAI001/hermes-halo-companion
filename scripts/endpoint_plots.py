"""Inspect final voiced vowels offline without loading any latency data.

Regenerate the plots used to label the last coherent harmonic structure by eye.
Positions are milliseconds from sample zero, independent of playback scheduling.
"""

import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw


def plot(path):
    with wave.open(str(path)) as reader:
        assert reader.getparams()[:3] == (1, 2, 16000)
        pcm = np.frombuffer(reader.readframes(reader.getnframes()), dtype="<i2") / 32768.0
    # 32 ms Hann window, 1 ms hop, lowest 4 kHz. Show the last 700 ms.
    offset = (len(pcm) // 1600) * 100 - 600
    samples = np.pad(pcm, (256, 256 + 1600))
    frames = np.lib.stride_tricks.sliding_window_view(samples, 512)[::16]
    windows = frames[offset : offset + 700] * np.hanning(512)
    magnitude = np.abs(np.fft.rfft(windows, axis=1)[:, :128]) / 128
    db = 20 * np.log10(np.maximum(magnitude, 1e-8))
    gray = np.clip((db + 80) * 255 / 65, 0, 255).astype("uint8")
    panel = Image.new("RGB", (776, 180), "#101621")
    panel.paste(Image.fromarray(gray.T[::-1]), (40, 18))
    draw = ImageDraw.Draw(panel)
    draw.text((5, 2), f"{path.stem}    4 kHz", fill="white")
    for t in range(0, 701, 10):
        x = 40 + t
        if t % 50 == 0:
            draw.line((x, 18, x, 146), fill="#15424a")
            draw.text((x - 11, 158), str(t + offset), fill="white")
        draw.line((x, 146, x, 154 if t % 50 == 0 else 150), fill="#62d8fd")
    return panel


if __name__ == "__main__":
    out = Path("runs")
    out.mkdir(exist_ok=True)
    files = sorted(Path("artifacts/v21/clips").glob("*.wav"))
    sheet = Image.new("RGB", (1552, 180 * ((len(files) + 1) // 2)))
    for i, path in enumerate(files):
        sheet.paste(plot(path), (776 * (i % 2), 180 * (i // 2)))
    sheet.save(out / "endpoint-plots.png")
