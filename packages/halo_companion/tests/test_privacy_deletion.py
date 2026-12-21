"""Tests for privacy mode, data deletion, store isolation, and capture edge cases.

These tests verify:
1. Privacy mode suppresses med names on the display
2. Data deletion clears all capture records
3. Store isolation (VESTIGE_DATA_DIR is project-local)
4. Capture envelope carries proper consent/sensitivity/retention metadata
5. Edge cases: empty med name, concurrent taps, reset after privacy toggle
"""
from __future__ import annotations

import asyncio
import shutil
import sqlite3
from contextlib import closing
from datetime import date, datetime, time as dtime

import pytest

from halo_companion.controller import (
    MSG_REMINDER,
    MSG_TEXT_ECHO,
    MedSchedule,
    MedsController,
    MedsState,
)
from halo_companion.store import initialize, store_dir
from halo_emulator import CaptureListener, EmulatorBrilliantMsg, HaloEvent, HaloEmulator


# --------------------------------------------------------------------------- #
# Privacy mode tests                                                           #
# --------------------------------------------------------------------------- #

def test_privacy_mode_suppresses_med_name_on_tap(tmp_path):
    """In privacy mode, process_tap replaces the med name with [PRIVATE]."""

    async def scenario():
        emu = HaloEmulator(sandbox_dir=tmp_path, print_handler=None)
        frame = EmulatorBrilliantMsg(emu)
        ctrl = MedsController(frame, privacy_mode=True)
        await ctrl.start()
        try:
            result = await ctrl.process_tap("aspirin")
            assert result.is_double_dose is False
            # The display text in the result still has the real name (state tracking)
            assert "aspirin" in result.display_text

            # But what was sent to the device should have [PRIVATE]
            echo = await _display_echoes(frame)
            assert any("[PRIVATE]" in e for e in echo), f"privacy echo: {echo}"
            assert not any("aspirin" in e for e in echo), f"med name leaked: {echo}"
        finally:
            await ctrl.stop()

    asyncio.run(scenario())


def test_privacy_mode_suppresses_med_name_on_reminder(tmp_path):
    """In privacy mode, fire_reminder sends [PRIVATE] instead of the med name."""

    async def scenario():
        emu = HaloEmulator(sandbox_dir=tmp_path, print_handler=None)
        frame = EmulatorBrilliantMsg(emu)
        ctrl = MedsController(frame, privacy_mode=True)
        await ctrl.start()
        try:
            await ctrl.fire_reminder("aspirin")

            echo = await _display_echoes(frame)
            # The echo should contain [PRIVATE], not aspirin
            assert any("[PRIVATE]" in e for e in echo), f"privacy echo: {echo}"
            assert not any("aspirin" in e for e in echo), f"med name leaked: {echo}"
        finally:
            await ctrl.stop()

    asyncio.run(scenario())


def test_privacy_mode_toggle(tmp_path):
    """Toggling privacy_mode mid-session changes what gets displayed."""

    async def scenario():
        emu = HaloEmulator(sandbox_dir=tmp_path, print_handler=None)
        frame = EmulatorBrilliantMsg(emu)
        ctrl = MedsController(frame, privacy_mode=False)
        await ctrl.start()
        try:
            # First tap: privacy off -> med name visible
            await ctrl.process_tap("aspirin")
            echo1 = await _display_echoes(frame)
            assert any("aspirin" in e for e in echo1), f"expected name: {echo1}"

            # Toggle privacy on
            ctrl.privacy_mode = True
            emu.clear_bluetooth_sent()

            # Fire reminder (not tap): reminder always includes med name
            await ctrl.fire_reminder("aspirin")

            echo2 = await _display_echoes(frame)
            # The echo should contain [PRIVATE], not aspirin
            assert any("[PRIVATE]" in e for e in echo2), f"expected private: {echo2}"
            assert not any("aspirin" in e for e in echo2), f"leaked: {echo2}"
        finally:
            await ctrl.stop()

    asyncio.run(scenario())


