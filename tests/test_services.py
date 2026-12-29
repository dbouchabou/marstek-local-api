"""Services: targets, reload, silent battery, repair issues of former batteries."""
import asyncio

import pytest
from homeassistant import config_entries
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, issue_registry as ir

from custom_components.marstek_local_api import services as svc
from custom_components.marstek_local_api.const import DOMAIN
from fakes import FakeApi, FakeClient, device_id_of, make, setup_entry

THREE = {"devices": [
    {"host": f"192.0.2.{i}", "port": 30000, "ble_mac": f"bc2a3300000{i}",
     "device": "VenusE 3.0", "firmware": 151}
    for i in (1, 2, 3)
]}
PASSIVE = {"power": -2500, "duration": 1800}


async def _passive(hass, device_id):
    await hass.services.async_call(
        DOMAIN, "set_passive_mode", {"device_id": device_id, **PASSIVE}, blocking=True
    )


# ---- reload -----------------------------------------------------------------

async def test_command_during_a_reload_gets_a_clear_message(full_hass, monkeypatch):
    hass = full_hass
    entry = await setup_entry(hass, THREE)
    device_id = device_id_of(hass, "bc2a33000001")
    opening, gate = asyncio.Event(), asyncio.Event()

    async def slow_connect(self):
        opening.set()
        await gate.wait()

    monkeypatch.setattr(FakeClient, "connect", slow_connect)
    reload = hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
    await opening.wait()
    with pytest.raises(HomeAssistantError, match="reloading or not loaded"):
        await _passive(hass, device_id)
    with pytest.raises(HomeAssistantError, match="reloading or not loaded"):
        await hass.services.async_call(
            DOMAIN, "request_data_sync", {"entry_id": entry.entry_id}, blocking=True
        )
    gate.set()
    await reload
    await _passive(hass, device_id)
    assert FakeClient.instances[-3].set_calls[-1]["mode"] == "Passive"


async def test_services_registered_when_no_entry_loads(full_hass):
    FakeClient.no_socket = {device["host"] for device in THREE["devices"]}
    await setup_entry(full_hass, THREE, state=config_entries.ConfigEntryState.SETUP_RETRY)
    assert set(full_hass.services.async_services_for_domain(DOMAIN)) == {
        "request_data_sync", "set_manual_schedule", "set_manual_schedules",
        "clear_manual_schedules", "set_passive_mode",
    }


# ---- targets ----------------------------------------------------------------

async def test_wrong_targets_refused(full_hass):
    hass = full_hass
    await setup_entry(hass, THREE)
    other = config_entries.ConfigEntry(
        version=1, minor_version=1, domain="demo", title="x", data={}, options={}, source="user",
        unique_id="x", discovery_keys={}, subentries_data=None,
    )
    hass.config_entries._entries[other.entry_id] = other
    foreign = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("demo", "1")}
    )
    system = device_id_of(hass, "system_bc2a33000001_bc2a33000002_bc2a33000003")
    for device_id, message in (
        (foreign.id, "not a Marstek device"),
        ("nope", "Unknown device_id"),
        (system, "aggregate system"),
    ):
        with pytest.raises(HomeAssistantError, match=message):
            await _passive(hass, device_id)
    for entry_id in ("nope", other.entry_id):
        with pytest.raises(HomeAssistantError, match="Unknown Marstek entry_id"):
            await hass.services.async_call(
                DOMAIN, "request_data_sync", {"entry_id": entry_id}, blocking=True
            )
    assert not any(api.set_calls for api in FakeClient.instances)


# ---- several slots ----------------------------------------------------------

async def test_refused_slot_does_not_stop_the_others(hass):
    class Api(FakeApi):
        async def set_es_mode(self, config):
            self.set_result = config["manual_cfg"]["time_num"] != 1
            return await super().set_es_mode(config)

    api = Api()
    slots = [svc._manual_config(slot, "00:00", "00:00", 0, 0, 0) for slot in range(10)]
    with pytest.raises(HomeAssistantError, match=r"slots: \[1\]"):
        await svc._async_write_slots(make(hass, api), slots, "clear schedules for")
    assert len(api.set_calls) == 10


# ---- repair issues ----------------------------------------------------------

async def _reload(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_identity_issue_forgotten_with_its_battery(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, THREE)
    for i in (1, 2):
        FakeClient.answers[f"192.0.2.{i}"]["ble_mac"] = f"bc2a330000f{i}"
    await _reload(hass, entry)

    def issues():
        return {issue_id for domain, issue_id in ir.async_get(hass).issues if domain == DOMAIN}

    both = {"identity_bc2a33000001", "identity_bc2a33000002"}
    assert issues() == both
    ir.async_ignore_issue(hass, DOMAIN, "identity_bc2a33000002", True)
    # A replaced battery stays commanded: a warning, never a refusal.
    await _passive(hass, device_id_of(hass, "bc2a33000002"))
    await _reload(hass, entry)
    ignored = ir.async_get(hass).async_get_issue(DOMAIN, "identity_bc2a33000002")
    assert issues() == both and ignored.dismissed_version  # a reload keeps the user's choice
    hass.config_entries.async_update_entry(entry, data={"devices": THREE["devices"][1:]})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issues() == {"identity_bc2a33000002"}
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert issues() == set()
