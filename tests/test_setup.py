"""End-to-end setup of a multi-battery entry on a real Home Assistant core.

The UDP client is replaced by the fake API: no socket is opened.
"""
from homeassistant.const import EntityCategory
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.marstek_local_api.const import DOMAIN
from fakes import FakeClient, setup_entry

DEVICES = [
    {"host": "192.0.2.1", "port": 30000, "ble_mac": "aa0000000001", "device": "VenusE 3.0", "firmware": 151},
    {"host": "192.0.2.2", "port": 30000, "ble_mac": "aa0000000002", "device": "VenusE 3.0", "firmware": 151},
]


async def test_multi_device_entry_setup(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, {"devices": DEVICES})

    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    device = coordinator.device_coordinators["aa0000000001"]
    # Enabled entities declared their categories; wifi is used by wifi_rssi,
    # ble only by the disabled-by-default bluetooth_connected.
    assert device.is_category_used("wifi") and device.is_category_used("battery")
    assert not device.is_category_used("ble")

    registry = er.async_get(hass)
    ssid = registry.async_get_entity_id("sensor", DOMAIN, "aa0000000001_wifi_ssid")
    assert registry.async_get(ssid).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    rssi = registry.async_get_entity_id("sensor", DOMAIN, "aa0000000001_wifi_rssi")
    assert registry.async_get(rssi).entity_category is EntityCategory.DIAGNOSTIC
    assert registry.async_get_entity_id("sensor", DOMAIN, "aa0000000001_ct_parse_state") is None

    # A button press goes through the battery coordinator and the system.
    events = []
    hass.bus.async_listen(f"{DOMAIN}_mode_changed", events.append)
    api = FakeClient.instances[0]
    api.values["mode"] = {"mode": "AI"}
    button = registry.async_get_entity_id("button", DOMAIN, "aa0000000001_ai_mode_button")
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    await hass.async_block_till_done()
    assert api.set_calls == [{"mode": "AI", "ai_cfg": {"enable": 1}}]
    mode_entity = registry.async_get_entity_id("sensor", DOMAIN, "aa0000000001_operating_mode")
    assert hass.states.get(mode_entity).state == "AI"
    assert [e.data["commanded"] for e in events] == [True]

    # Services resolve the battery from the real device registry.
    device_id = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "aa0000000002")}).id
    await hass.services.async_call(
        DOMAIN, "set_passive_mode", {"device_id": device_id, "power": -1000, "duration": 300},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert FakeClient.instances[1].set_calls == [
        {"mode": "Passive", "passive_cfg": {"power": -1000, "cd_time": 300}}
    ]

    assert await hass.config_entries.async_unload(entry.entry_id)
