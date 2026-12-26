"""Lot 3, config entry: sockets, names, removal (C7, C9, C10)."""
import pytest
from homeassistant import config_entries
from homeassistant.helpers import device_registry as dr, entity_registry as er

import custom_components.marstek_local_api as integration
from custom_components.marstek_local_api import coordinator as co
from custom_components.marstek_local_api.const import DOMAIN
from fakes import FakeClient, device_id_of, setup_entry

THREE = {"devices": [
    {"host": f"192.0.2.{i}", "port": 30000, "ble_mac": f"bc2a3300000{i}",
     "device": "VenusE 3.0", "firmware": 151}
    for i in (1, 2, 3)
]}
SYSTEM_ID = "bc2a33000001_bc2a33000002_bc2a33000003"


# ---- C7: a battery is never lost at start -----------------------------------

async def test_battery_without_socket_keeps_its_entities(full_hass, clock):
    hass = full_hass
    FakeClient.no_socket = {"192.0.2.2"}
    entry = await setup_entry(hass, THREE)
    registry = er.async_get(hass)
    assert len(entry.runtime_data.coordinator.device_coordinators) == 3
    assert registry.async_get_entity_id("sensor", DOMAIN, "bc2a33000002_battery_soc")
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{SYSTEM_ID}_system_average_soc")


async def test_not_ready_only_without_any_socket(full_hass):
    FakeClient.no_socket = {device["host"] for device in THREE["devices"]}
    await setup_entry(full_hass, THREE, state=config_entries.ConfigEntryState.SETUP_RETRY)
    assert all(api.disconnected for api in FakeClient.instances)


# ---- C9: name of a battery (see also test_config_flow.py) -------------------

def test_device_name_uses_the_given_name():
    device = {**THREE["devices"][0], "name": "Salon"}
    battery = co.entry_batteries({"devices": [device]})[0]
    assert (battery.device_name, battery.model) == ("Salon", "VenusE 3.0")


async def test_removed_entry_deletes_its_counters(full_hass, hass_storage_path):
    hass = full_hass
    entry = await setup_entry(hass, THREE)
    path = hass_storage_path(entry)
    await hass.config_entries.async_unload(entry.entry_id)
    assert path.exists()
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not path.exists()


@pytest.fixture
def hass_storage_path(tmp_path):
    return lambda entry: tmp_path / ".storage" / f"{DOMAIN}.{entry.entry_id}"


async def test_only_former_devices_can_be_deleted(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, THREE)
    registry = dr.async_get(hass)

    async def deletable(identifier):
        device = registry.async_get(device_id_of(hass, identifier))
        return await integration.async_remove_config_entry_device(hass, entry, device)

    assert not await deletable("bc2a33000003")
    assert not await deletable(f"system_{SYSTEM_ID}")
    hass.config_entries.async_update_entry(entry, data={"devices": THREE["devices"][:2]})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await deletable("bc2a33000003")
    assert await deletable(f"system_{SYSTEM_ID}")  # system of the former list
    assert not await deletable("bc2a33000001")
    assert not await deletable("system_bc2a33000001_bc2a33000002")
