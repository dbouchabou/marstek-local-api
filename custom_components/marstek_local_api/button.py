"""Button platform for Marstek Local API: one button per operating mode."""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MODE_AI, MODE_AUTO, MODE_MANUAL
from .coordinator import MarstekConfigEntry
from .entity import MarstekBatteryEntity, MarstekEntityDescription, battery_entities

DEFAULT_MANUAL_MODE_CFG: dict[str, int | str] = {
    "time_num": 9,
    "start_time": "00:00",
    "end_time": "00:00",
    "week_set": 0,
    "power": 0,
    "enable": 0,
}


def mode_config(mode: str) -> dict:
    """ES.SetMode configuration sent by a mode button."""
    if mode == MODE_AUTO:
        return {"mode": MODE_AUTO, "auto_cfg": {"enable": 1}}
    if mode == MODE_AI:
        return {"mode": MODE_AI, "ai_cfg": {"enable": 1}}
    if mode == MODE_MANUAL:
        return {"mode": MODE_MANUAL, "manual_cfg": dict(DEFAULT_MANUAL_MODE_CFG)}
    return {}


@dataclass(frozen=True, kw_only=True)
class MarstekButtonEntityDescription(MarstekEntityDescription, ButtonEntityDescription):
    """Describes a mode button (``mode``: the mode it switches to).

    Always available: Home Assistant silently skips unavailable entities in
    a button.press call, so a controller pressing a button of a battery that
    does not answer would lose the press without an error. Like the services
    it tries (degraded window) and raises "did not answer".
    """

    mode: str
    always_available: bool = True


BUTTON_TYPES: tuple[MarstekButtonEntityDescription, ...] = (
    MarstekButtonEntityDescription(
        key="auto_mode_button", name="Auto mode", icon="mdi:auto-mode", mode=MODE_AUTO,
    ),
    MarstekButtonEntityDescription(
        key="ai_mode_button", name="AI mode", icon="mdi:brain", mode=MODE_AI,
    ),
    MarstekButtonEntityDescription(
        key="manual_mode_button", name="Manual mode", icon="mdi:calendar-clock", mode=MODE_MANUAL,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MarstekConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the mode buttons of every battery."""
    async_add_entities(
        battery_entities(entry.runtime_data.coordinator, MarstekModeButton, BUTTON_TYPES)
    )


class MarstekModeButton(MarstekBatteryEntity, ButtonEntity):
    """Button switching one battery to an operating mode."""

    entity_description: MarstekButtonEntityDescription

    async def async_press(self) -> None:
        """Send the mode change; errors are raised as HomeAssistantError."""
        await self.coordinator.async_set_mode(mode_config(self.entity_description.mode))
