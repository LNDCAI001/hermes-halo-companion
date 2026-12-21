"""Initialize an empty, project-local store using Vestige's own migrations."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess


def store_dir(root: Path) -> Path:
    return root / "vestige-store"


def initialize(root: Path) -> Path:
    directory = store_dir(root).resolve()
    db = directory / "vestige.db"
    if db.exists():
        return db
    executable = shutil.which("vestige-mcp")
    if not executable:
        raise FileNotFoundError("Install vestige-mcp and add it to PATH first")
    directory.mkdir(parents=True, exist_ok=True)
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "halo-companion", "version": "0.1"},
        },
    }
    # EOF ends the stdio session after initialization. Never send an ingest.
    subprocess.run(
        [executable],
        input=(json.dumps(request) + "\n").encode(),
        stdout=subprocess.DEVNULL,
        env={**os.environ, "VESTIGE_DATA_DIR": str(directory),
             "VESTIGE_HTTP_ENABLED": "0", "VESTIGE_DASHBOARD_ENABLED": "false"},
        check=True,
        timeout=120,
    )
    if not db.is_file():
        raise RuntimeError(f"Vestige did not create {db}")
    return db


if __name__ == "__main__":
    print(initialize(Path.cwd()))
