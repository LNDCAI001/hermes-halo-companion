"""Keep voice tests offline, including model-price lookup at import time."""
import os
import socket

import pytest

os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    connect = socket.socket.connect

    def local_only(sock, address):
        # On Windows, asyncio creates its wake-up socket pair over loopback.
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return connect(sock, address)
        pytest.fail("Voice tests must run offline")

    monkeypatch.setattr(socket.socket, "connect", local_only)
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
