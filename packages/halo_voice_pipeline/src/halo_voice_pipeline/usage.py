"""Cross-process, fail-closed reservations. No request contents or credentials stored."""

import json
import os
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from .errors import StageError


def api_key():
    value = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not value:
        value = (
            Path(os.getenv("ELEVENLABS_KEY_FILE", Path.home() / ".secrets/elevenlabs_key.txt"))
            .expanduser()
            .read_text()
            .strip()
        )
    if not value:
        raise ValueError("Missing ElevenLabs credentials")
    return value


class Ledger:
    def __init__(self, purpose, path=None):
        self.path = path or Path(
            os.getenv("ELEVENLABS_LEDGER", Path.home() / ".elevenlabs-v2.sqlite")
        )
        self.run = purpose + "-" + uuid.uuid4().hex[:10]
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS runs(run TEXT PRIMARY KEY, chars INTEGER, frames INTEGER)"
            )
        self.reserve()

    def reserve(self, chars=0, frames=0):
        if min(chars, frames) < 0:
            raise ValueError("negative usage")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO runs VALUES(?,?,?) ON CONFLICT(run) DO UPDATE SET
                       chars=chars+excluded.chars,frames=frames+excluded.frames""",
                (self.run, chars, frames),
            )
            c, f = db.execute("SELECT sum(chars),sum(frames) FROM runs").fetchone()
            # Keep headroom for protocol details and uncertain delivery.
            if c > min(14500, int(os.environ.get("ELEVENLABS_CHAR_LIMIT", "14500"))) or f > min(
                57000, int(os.environ.get("ELEVENLABS_FRAME_LIMIT", "57000"))
            ):
                raise StageError("LIVE_BUDGET_EXHAUSTED")

    @staticmethod
    def report(path):
        with closing(sqlite3.connect(path)) as db:
            rows = [
                dict(run=r, chars=c, stt_seconds=f / 50)
                for r, c, f in db.execute("SELECT * FROM runs")
            ]
        return dict(
            runs=rows,
            chars=sum(r["chars"] for r in rows),
            stt_seconds=round(sum(r["stt_seconds"] for r in rows), 2),
        )


if __name__ == "__main__":
    print(json.dumps(Ledger.report(os.environ["ELEVENLABS_LEDGER"]), indent=2))
