"""Shared fixtures: real Home Assistant core, fake battery API (no sockets)."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from homeassistant import bootstrap, config_entries, loader  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.setup import async_setup_component  # noqa: E402

import custom_components.marstek_local_api as integration  # noqa: E402
from custom_components.marstek_local_api import coordinator as co  # noqa: E402
from custom_components.marstek_local_api import api, config_flow  # noqa: E402
from fakes import FakeClient, FakeClock, VirtualTime  # noqa: E402


class FakeConfigEntries(config_entries.ConfigEntries):
    """The real hass.config_entries, recording the updates of entry doubles."""

    def __init__(self, hass) -> None:
        super().__init__(hass, {})
        self.updates: list[dict[str, Any]] = []

    def async_update_entry(self, entry, data=None, **kwargs) -> bool:
        if data is None or data == entry.data:
            return False
        entry.data = data
        self.updates.append(data)
        return True


async def _core(tmp_path, entries_factory) -> HomeAssistant:
    """A Home Assistant core with its registries loaded, like bootstrap does.

    Home Assistant 2026.2 and 2026.12 alike: async_load_base_functionality
    sets up and loads every registry (2026.12 requires dr.async_setup first).
    """
    instance = HomeAssistant(str(tmp_path))
    loader.async_setup(instance)
    instance.config_entries = entries_factory(instance)
    await bootstrap.async_load_base_functionality(instance)
    return instance


@pytest.fixture
async def hass(tmp_path):
    """A real (not started) HomeAssistant instance with the registries used."""
    instance = await _core(tmp_path, FakeConfigEntries)
    yield instance
    await instance.async_block_till_done()
    await instance.async_stop(force=True)


@pytest.fixture
async def full_hass(tmp_path, monkeypatch):
    """A running Home Assistant core whose Marstek UDP clients are fakes."""
    instance = await _core(tmp_path, lambda hass: config_entries.ConfigEntries(hass, {}))
    assert await async_setup_component(instance, "homeassistant", {})
    FakeClient.instances = []
    FakeClient.answers = {}
    FakeClient.gates_at_start = {}
    FakeClient.silent_at_start = set()
    FakeClient.no_socket = set()
    FakeClient.discovered = []
    for module in (co, integration, config_flow):
        monkeypatch.setattr(module, "MarstekUDPClient", FakeClient, raising=False)
    yield instance
    await instance.async_stop(force=True)



@pytest.fixture
def clock(monkeypatch):
    """Simulated time and clocks for the battery coordinators."""
    fake = FakeClock()
    monkeypatch.setattr(co, "async_track_time_interval", fake.track)
    monkeypatch.setattr(co, "async_call_later", fake.later)
    monkeypatch.setattr(co, "time", fake)
    return fake


@pytest.fixture
def vtime(monkeypatch):
    """Simulated time for the UDP clients (windows, resends, pacing)."""
    fake = VirtualTime()
    monkeypatch.setattr(api, "_now", fake.time)
    monkeypatch.setattr(api, "_sleep", fake.sleep)
    monkeypatch.setattr(api, "_wait", fake.wait)
    return fake


@pytest.fixture(autouse=True)
def _fresh_frame_times():
    """The last frame per battery address is module state: one per test."""
    frames = getattr(api, "_LAST_FRAME_AT", {})
    frames.clear()
    yield
    frames.clear()
