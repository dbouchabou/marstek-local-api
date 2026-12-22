"""Shared helpers for Marstek battery entities."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .coordinator import MarstekDataUpdateCoordinator


class CategoryUseMixin:
    """Declare the data category an entity reads to its battery coordinator.

    Only entities added to Home Assistant (so not disabled ones) declare
    their category; categories nobody reads are not polled (wifi, ble).
    Subclasses set ``_category_coordinator`` and an ``entity_description``
    with a ``category`` field.
    """

    _category_coordinator: MarstekDataUpdateCoordinator

    async def async_added_to_hass(self) -> None:
        """Register the category of this entity."""
        await super().async_added_to_hass()
        if category := self.entity_description.category:
            self._category_coordinator.register_category_use(category)

    async def async_will_remove_from_hass(self) -> None:
        """Unregister the category of this entity."""
        if category := self.entity_description.category:
            self._category_coordinator.unregister_category_use(category)
        await super().async_will_remove_from_hass()
