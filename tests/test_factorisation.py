"""Lot 2, function E: one code path for one battery or several."""
import asyncio
import json

import pytest
from homeassistant import config_entries
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.marstek_local_api import coordinator as co
from custom_components.marstek_local_api.const import DOMAIN
from custom_components.marstek_local_api.diagnostics import async_get_config_entry_diagnostics
import fakes
from fakes import FakeClient, device_id_of, setup_entry

SINGLE = {"host": "192.0.2.10", "port": 30000, "wifi_mac": "60cf84000010",
          "ble_mac": "bc2a33000010", "device": "VenusE 3.0", "firmware": 151}
THREE = {"devices": [
    {"host": f"192.0.2.{i}", "port": 30000, "wifi_mac": f"60cf8400000{i}",
     "ble_mac": f"bc2a3300000{i}", "device": "VenusE 3.0", "firmware": 151}
    for i in (1, 2, 3)
]}


def _entity_id(hass, platform, unique_id):
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)


def _device_id(hass, identifier):
    return device_id_of(hass, identifier)


async def test_one_battery_entry_is_a_list_of_one(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, SINGLE)
    coordinator = entry.runtime_data.coordinator
    assert type(coordinator) is co.MarstekSystemCoordinator
    assert list(coordinator.device_coordinators) == ["bc2a33000010"]
    assert not coordinator.has_system_device
    assert hass.data[DOMAIN] == {entry.entry_id: entry}
    # No system device nor aggregate entity for one battery.
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert [d.name for d in devices] == ["Marstek VenusE 3.0"]
    assert not [
        e for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if "system" in e.unique_id
    ]
    # Button and service go through the same battery coordinator.
    api = FakeClient.instances[0]
    await hass.services.async_call(
        "button", "press",
        {"entity_id": _entity_id(hass, "button", "bc2a33000010_manual_mode_button")},
        blocking=True,
    )
    await hass.services.async_call(
        DOMAIN, "set_passive_mode",
        {"device_id": _device_id(hass, "bc2a33000010"), "power": 500, "duration": 60},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert [c["mode"] for c in api.set_calls] == ["Manual", "Passive"]
    assert hass.states.get(_entity_id(hass, "sensor", "bc2a33000010_operating_mode")).state == "Passive"

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert api.disconnected
    assert not hass.data[DOMAIN]
    assert not hass.services.has_service(DOMAIN, "set_passive_mode")


async def test_battery_publication_only_refreshes_its_entities(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, THREE)
    soc = {i: _entity_id(hass, "sensor", f"bc2a3300000{i}_battery_soc") for i in (1, 2, 3)}
    system = _entity_id(hass, "sensor", "bc2a33000001_bc2a33000002_bc2a33000003_system_average_soc")
    before = {i: hass.states.get(soc[i]).last_reported for i in soc}
    system_before = hass.states.get(system).last_reported
    await hass.services.async_call(
        "button", "press",
        {"entity_id": _entity_id(hass, "button", "bc2a33000002_auto_mode_button")},
        blocking=True,
    )
    await hass.async_block_till_done()
    after = {i: hass.states.get(soc[i]).last_reported for i in soc}
    assert after[2] > before[2]  # the battery that published
    assert after[1] == before[1] and after[3] == before[3]  # untouched
    # Same system values after a mode command: no state written.
    assert hass.states.get(system).last_reported == system_before
    # Every battery entity listens to its own battery coordinator.
    for battery in entry.runtime_data.coordinator.device_coordinators.values():
        assert battery._listeners
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_system_device_refused_by_services(full_hass):
    hass = full_hass
    await setup_entry(hass, THREE)
    with pytest.raises(HomeAssistantError, match="aggregate system"):
        await hass.services.async_call(
            DOMAIN, "set_passive_mode",
            {"device_id": _device_id(hass, "system_bc2a33000001_bc2a33000002_bc2a33000003"),
             "power": 500, "duration": 60},
            blocking=True,
        )
    assert all(api.set_calls == [] for api in FakeClient.instances)


@pytest.mark.parametrize("data", [SINGLE, THREE], ids=["one", "three"])
async def test_request_sync_polls_every_category(full_hass, data):
    hass = full_hass
    await setup_entry(hass, data)
    for api in FakeClient.instances:
        api.calls.clear()
    await hass.services.async_call(DOMAIN, "request_data_sync", {}, blocking=True)
    await hass.async_block_till_done()
    for api in FakeClient.instances:
        assert api.calls == ["es", "bat", "em", "mode", "device", "wifi"]


async def test_diagnostics_masked(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, THREE)
    for api in FakeClient.instances:
        api.values["device"] = {**api.values["device"], "ip": api.host, "wifi_name": "Maison"}
        api.values["wifi"] = {"rssi": -50, "ssid": "Maison", "sta_ip": api.host,
                              "sta_gate": "192.0.2.254", "sta_dns": "192.0.2.253",
                              "sta_mask": "255.255.255.0"}
    await hass.services.async_call(DOMAIN, "request_data_sync", {}, blocking=True)
    await hass.async_block_till_done()
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    dump = json.dumps(diagnostics, default=str)
    for secret in ("bc2a3300000", "60cf8400000", "192.0.2.", "Maison", "VenusE 3.0 000"):
        assert secret not in dump, secret
    assert diagnostics["entry"]["device_count"] == 3
    battery = diagnostics["devices"][0]
    # Real statistics were recorded (the answer's "src" names the MAC).
    stats = battery["command_compatibility"]["ES.GetStatus"]
    assert stats["total_success"] >= 2 and stats["last_success_payload"]["bat_soc"] == 26
    assert battery["device_name"] == "**REDACTED**"
    assert battery["sensor_data"]["wifi"]["ssid"] == "**REDACTED**"
    assert battery["sensor_data"]["wifi"]["rssi"] == -50
    assert battery["circuit_breaker"] == {
        "state": "closed", "available": True, "consecutive_failures": 0,
        "failures_before_unavailable": 3,
    }
    assert set(battery["seconds_since_last_read"]) >= {"device", "es", "battery", "mode", "wifi"}
    assert battery["target_interval"] == 120
    assert "measured_interval" in battery
    assert diagnostics["system"]["aggregates"]["fresh_devices"] == 3


async def _update_entity(hass, entity_id):
    """homeassistant.update_entity, failing instead of hanging."""
    await asyncio.wait_for(
        hass.services.async_call(
            "homeassistant", "update_entity", {"entity_id": entity_id}, blocking=True
        ),
        timeout=2,
    )


async def test_update_entity_respects_breaker(full_hass):
    hass = full_hass
    await setup_entry(hass, THREE)
    api = FakeClient.instances[0]
    api.is_available = False  # breaker open
    api.calls.clear()
    await _update_entity(hass, _entity_id(hass, "sensor", "bc2a33000001_battery_soc"))
    assert api.calls == []


async def test_update_entity_recomputes_system(full_hass):
    hass = full_hass
    await setup_entry(hass, THREE)
    total = _entity_id(hass, "sensor", "bc2a33000001_bc2a33000002_bc2a33000003_system_total_grid_power")
    assert hass.states.get(total).state == "936.0"  # 3 x 312 W
    FakeClient.instances[0].values["es"]["ongrid_power"] = 1000
    await _update_entity(hass, _entity_id(hass, "sensor", "bc2a33000001_battery_soc"))
    assert hass.states.get(total).state == "1624.0"
    assert hass.states.get(_entity_id(hass, "sensor", "bc2a33000001_grid_power")).state == "1000.0"


async def test_no_overlapping_polls_of_one_battery(full_hass, clock):
    hass = full_hass
    await setup_entry(hass, THREE)
    await clock.advance(360)  # first Bat.GetStatus of every battery
    api = FakeClient.instances[0]
    api.calls.clear()
    gate = api.gates["es"] = asyncio.Event()
    await clock.advance(120)  # due time: the poll waits for ES.GetStatus
    assert api.calls == ["es"]
    # A refresh of the same battery during that poll is not started.
    await _update_entity(hass, _entity_id(hass, "sensor", "bc2a33000001_battery_soc"))
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert api.calls.count("es") == 1


async def test_failed_start_leaves_nothing_behind(full_hass, monkeypatch):
    hass = full_hass

    def fail(self):
        raise RuntimeError("start failed")

    monkeypatch.setattr(co.MarstekSystemCoordinator, "async_start", fail)
    await setup_entry(hass, THREE, state=config_entries.ConfigEntryState.SETUP_ERROR)
    assert FakeClient.instances and all(api.disconnected for api in FakeClient.instances)
    assert not hass.data.get(DOMAIN)
    assert not hass.services.has_service(DOMAIN, "set_passive_mode")


async def test_failed_platform_setup_leaves_nothing_behind(full_hass, monkeypatch):
    hass = full_hass

    async def fail(entry, platforms):
        raise RuntimeError("platform setup failed")

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", fail)
    await setup_entry(hass, SINGLE, state=config_entries.ConfigEntryState.SETUP_ERROR)
    assert all(api.disconnected for api in FakeClient.instances)
    assert not hass.data.get(DOMAIN)
    assert not hass.services.has_service(DOMAIN, "set_passive_mode")


async def test_one_battery_counters_survive_a_restart(full_hass, monkeypatch):
    """Energy counters of a one-battery entry never go back after a restart."""
    hass = full_hass
    monkeypatch.setattr(co, "STORAGE_SAVE_DELAY", 0)
    entry = await setup_entry(hass, SINGLE)
    total = _entity_id(hass, "sensor", "bc2a33000010_total_grid_import")
    assert hass.states.get(total).state == "2.0"
    await asyncio.sleep(0.1)  # counters saved (no delay here)
    await hass.async_block_till_done()
    # After the restart the battery sends a glitched counter (0 Wh).
    monkeypatch.setattr(fakes, "ES", {**fakes.ES, "total_grid_input_energy": 0})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert FakeClient.instances[-1].values["es"]["total_grid_input_energy"] == 0
    assert hass.states.get(total).state == "2.0"


async def test_new_firmware_stored_in_the_device_registry(full_hass, caplog):
    """Registry lookup by identifier of the entry (2026.12 API, 2026.2 fallback),
    and no deprecated device registry call (removed in 2027)."""
    hass = full_hass
    entry = await setup_entry(hass, SINGLE)
    battery = entry.runtime_data.coordinator.device_coordinators["bc2a33000010"]
    battery._update_device_version({"device": "VenusE 3.0", "ver": 152})
    device = dr.async_get(hass).async_get(device_id_of(hass, "bc2a33000010"))
    assert device.sw_version == "152"
    assert entry.data["firmware"] == 152
    await hass.services.async_call(  # services resolve the device's entry
        DOMAIN, "request_data_sync", {"device_id": device.id}, blocking=True
    )
    assert "deprecated" not in caplog.text