def test_privacy_mode_off_shows_med_name(tmp_path):
    """With privacy_mode=False (default), med names are visible."""

    async def scenario():
        emu = HaloEmulator(sandbox_dir=tmp_path, print_handler=None)
        frame = EmulatorBrilliantMsg(emu)
        ctrl = MedsController(frame, privacy_mode=False)
        await ctrl.start()
        try:
            await ctrl.process_tap("aspirin")
            echo = await _display_echoes(frame)
            assert any("aspirin" in e for e in echo), f"expected name: {echo}"
        finally:
            await ctrl.stop()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# Data deletion tests                                                          #
# --------------------------------------------------------------------------- #

def test_clear_all_data_wipes_state():
    """clear_all_data() removes all capture records."""
    state = MedsState()
    day = date(2026, 8, 13)
    state.record_capture("aspirin", day)
    state.record_capture("vitamin", day)
    state.record_capture("aspirin", day)

    assert state.taken_today("aspirin", day) == 2
    assert state.taken_today("vitamin", day) == 1

    cleared = state.clear_all()
    assert cleared == 2  # 2 distinct (med, day) keys

    assert state.taken_today("aspirin", day) == 0
    assert state.taken_today("vitamin", day) == 0
    assert state.all_records() == {}


def test_clear_all_data_returns_zero_when_empty():
    """clear_all_data() on empty state returns 0."""
    state = MedsState()
    cleared = state.clear_all()
    assert cleared == 0


def test_controller_clear_all_data(tmp_path):
    """MedsController.clear_all_data() delegates to MedsState.clear_all()."""

    async def scenario():
        emu = HaloEmulator(sandbox_dir=tmp_path, print_handler=None)
        frame = EmulatorBrilliantMsg(emu)
        ctrl = MedsController(frame)
        await ctrl.start()
        try:
            await ctrl.process_tap("aspirin")
            assert ctrl._state.taken_today("aspirin") == 1

            cleared = ctrl.clear_all_data()
            assert cleared == 1
            assert ctrl._state.taken_today("aspirin") == 0
        finally:
            await ctrl.stop()

    asyncio.run(scenario())


def test_all_records_returns_snapshot():
    """all_records() returns a copy, not a reference to internal state."""
    state = MedsState()
    day = date(2026, 8, 13)
    state.record_capture("aspirin", day)

    records = state.all_records()
    assert len(records) == 1

    # Mutating the snapshot should not affect internal state
    records.clear()
    assert state.taken_today("aspirin", day) == 1


# --------------------------------------------------------------------------- #
# Store isolation tests                                                        #
# --------------------------------------------------------------------------- #

def test_vestige_store_is_project_local(tmp_path):
    assert store_dir(tmp_path) == tmp_path / "vestige-store"


def test_vestige_store_ignores_global_store(tmp_path, monkeypatch):
    global_dir = tmp_path / "global"
    monkeypatch.setenv("VESTIGE_DATA_DIR", str(global_dir))
    assert store_dir(tmp_path) != global_dir


@pytest.mark.skipif(not shutil.which("vestige-mcp"), reason="requires vestige-mcp")
def test_vestige_store_has_expected_schema(tmp_path):
    """Run the real migrations without reading or writing a user's store."""
    db = initialize(tmp_path)
    assert db == store_dir(tmp_path) / "vestige.db"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        assert {"knowledge_nodes", "deletion_tombstones", "fsrs_cards"} <= tables
        assert conn.execute("SELECT count(*) FROM knowledge_nodes").fetchone() == (0,)


def test_vestige_store_is_never_replaced(tmp_path):
    db = store_dir(tmp_path) / "vestige.db"
    db.parent.mkdir()
    db.write_bytes(b"existing store")
    assert initialize(tmp_path) == db
    assert db.read_bytes() == b"existing store"


# --------------------------------------------------------------------------- #
# Capture envelope tests                                                       #
# --------------------------------------------------------------------------- #

def test_capture_envelope_has_privacy_fields():
    """HaloEvent envelope includes consent_state, sensitivity, retention_class."""
    event = HaloEvent(
        source="halo",
        modality="tap",
        consent_state="user-confirmed",
        sensitivity="medium",
        retention_class="ephemeral",
        payload=b"\x04\x00",
    )
    envelope = event.envelope()
    assert envelope["consent_state"] == "user-confirmed"
    assert envelope["sensitivity"] == "medium"
    assert envelope["retention_class"] == "ephemeral"


