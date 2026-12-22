"""Polling schedule: failed reads retried, force_full_poll, on-demand categories."""
from custom_components.marstek_local_api import binary_sensor as bs
from custom_components.marstek_local_api import coordinator as co
from custom_components.marstek_local_api import sensor as se
from fakes import FakeApi, make, run


class _Entry:
    entry_id = "e1"
    options = {}
    data = {}


def _age(c, seconds, *categories):
    """Pretend the given categories (default: all) were read seconds earlier."""
    for category in categories or list(c.category_last_updated):
        c.category_last_updated[category] -= seconds
    c._last_update_start -= seconds


async def test_failed_category_is_read_again_next_cycle(hass):
    api = FakeApi()
    api.values["em"] = None  # no answer
    c = make(hass, api)
    await run(c)
    assert api.calls == ["device", "es", "bat", "em", "mode"]
    api.calls.clear()
    api.values["em"] = {"a_power": 50}
    _age(c, 120)
    await run(c)
    # em failed: read again; mode succeeded: not due before 9 minutes.
    assert api.calls == ["es", "bat", "em"]
    api.calls.clear()
    _age(c, 120)
    await run(c)
    assert api.calls == ["es", "bat"]


async def test_device_due_after_slow_period(hass):
    api = FakeApi()
    c = make(hass, api)
    await run(c)
    api.calls.clear()
    _age(c, 1140)  # 19 min: slow threshold is 20 min - 1 min
    await run(c)
    assert api.calls == ["es", "bat", "em", "mode", "device"]


async def test_force_full_poll(hass):
    api = FakeApi()
    c = make(hass, api)
    await run(c)
    c.register_category_use("wifi")
    api.calls.clear()
    c.force_full_poll()
    await run(c)
    assert api.calls == ["es", "bat", "em", "mode", "device", "wifi"]
    api.calls.clear()
    await run(c)  # flag cleared at the end of the forced poll
    assert api.calls == ["es", "bat"]


async def test_wifi_ble_only_read_when_used(hass):
    api = FakeApi()
    c = make(hass, api)
    await run(c)
    _age(c, 1200)
    api.calls.clear()
    await run(c)
    assert "wifi" not in api.calls and "ble" not in api.calls
    c.register_category_use("ble")
    _age(c, 120)
    api.calls.clear()
    await run(c)
    assert api.calls == ["es", "bat", "ble"]  # read at once, not 20 min later
    c.unregister_category_use("ble")
    c.category_last_updated.pop("ble")
    api.calls.clear()
    await run(c)
    assert "ble" not in api.calls


async def test_entities_declare_their_category(hass):
    multi = co.MarstekMultiDeviceCoordinator(hass, [{"ble_mac": "aa"}], 120, _Entry())
    device = make(hass, FakeApi())
    multi.device_coordinators = {"aa": device}
    wifi = next(d for d in se.SENSOR_TYPES if d.key == "wifi_rssi")
    ble = next(d for d in bs.BINARY_SENSOR_TYPES if d.key == "bluetooth_connected")
    entities = [
        se.MarstekMultiDeviceSensor(multi, device, wifi, "aa", {"device": "VenusE 3.0"}),
        bs.MarstekMultiDeviceBinarySensor(multi, device, ble, "aa", {"device": "VenusE 3.0"}),
    ]
    for entity in entities:
        await entity.async_added_to_hass()
    assert device.is_category_used("wifi") and device.is_category_used("ble")
    for entity in entities:
        await entity.async_will_remove_from_hass()
    assert not device.is_category_used("wifi") and not device.is_category_used("ble")


async def test_single_device_entity_declares_category(hass):
    c = make(hass, FakeApi())

    class Entry:
        data = {"ble_mac": "aa", "device": "VenusE 3.0"}

    wifi = next(d for d in se.SENSOR_TYPES if d.key == "wifi_rssi")
    entity = se.MarstekSensor(c, wifi, Entry())
    await entity.async_added_to_hass()
    assert c.is_category_used("wifi")
    await entity.async_will_remove_from_hass()
    assert not c.is_category_used("wifi")
