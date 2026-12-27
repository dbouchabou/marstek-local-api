"""Base classes shared by every Marstek entity (sensors, binary sensors, buttons).

One battery entity class per platform, all derived from
:class:`MarstekBatteryEntity`, which carries what they have in common: the
device (built here only), ``has_entity_name``, the ``{mac}_{key}`` unique_id,
the declaration of the data category read, and the availability. The
"Marstek System" aggregate entities derive from :class:`MarstekSystemEntity`.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import SensorStateClass
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import (
    MarstekDataUpdateCoordinator,
    MarstekSystemCoordinator,
    system_identifier,
    system_unique_id,
)
from .device_capabilities import device_supports

MANUFACTURER = "Marstek"


@dataclass(frozen=True, kw_only=True)
class MarstekEntityDescription(EntityDescription):
    """Fields shared by the Marstek entity descriptions.

    ``category``: data category the entity reads (polling on demand and
    freshness). ``capability``: the entity only exists for models that have
    it (device_capabilities.py). ``value_fn``: value from the coordinator
    data; ``coordinator_fn``: value from the coordinator itself.
    ``attributes_fn``: state attributes from the coordinator.
    ``always_available``: available even when the battery is not reachable.
    """

    category: str | None = None
    capability: str | None = None
    value_fn: Callable[[dict], Any] | None = None
    coordinator_fn: Callable[[Any], Any] | None = None
    attributes_fn: Callable[[Any], dict[str, Any]] | None = None
    always_available: bool = False


def battery_device_info(coordinator: MarstekDataUpdateCoordinator) -> DeviceInfo:
    """Home Assistant device of a battery (identifier: its MAC key)."""
    return DeviceInfo(
        identifiers={(DOMAIN, coordinator.device_id)},
        name=coordinator.battery.device_name,
        manufacturer=MANUFACTURER,
        model=coordinator.device_model or "Unknown",
        sw_version=str(coordinator.firmware_version or "Unknown"),
    )


class MarstekEntity(CoordinatorEntity):
    """Any Marstek entity: named after its device, unique_id ``{prefix}_{key}``."""

    _attr_has_entity_name = True
    entity_description: MarstekEntityDescription

    def __init__(
        self,
        coordinator: MarstekDataUpdateCoordinator | MarstekSystemCoordinator,
        description: MarstekEntityDescription,
        unique_id_prefix: str | None,
        device_info: DeviceInfo,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{unique_id_prefix}_{description.key}"
        self._attr_device_info = device_info

    @property
    def _keeps_last_value(self) -> bool:
        """Energy counters keep their last valid value (no gaps in statistics)."""
        return getattr(self.entity_description, "state_class", None) == (
            SensorStateClass.TOTAL_INCREASING
        )

    @property
    def available(self) -> bool:
        """The only availability rule, battery and system entities alike.

        Available while the battery (system: at least one battery) is
        reachable. Energy counters stay available with their last valid
        value once it (one of them) answered since start; the system
        totals stay unknown until every battery answered (SystemCounters).
        ``always_available`` entities (Last message received, Reachable,
        mode buttons) always are.
        """
        if self.entity_description.always_available:
            return True
        if self._keeps_last_value:
            return self.coordinator.answered_since_start
        return self.coordinator.is_reachable

    def _value(self) -> Any:
        """Value of the entity; None (unknown) when its category is stale."""
        description = self.entity_description
        if description.coordinator_fn:
            return description.coordinator_fn(self.coordinator)
        if not description.value_fn:
            return None
        if (
            description.category
            and not self._keeps_last_value
            and not self.coordinator.is_category_fresh(description.category)
        ):
            return None
        return description.value_fn(self.coordinator.data or {})

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Attributes computed from the coordinator, if the description has some."""
        if self.entity_description.attributes_fn:
            return self.entity_description.attributes_fn(self.coordinator)
        return None


class MarstekBatteryEntity(MarstekEntity):
    """Entity of one battery, listening to that battery's coordinator only.

    A publication of one battery (poll, mode change, read-back) refreshes
    its own entities only. The entity declares the category it reads once
    added to Home Assistant (disabled entities are never added): categories
    nobody reads are not polled (wifi, ble).

    Availability (MarstekEntity.available) is re-evaluated at each due time
    of the battery's clock, even without an answer.
    """

    coordinator: MarstekDataUpdateCoordinator

    def __init__(
        self,
        coordinator: MarstekDataUpdateCoordinator,
        description: MarstekEntityDescription,
    ) -> None:
        """Initialize the entity of a battery."""
        super().__init__(
            coordinator, description, coordinator.device_id, battery_device_info(coordinator)
        )

    async def async_added_to_hass(self) -> None:
        """Register the category of this entity."""
        await super().async_added_to_hass()
        if category := self.entity_description.category:
            self.coordinator.register_category_use(category)

    async def async_will_remove_from_hass(self) -> None:
        """Unregister the category of this entity."""
        if category := self.entity_description.category:
            self.coordinator.unregister_category_use(category)
        await super().async_will_remove_from_hass()


class MarstekSystemEntity(MarstekEntity):
    """Aggregate entity of the "Marstek System" device (multi-battery entries)."""

    coordinator: MarstekSystemCoordinator

    def __init__(
        self,
        coordinator: MarstekSystemCoordinator,
        description: MarstekEntityDescription,
    ) -> None:
        """Initialize the system entity."""
        super().__init__(
            coordinator,
            description,
            system_unique_id(coordinator.batteries),
            DeviceInfo(
                identifiers={(DOMAIN, system_identifier(coordinator.batteries))},
                name="Marstek System",
                manufacturer=MANUFACTURER,
                model="System",
            ),
        )



def battery_entities[EntityT: MarstekBatteryEntity, DescriptionT: MarstekEntityDescription](
    coordinator: MarstekSystemCoordinator,
    entity_class: Callable[[MarstekDataUpdateCoordinator, DescriptionT], EntityT],
    descriptions: Iterable[DescriptionT],
) -> list[EntityT]:
    """Entities of every battery, for the descriptions its model supports."""
    descriptions = tuple(descriptions)
    return [
        entity_class(battery, description)
        for battery in coordinator.device_coordinators.values()
        for description in descriptions
        if device_supports(battery.device_model, description.capability)
    ]


def system_entities[EntityT: MarstekSystemEntity, DescriptionT: MarstekEntityDescription](
    coordinator: MarstekSystemCoordinator,
    entity_class: Callable[[MarstekSystemCoordinator, DescriptionT], EntityT],
    descriptions: Iterable[DescriptionT],
) -> list[EntityT]:
    """System entities (multi-battery entries only) supported by a battery."""
    if not coordinator.has_system_device:
        return []
    return [
        entity_class(coordinator, description)
        for description in descriptions
        if not description.capability or coordinator.any_device_supports(description.capability)
    ]
