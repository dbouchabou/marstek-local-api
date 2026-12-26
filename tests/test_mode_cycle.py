"""Lot 3, C5: ES.GetMode in the medium tier, whatever the firmware; read-back kept."""
import asyncio
import logging

import pytest

from custom_components.marstek_local_api.const import DOMAIN, EVENT_MODE_CHANGED
import fakes
from fakes import FakeApi, FakeClient, FakeEntry, age, make, make_system, run, setup_entry

PASSIVE = {"mode": "Passive", "passive_cfg": {"power": -1500, "cd_time": 3600}}


def _battery(hass, firmware, options=None, mode=None):
    api = FakeApi(device={"device": "VenusE 3.0", "ver": firmware, "ble_mac": "aa"}, mode=mode)
    entry = FakeEntry("e1", {"devices": [{"host": api.host, "ble_mac": "aa",
                                          "device": "VenusE 3.0", "firmware": firmware}]},
                      options)
    return api, make(hass, api, entry=entry, firmware=firmware)


async def _cycles(c, api, count):
    """Mode reads over ``count`` polls 120 s apart, after the first one."""
    reads = []
    for _ in range(count):
        age(c, 120)
        api.calls.clear()
        await run(c)
        reads.append("mode" in api.calls)
    return reads


@pytest.mark.parametrize("firmware", [148, 150, 151])
async def test_mode_in_medium_tier_on_every_firmware(hass, firmware):
    api, c = _battery(hass, firmware)
    await run(c)
    # Every 5th poll (540 s threshold for a 600 s tier), as in lot 1.
    assert await _cycles(c, api, 5) == [False, False, False, False, True]


async def test_poll_mode_option_still_disables_the_mode(hass):
    api, c = _battery(hass, 151, {"poll_mode": False})
    await run(c)
    assert "mode" not in api.calls
    assert await _cycles(c, api, 10) == [False] * 10


async def test_firmware_update_148_to_151_keeps_the_mode_tier(hass):
    api, c = _battery(hass, 148)
    await run(c)
    api.values["device"] = {**api.values["device"], "ver": 151}
    age(c, 3600, "device")  # Marstek.GetDevice due (slow tier)
    api.calls.clear()
    await run(c)
    assert "device" in api.calls and c.firmware_version == 151
    assert await _cycles(c, api, 5) == [False, False, False, False, True]


async def test_spontaneous_return_to_auto_reported_at_next_poll(full_hass, clock, caplog):
    hass = full_hass
    caplog.set_level(logging.INFO)
    await setup_entry(hass, {"devices": [
        {"host": "192.0.2.1", "port": 30000, "ble_mac": "bc2a33000001",
         "device": "VenusE 3.0", "firmware": 151},
    ]})
    events = []
    hass.bus.async_listen(EVENT_MODE_CHANGED, events.append)
    api = FakeClient.instances[0]
    battery = next(iter(hass.data[DOMAIN].values())).runtime_data.coordinator \
        .device_coordinators["bc2a33000001"]
    # S.I.M.B.A commands Passive: read back at once, attributed to it.
    api.values["mode"] = {"mode": "Passive"}
    api.values["es"]["ongrid_power"] = PASSIVE["passive_cfg"]["power"]
    await battery.async_set_mode(PASSIVE)
    await hass.async_block_till_done(wait_background_tasks=True)
    await clock.advance(120)
    await hass.async_block_till_done()
    assert [(e.data["to_mode"], e.data["commanded"]) for e in events] == [("Passive", True)]
    # Back to Auto by itself, discharging instead of charging: next poll.
    api.values["mode"] = {"mode": "Auto"}
    api.values["es"]["ongrid_power"] = 312
    await clock.advance(120)
    await hass.async_block_till_done()
    assert [(e.data["to_mode"], e.data["commanded"], e.data["passive_expired"])
            for e in events[1:]] == [("Auto", False, False)]
    assert "Mode change not commanded by Home Assistant" in caplog.text
    await clock.advance(120)  # still Auto: no new event
    await hass.async_block_till_done()
    assert len(events) == 2


