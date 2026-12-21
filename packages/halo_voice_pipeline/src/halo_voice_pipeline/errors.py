"""Allowlisted diagnostics. Never include the request, exception text or response body."""

import json
import sqlite3
import uuid

RUN = uuid.uuid4().hex[:12]


class StageError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def diagnostic(exc):
    if isinstance(exc, BaseExceptionGroup):
        return diagnostic(exc.exceptions[0])
    code = "PIPELINE_FAILURE"
    if isinstance(exc, StageError):
        code = exc.code
    elif isinstance(exc, sqlite3.OperationalError):
        code = "SQLITE_BUSY_OR_IO"
    elif isinstance(exc, TimeoutError):
        code = "DEADLINE_EXCEEDED"
    elif isinstance(exc, ConnectionError):
        code = "RECONNECT_EXHAUSTED"
    elif isinstance(exc, FileNotFoundError):
        code = "CHECK_INPUT_OR_CREDENTIAL_PATH"
    elif isinstance(exc, BufferError):
        code = "AUDIO_OR_CONTEXT_CAPACITY"
    elif isinstance(exc, (ValueError, json.JSONDecodeError)):
        code = "INVALID_FORMAT"
    return {"event": "failed", "code": code, "run": RUN}
