"""Polling schedule: failed reads retried, force_full_poll, on-demand categories."""
import asyncio

from custom_components.marstek_local_api import binary_sensor as bs
from custom_components.marstek_local_api import sensor as se
from fakes import FakeApi, make, run


def _age(c, seconds, *categories):
    """Pretend the given categories (default: all) were read seconds earlier."""
    for stamps in (c.category_last_updated, c.category_last_read):
        for category in categories or list(stamps):
            if category in stamps:
                stamps[category] -= seconds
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
    c.category_last_read.pop("ble")
    api.calls.clear()
    await run(c)
    assert "ble" not in api.calls


async def test_entities_declare_their_category(hass):
    device = make(hass, FakeApi())
    wifi = next(d for d in se.SENSOR_TYPES if d.key == "wifi_rssi")
    ble = next(d for d in bs.BINARY_SENSOR_TYPES if d.key == "bluetooth_connected")
    entities = [se.MarstekSensor(device, wifi), bs.MarstekBinarySensor(device, ble)]
    for entity in entities:
        await entity.async_added_to_hass()
    assert device.is_category_used("wifi") and device.is_category_used("ble")
    for entity in entities:
        await entity.async_will_remove_from_hass()
    assert not device.is_category_used("wifi") and not device.is_category_used("ble")


PASSIVE = {"mode": "Passive", "passive_cfg": {"power": -1500, "cd_time": 600}}


async def test_frequent_commands_do_not_postpone_mode_poll(hass):
    """A Passive command every minute: ES.GetMode still read every ~10 min."""
    api = FakeApi(mode={"mode": "Auto"})
    c = make(hass, api)
    await run(c)
    api.values["mode"] = {"mode": "Passive"}
    await c.async_set_mode(PASSIVE)
    await hass.async_block_till_done()  # read-back: the mode changed
    api.calls.clear()
    mode_polls = []
    for minute in range(1, 11):
        _age(c, 60)
        await c.async_set_mode(PASSIVE)  # same mode: no read-back
        await hass.async_block_till_done()
        if minute % 2 == 0:  # one poll every 120 s
            await run(c)
            if "mode" in api.calls:
                mode_polls.append(minute)
            api.calls.clear()
    # Read at 9 min after the read-back (540 s threshold), not postponed by
    # the local state written after each accepted command.
    assert mode_polls == [10]
    assert len(api.set_calls) == 11
    # The local state still counts as fresh for display.
    assert c.is_category_fresh("mode") and c.data["mode"]["mode"] == "Passive"


async def test_read_back_only_when_mode_changes(hass):
    api = FakeApi(mode={"mode": "Auto"})
    c = make(hass, api)
    await run(c)
    api.calls.clear()
    await c.async_set_mode({"mode": "Auto", "auto_cfg": {"enable": 1}})
    await hass.async_block_till_done()
    assert api.calls == []  # already read in Auto: nothing to confirm
    api.values["mode"] = {"mode": "Passive"}
    await c.async_set_mode(PASSIVE)
    await hass.async_block_till_done()
    assert api.calls == ["mode"]
    api.calls.clear()
    await c.async_set_mode(PASSIVE)
    await hass.async_block_till_done()
    assert api.calls == []


async def test_sync_requested_during_a_poll_applies_to_the_next(hass):
    api = FakeApi()
    c = make(hass, api)
    await run(c)
    _age(c, 120)
    gate = api.gates["es"] = asyncio.Event()
    poll = asyncio.create_task(run(c))
    await asyncio.sleep(0)
    c.force_full_poll()  # e.g. request_data_sync while the poll waits
    gate.set()
    await poll
    api.calls.clear()
    _age(c, 120)
    await run(c)
    assert api.calls == ["es", "bat", "em", "mode", "device"]


async def test_sync_during_a_poll_completes_that_poll(hass):
    """request_data_sync while a poll waits: the rest of it reads everything,
    and the next poll is full too."""
    api = FakeApi()
    c = make(hass, api)
    await run(c)
    _age(c, 120)
    api.calls.clear()
    gate = api.gates["es"] = asyncio.Event()
    poll = asyncio.create_task(c.async_poll())
    await asyncio.sleep(0)
    c.force_full_poll()  # request_data_sync during the poll
    gate.set()
    await poll
    full = ["es", "bat", "em", "mode", "device"]
    assert api.calls == full  # em, mode, device read in the running poll
    api.calls.clear()
    _age(c, 120)
    await run(c)
    assert api.calls == full


async def test_refresh_skipped_during_a_poll_publishes_nothing(hass):
    api = FakeApi()
    c = make(hass, api)
    await run(c)
    published = []
    c.set_publisher(lambda: published.append(1))
    gate = api.gates["es"] = asyncio.Event()
    poll = asyncio.create_task(c.async_poll())
    await asyncio.sleep(0)
    await c._async_update_data()  # update_entity during the poll: skipped
    assert published == []
    gate.set()
    await poll


async def test_async_sync_during_a_poll(hass):
    """request_data_sync path while a poll waits: that poll ends with every
    category, then a full poll follows at once (no waiting for the clock)."""
    api = FakeApi()
    c = make(hass, api)
    await run(c)
    _age(c, 120)
    api.calls.clear()
    gate = api.gates["es"] = asyncio.Event()
    poll = asyncio.create_task(c.async_poll())
    await asyncio.sleep(0)
    sync = asyncio.create_task(c.async_sync())
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(poll, sync)
    assert api.calls == ["es", "bat", "em", "mode", "device"] * 2