def test_capture_listener_respects_custom_consent(tmp_path):
    """CaptureListener can be configured with custom consent/sensitivity."""
    emu = HaloEmulator(sandbox_dir=tmp_path, print_handler=None)
    frame = EmulatorBrilliantMsg(emu)

    events: list[HaloEvent] = []
    listener = CaptureListener(
        frame,
        consent_state="implicit",
        sensitivity="high",
        retention_class="session",
        on_event=events.append,
    )

    # Verify the listener was configured with custom values
    assert listener._consent_state == "implicit"
    assert listener._sensitivity == "high"
    assert listener._retention_class == "session"


def test_capture_event_to_json_roundtrip():
    """HaloEvent serializes to JSON and the envelope is valid."""
    event = HaloEvent(
        source="halo",
        modality="photo",
        consent_state="user-confirmed",
        sensitivity="high",
        retention_class="ephemeral",
        payload=b"\x07\x00\x01",
    )
    json_str = event.to_json()
    assert "consent_state" in json_str
    assert "user-confirmed" in json_str
    assert "ephemeral" in json_str


# --------------------------------------------------------------------------- #
# Edge case tests                                                              #
# --------------------------------------------------------------------------- #

def test_meds_state_multiple_meds_same_day():
    """Multiple different meds tracked independently on the same day."""
    state = MedsState()
    day = date(2026, 8, 13)

    r1 = state.record_capture("aspirin", day)
    r2 = state.record_capture("vitamin", day)
    r3 = state.record_capture("aspirin", day)

    assert r1.is_double_dose is False
    assert r2.is_double_dose is False  # different med, first time
    assert r3.is_double_dose is True   # same med, second time


def test_meds_state_reset_specific_med():
    """reset_day(med) only clears that specific med."""
    state = MedsState()
    day = date(2026, 8, 13)
    state.record_capture("aspirin", day)
    state.record_capture("vitamin", day)

    state.reset_day("aspirin", day)
    assert state.taken_today("aspirin", day) == 0
    assert state.taken_today("vitamin", day) == 1


def test_meds_state_reset_all():
    """reset_day(med=None) clears all meds for the day."""
    state = MedsState()
    day = date(2026, 8, 13)
    state.record_capture("aspirin", day)
    state.record_capture("vitamin", day)

    state.reset_day(day=day)
    assert state.taken_today("aspirin", day) == 0
    assert state.taken_today("vitamin", day) == 0


def test_med_schedule_wraps_to_next_day():
    """MedSchedule.next_due() wraps to tomorrow when all today's times pass."""
    sched = MedSchedule("aspirin", [dtime(8, 0), dtime(20, 0)])
    late = datetime(2026, 8, 13, 23, 0)
    nxt = sched.next_due(late)
    assert nxt is not None
    assert nxt.date() == date(2026, 8, 14)
    assert nxt.time() == dtime(8, 0)


def test_med_schedule_empty_times():
    """MedSchedule with no times returns None for next_due."""
    sched = MedSchedule("aspirin", [])
    nxt = sched.next_due(datetime(2026, 8, 13, 12, 0))
    assert nxt is None


def test_capture_result_fields():
    """CaptureResult has all required fields."""
    state = MedsState()
    result = state.record_capture("aspirin", date(2026, 8, 13))
    assert hasattr(result, "med")
    assert hasattr(result, "day")
    assert hasattr(result, "count_today")
    assert hasattr(result, "is_double_dose")
    assert hasattr(result, "display_text")
    assert result.med == "aspirin"


# --------------------------------------------------------------------------- #
# Helpers                                                                      #
# --------------------------------------------------------------------------- #

async def _display_echoes(frame: EmulatorBrilliantMsg) -> list[str]:
    """Wait for the Lua loop to acknowledge a display update after startup."""
    for _ in range(100):
        echoes = _text_echoes(frame)
        if any(text != "Meds\nready" for text in echoes):
            return echoes
        await asyncio.sleep(0.02)
    raise AssertionError(f"No display update received: {echoes}")


def _text_echoes(frame: EmulatorBrilliantMsg) -> list[str]:
    """Extract MSG_TEXT_ECHO payloads from the BLE send log."""
    out = []
    for pkt in frame.get_bluetooth_sent():
        if pkt and pkt[0] == MSG_TEXT_ECHO:
            out.append(pkt[1:].decode("utf-8", errors="replace"))
    return out
