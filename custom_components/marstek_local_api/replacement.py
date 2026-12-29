"""Replacement of a battery: the new one takes the identity of the old one.

Entities (unique_id), devices (identifiers), config entry and saved counters
are moved from the former battery key to the new one. entity_id, device_id
and everything set by the user are untouched: an external controller, the
automations and the history go on with the new battery.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
import logging
from typing import Any

from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)

from .const import CONF_DEVICES, DOMAIN
from .coordinator import (
    counters_store,
    entry_batteries,
    identity_issue_id,
    system_identifier,
    system_unique_id,
)
from .ha_compat import device_by_identifier

_LOGGER = logging.getLogger(__name__)


class ReplacementError(HomeAssistantError):
    """Replacement refused, nothing changed. ``key``: error of the options form."""

    def __init__(self, key: str, detail: str) -> None:
        """Keep the translation key of the form."""
        super().__init__(detail)
        self.key = key


def _identities(data: Mapping[str, Any]) -> list[tuple[str | None, str]]:
    """Device identifier and unique_id prefix of each battery, then of the system."""
    batteries = entry_batteries(data)
    identities = [(battery.key, f"{battery.key}_") for battery in batteries]
    if CONF_DEVICES in data:
        identities.append((system_identifier(batteries), f"{system_unique_id(batteries)}_"))
    return identities


@callback
def _plan(
    hass: HomeAssistant, entry: ConfigEntry, data: Mapping[str, Any], unique_id: str | None
) -> tuple[dict[str, set[tuple[str, str]]], dict[str, str]]:
    """New identifiers by device_id and new unique_id by entity_id.

    Changes nothing; raises ReplacementError if one of them is already used.
    Entities are found by their device: the unique_id of the system ones may
    start with the key of a battery too.
    """
    other = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id)
    if other not in (None, entry) and other.source != SOURCE_IGNORE:
        raise ReplacementError("already_registered", f"unique_id {unique_id} used by {other.title}")

    devices, entities = dr.async_get(hass), er.async_get(hass)
    identifiers: dict[str, set[tuple[str, str]]] = {}
    unique_ids: dict[str, str] = {}
    for (former, former_prefix), (new, new_prefix) in zip(
        _identities(entry.data), _identities(data), strict=True
    ):
        if former == new:
            continue
        if used := device_by_identifier(devices, new, entry.entry_id):
            raise ReplacementError("already_registered", f"{new} is already device {used.id}")
        device = device_by_identifier(devices, former, entry.entry_id)
        if device is None:
            continue
        identifiers[device.id] = device.identifiers - {(DOMAIN, former)} | {(DOMAIN, new)}
        for entity in er.async_entries_for_device(
            entities, device.id, include_disabled_entities=True
        ):
            if entity.config_entry_id != entry.entry_id or (
                not entity.unique_id.startswith(former_prefix)
            ):
                continue
            moved = new_prefix + entity.unique_id.removeprefix(former_prefix)
            if used_by := entities.async_get_entity_id(entity.domain, DOMAIN, moved):
                raise ReplacementError("already_registered", f"{moved} is already {used_by}")
            unique_ids[entity.entity_id] = moved
    return identifiers, unique_ids


def _without_counters(stored: Mapping[str, Any], keys: Collection[str | None]) -> dict[str, Any]:
    """Saved counters without the last values of these batteries, totals kept.

    A battery without last value starts from its own counters and adds
    nothing to the system totals (SystemCounters.update).
    """
    def others(by_battery: Mapping[str, Any] | None) -> dict[str, Any]:
        return {key: value for key, value in (by_battery or {}).items() if key not in keys}

    system = stored.get("system") or {}
    last = {field: others(values) for field, values in (system.get("last") or {}).items()}
    return {"system": {**system, "last": last}, "devices": others(stored.get("devices"))}


async def async_replace_battery(
    hass: HomeAssistant, entry: ConfigEntry, data: Mapping[str, Any], unique_id: str | None
) -> None:
    """Store ``data`` (same batteries, one of them replaced) and move the identities.

    All or nothing: every conflict is found before the entry is unloaded.
    The setup lock keeps it unloaded during the migration; then one reload.
    """
    _plan(hass, entry, data, unique_id)
    async with entry.setup_lock:
        # The unload also writes the counters, cancelling a pending delayed save.
        if not await entry.async_unload(hass):
            raise ReplacementError("unload_failed", f"{entry.title} could not be unloaded")
        try:
            await _async_migrate(hass, entry, data, unique_id)
        finally:
            hass.config_entries.async_schedule_reload(entry.entry_id)


async def _async_migrate(
    hass: HomeAssistant, entry: ConfigEntry, data: Mapping[str, Any], unique_id: str | None
) -> None:
    """Migrate an unloaded entry."""
    changed = [
        (former.key, new.key)
        for former, new in zip(entry_batteries(entry.data), entry_batteries(data), strict=True)
        if former.key != new.key
    ]
    store = counters_store(hass, entry.entry_id)
    stored = await store.async_load()
    ignored = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id)
    if ignored not in (None, entry):
        # Discovery card of the new battery ignored by the user: replaced by
        # this entry, as Home Assistant does when the battery is added.
        await hass.config_entries.async_remove(ignored.entry_id)

    # No await from here to async_update_entry: nothing can come in between.
    identifiers, unique_ids = _plan(hass, entry, data, unique_id)
    devices, entities = dr.async_get(hass), er.async_get(hass)
    for device_id, new_identifiers in identifiers.items():
        devices.async_update_device(device_id, new_identifiers=new_identifiers)
    for entity_id, new_unique_id in unique_ids.items():
        entities.async_update_entity(entity_id, new_unique_id=new_unique_id)
    hass.config_entries.async_update_entry(entry, data=data, unique_id=unique_id)

    for former, new in changed:
        ir.async_delete_issue(hass, DOMAIN, identity_issue_id(former))
        _LOGGER.info(
            "Battery %s replaced by %s: %d entities kept", former, new, len(unique_ids)
        )
    if stored:
        # The new key too: it may have been in this system before.
        await store.async_save(_without_counters(stored, {key for keys in changed for key in keys}))