@pytest.mark.parametrize("firmware", [148, 151])
@pytest.mark.parametrize("elapsed", [110, 30])  # next poll in 10 s / in 90 s
async def test_read_back_whatever_the_next_poll(hass, clock, elapsed, firmware):
    api, c = _battery(hass, firmware)
    make_system(hass, c)
    c.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    await clock.advance(elapsed)
    api.calls.clear()
    api.values["mode"] = {"mode": "Passive"}
    await c.async_set_mode(PASSIVE)
    await hass.async_block_till_done()
    assert api.calls == ["mode"]
    await c.async_stop()


async def test_one_event_when_read_back_and_poll_read_the_change(hass, clock):
    api, c = _battery(hass, 151)
    make_system(hass, c)
    c.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    events = []
    hass.bus.async_listen(EVENT_MODE_CHANGED, events.append)
    await clock.advance(30)
    api.values["mode"] = {"mode": "Passive"}
    await c.async_set_mode(PASSIVE)  # read-back: next poll in 90 s
    await hass.async_block_till_done()
    api.calls.clear()
    await c.async_sync()  # reads the same mode again
    await hass.async_block_till_done()
    assert "mode" in api.calls
    assert [e.data["to_mode"] for e in events] == ["Passive"]
    await c.async_stop()


@pytest.mark.parametrize("now_argument", [True, False])
async def test_read_back_after_several_due_times(hass, clock, now_argument):
    """The clock may pass a time or None: polls and read-back work alike."""
    clock.now_argument = now_argument
    api, c = _battery(hass, 151)
    make_system(hass, c)
    c.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    await clock.advance(240 + 30)  # two due times, then 30 s
    api.calls.clear()
    api.values["mode"] = {"mode": "Passive"}
    await c.async_set_mode(PASSIVE)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert api.calls == ["mode"]
    await c.async_stop()


async def test_command_seen_late_after_an_abandoned_poll_is_still_commanded(hass, clock, caplog):
    """Auto pressed 10 s before a poll, read-back lost, that poll abandoned (ES
    silent), Auto read by a sync 130 s after the command: commanded."""
    caplog.set_level(logging.INFO)
    api, c = _battery(hass, 151, mode={"mode": "Passive"})
    make_system(hass, c)
    c.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    events = []
    hass.bus.async_listen(EVENT_MODE_CHANGED, events.append)
    await clock.advance(110)
    api.gates["mode"] = asyncio.Event()
    await c.async_set_mode({"mode": "Auto", "auto_cfg": {"enable": 1}})
    await clock.advance(0)  # the read-back waits...
    answer, api.values["mode"] = api.values["mode"], None
    api.gates.pop("mode").set()  # ...and gets no answer
    api.values["es"] = None
    await clock.advance(10)  # poll abandoned: ES.GetStatus silent
    api.values["es"] = dict(fakes.ES)
    api.values["mode"] = answer
    await clock.advance(120)
    assert events == []
    await c.async_sync()  # reads Auto, 130 s after the command
    await hass.async_block_till_done()
    assert [(e.data["to_mode"], e.data["commanded"]) for e in events] == [("Auto", True)]
    assert events[0].data["seconds_since_command"] > 120
    assert "not commanded" not in caplog.text
    await c.async_stop()


async def test_poll_mode_off_no_read_back_at_all(hass):
    api, c = _battery(hass, 151, {"poll_mode": False})
    await run(c)
    api.calls.clear()
    await c.async_set_mode(PASSIVE)  # mode differs from any read: would read back
    api.on_late_set_mode(PASSIVE, True)  # late answer to an earlier SetMode
    await hass.async_block_till_done(wait_background_tasks=True)
    assert api.calls == []
