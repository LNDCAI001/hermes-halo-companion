"""Isolate MT speed and record unedited outputs against fixed Korean scripts."""

import asyncio

from .audio import now
from .fixtures import RUNS, sources
from .interpreter import Translator
from .metrics import save, summarize


async def main():
    result = {}
    for model in ("qwen3:8b", "qwen3:0.6b"):
        rows = []
        async with Translator(model) as mt:
            for item in sources():
                start = now()
                output = await mt(item["ko"])
                rows.append(dict(id=item["id"], mt_start=start, translation=now(), en=output))
        result[model] = dict(rows=rows, summary=summarize(rows))
        save(RUNS / "models.json", result)


if __name__ == "__main__":
    asyncio.run(main())
