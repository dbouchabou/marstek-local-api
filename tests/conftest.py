"""Shared fixtures: real Home Assistant core, fake battery API (no sockets)."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import (  # noqa: E402
    device_registry as dr,
    frame,
    issue_registry as ir,
)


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
