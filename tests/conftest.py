"""Shared fixtures: real Home Assistant core, fake battery API (no sockets)."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from homeassistant import config_entries, loader  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import (  # noqa: E402
    device_registry as dr,
    entity_registry as er,
    frame,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component  # noqa: E402

import custom_components.marstek_local_api as integration  # noqa: E402
from custom_components.marstek_local_api import coordinator as co  # noqa: E402
from custom_components.marstek_local_api import api  # noqa: E402
from fakes import FakeClient, FakeClock, VirtualTime  # noqa: E402


class FakeConfigEntries:
    """Minimal hass.config_entries: records entry updates."""

    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []

    def async_update_entry(self, entry, data=None, **kwargs) -> bool:
        if data is None or data == entry.data:
            return False
        entry.data = data
        self.updates.append(data)
        return True


@pytest.fixture
async def hass(tmp_path):
    """A real (not started) HomeAssistant instance with the registries used."""
    instance = HomeAssistant(str(tmp_path))
    frame.async_setup(instance)
    await dr.async_load(instance)
    await ir.async_load(instance)
    instance.config_entries = FakeConfigEntries()
    yield instance
    await instance.async_block_till_done()
    await instance.async_stop(force=True)


@pytest.fixture
async def full_hass(tmp_path, monkeypatch):
    """A running Home Assistant core whose Marstek UDP clients are fakes."""
    instance = HomeAssistant(str(tmp_path))
    frame.async_setup(instance)
    loader.async_setup(instance)
    await er.async_load(instance)
    await dr.async_load(instance)
    await ir.async_load(instance)
    instance.config_entries = config_entries.ConfigEntries(instance, {})
    await instance.config_entries.async_initialize()
    assert await async_setup_component(instance, "homeassistant", {})
    FakeClient.instances = []
    FakeClient.answers = {}
    FakeClient.gates_at_start = {}
    FakeClient.silent_at_start = set()
    for module in (co, integration):
        monkeypatch.setattr(module, "MarstekUDPClient", FakeClient, raising=False)
    yield instance
    await instance.async_stop(force=True)



@pytest.fixture
def clock(monkeypatch):
    """Simulated time and clocks for the battery coordinators."""
    fake = FakeClock()
    monkeypatch.setattr(co, "async_track_time_interval", fake.track)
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
