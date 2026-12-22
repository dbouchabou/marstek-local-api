"""Lot 2, function C: ES.GetMode read at every poll from firmware 150 on."""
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


@pytest.mark.parametrize("firmware", [150, 151])
async def test_mode_read_at_every_poll(hass, firmware):
    api, c = _battery(hass, firmware)
    await run(c)
    assert c.mode_every_cycle
    assert await _cycles(c, api, 5) == [True] * 5
    assert "bat" in api.calls  # Bat.GetStatus still read every poll


async def test_mode_in_medium_tier_on_firmware_148(hass):
    api, c = _battery(hass, 148)
    await run(c)
    assert not c.mode_every_cycle
    # Every 5th poll (540 s threshold for a 600 s tier), as in lot 1.
    assert await _cycles(c, api, 5) == [False, False, False, False, True]


async def test_poll_mode_option_still_disables_the_mode(hass):
    api, c = _battery(hass, 151, {"poll_mode": False})
    await run(c)
    assert not c.mode_every_cycle
    assert "mode" not in api.calls
    assert await _cycles(c, api, 10) == [False] * 10


async def test_firmware_update_148_to_151_switches_without_restart(hass):
    api, c = _battery(hass, 148)
    await run(c)
    api.values["device"] = {**api.values["device"], "ver": 151}
    age(c, 1200, "device")  # Marstek.GetDevice due (slow tier)
    api.calls.clear()
    await run(c)
    assert "device" in api.calls and c.firmware_version == 151
    assert c.mode_every_cycle
    assert await _cycles(c, api, 2) == [True, True]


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
    # S.I.M.B.A commands Passive: seen at the next poll, attributed to it.
    api.values["mode"] = {"mode": "Passive"}
    await battery.async_set_mode(PASSIVE)
    await hass.async_block_till_done(wait_background_tasks=True)
    await clock.advance(120)
    await hass.async_block_till_done()
    assert [(e.data["to_mode"], e.data["commanded"]) for e in events] == [("Passive", True)]
    # The battery goes back to Auto by itself (app, firmware): next poll.
    api.values["mode"] = {"mode": "Auto"}
    await clock.advance(120)
    await hass.async_block_till_done()
    assert [(e.data["to_mode"], e.data["commanded"], e.data["passive_expired"])
            for e in events[1:]] == [("Auto", False, False)]
    assert "Mode change not commanded by Home Assistant" in caplog.text
    await clock.advance(120)  # still Auto: no new event
    await hass.async_block_till_done()
    assert len(events) == 2


@pytest.mark.parametrize(
    ("elapsed", "read_back"),
    [(110, False), (30, True)],  # next poll in 10 s / in 90 s
)
async def test_read_back_only_when_next_poll_is_far(hass, clock, elapsed, read_back):
    api, c = _battery(hass, 151)
    make_system(hass, c)
    c.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    await clock.advance(elapsed)
    api.calls.clear()
    api.values["mode"] = {"mode": "Passive"}
    await c.async_set_mode(PASSIVE)
    await hass.async_block_till_done()
    assert ("mode" in api.calls) is read_back
    await c.async_stop()


async def test_read_back_kept_on_firmware_148_whatever_the_next_poll(hass, clock):
    api, c = _battery(hass, 148)
    make_system(hass, c)
    c.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    await clock.advance(110)  # next poll in 10 s, but it may not read the mode
    api.calls.clear()
    api.values["mode"] = {"mode": "Passive"}
    await c.async_set_mode(PASSIVE)
    await hass.async_block_till_done()
    assert api.calls == ["mode"]
    assert c.seconds_to_next_poll() == 10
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
    await clock.advance(90)  # the poll reads the same mode again
    await hass.async_block_till_done()
    assert "mode" in api.calls
    assert [e.data["to_mode"] for e in events] == ["Passive"]
    await c.async_stop()


@pytest.mark.parametrize("now_argument", [True, False])
async def test_read_back_after_several_due_times(hass, clock, now_argument):
    """The next due time follows the clock at every due time, whatever it passes."""
    clock.now_argument = now_argument
    api, c = _battery(hass, 151)
    make_system(hass, c)
    c.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    await clock.advance(240 + 30)  # two due times, then 30 s
    assert c.seconds_to_next_poll() == 90
    api.calls.clear()
    api.values["mode"] = {"mode": "Passive"}
    await c.async_set_mode(PASSIVE)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "mode" in api.calls  # next poll in 90 s: read back now
    await c.async_stop()


async def test_command_seen_late_after_an_abandoned_poll_is_still_commanded(hass, clock, caplog):
    """Auto pressed 10 s before a poll (no read-back), that poll abandoned (ES
    silent), the next one reads Auto 130 s after the command: commanded."""
    caplog.set_level(logging.INFO)
    api, c = _battery(hass, 151, mode={"mode": "Passive"})
    make_system(hass, c)
    c.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    events = []
    hass.bus.async_listen(EVENT_MODE_CHANGED, events.append)
    await clock.advance(110)
    await c.async_set_mode({"mode": "Auto", "auto_cfg": {"enable": 1}})  # next poll in 10 s
    api.values["es"] = None
    await clock.advance(10)  # poll abandoned: ES.GetStatus silent
    api.values["es"] = dict(fakes.ES)
    await clock.advance(120)  # reads Auto, 130 s after the command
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
