"""Mode changes: one path (async_set_mode), cache never overwritten, publication."""
import asyncio

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.marstek_local_api import button as btn
from custom_components.marstek_local_api import services as svc
from custom_components.marstek_local_api.const import DOMAIN
from fakes import FakeApi, make, make_system, run

PASSIVE = {"mode": "Passive", "passive_cfg": {"power": -1500, "cd_time": 600}}


def _multi(hass, api, mac="aa"):
    device = make(hass, api, mac)
    return make_system(hass, device), device


@pytest.mark.parametrize("firmware", [148, 151])
async def test_mode_command_during_poll_is_not_overwritten(hass, firmware):
    api = FakeApi(device={"device": "VenusE 3.0", "ver": firmware, "ble_mac": "aa"})
    c = make(hass, api, firmware=firmware)
    await run(c)
    c.force_full_poll()  # burst reading the battery, then the mode
    gate = api.gates["bat"] = asyncio.Event()
    poll = asyncio.create_task(run(c))
    await asyncio.sleep(0)
    assert api.calls[-1] == "bat"  # poll waits for the battery
    await c.async_set_mode(PASSIVE, read_back=False)
    gate.set()
    data = await poll
    assert data["mode"]["mode"] == "Passive"
    assert data["mode"]["passive_cfg"] == {"power": -1500, "cd_time": 600}
    assert c.data["mode"]["mode"] == "Passive"


async def test_poll_mode_does_not_restore_old_measurements(hass):
    api = FakeApi()
    c = make(hass, api)
    await run(c)
    gate = api.gates["mode"] = asyncio.Event()
    read_back = asyncio.create_task(c.async_poll_mode())
    await asyncio.sleep(0)
    c._store_category("es", {**c.data["es"], "ongrid_power": 999})
    gate.set()
    await read_back
    assert c.data["es"]["ongrid_power"] == 999


async def test_single_device_publication(hass):
    c = make(hass, FakeApi())
    await run(c)
    notified = []
    c.async_add_listener(lambda: notified.append(c.data["mode"]["mode"]))
    await c.async_set_mode(PASSIVE, read_back=False)
    assert notified == ["Passive"]
    c._unschedule_refresh()


async def test_publication_reaches_battery_and_system(hass):
    api = FakeApi()
    multi, device = _multi(hass, api)
    await run(device)
    notified = []
    device.async_add_listener(lambda: notified.append(("battery", device.data["mode"]["mode"])))
    multi.async_add_listener(
        lambda: notified.append(("system", multi.data["devices"]["aa"]["mode"]["mode"]))
    )
    api.values["mode"] = {"mode": "Passive"}
    await device.async_set_mode(PASSIVE)
    await hass.async_block_till_done()  # background read-back
    # Local state published, then the read-back: the battery's entities;
    # the system keeps the new state without writing its unchanged values.
    assert notified == [("battery", "Passive")] * 2
    assert multi.data["devices"]["aa"]["mode"]["mode"] == "Passive"
    assert api.calls[-1] == "mode"


async def test_button_sends_one_command(hass):
    api = FakeApi()
    multi, device = _multi(hass, api)
    button = btn.MarstekModeButton(device, btn.BUTTON_TYPES[0])
    await run(device)
    await button.async_press()
    await hass.async_block_till_done()
    assert api.set_calls == [{"mode": "Auto", "auto_cfg": {"enable": 1}}]
    assert device.data["mode"]["mode"] == "Auto"
    # Refused / no answer: one command each, two distinct messages, no retry.
    api.set_calls.clear()
    api.set_result = False
    with pytest.raises(HomeAssistantError, match="refused"):
        await button.async_press()
    api.set_result = None
    with pytest.raises(HomeAssistantError, match="did not answer"):
        await button.async_press()
    assert len(api.set_calls) == 2


@pytest.fixture
async def services(hass, monkeypatch):
    """Registered services, every device_id resolving to one battery."""
    api = FakeApi()
    device = make(hass, api)
    await run(device)
    hass.data.setdefault(DOMAIN, {})
    monkeypatch.setattr(svc, "_resolve_device_coordinator", lambda _hass, _id: device)
    await svc.async_setup_services(hass)
    yield api, device
    await svc.async_unload_services(hass)


async def _call(hass, service, data):
    await hass.services.async_call(DOMAIN, service, {"device_id": "x", **data}, blocking=True)
    await hass.async_block_till_done()


async def test_passive_service_sends_one_command(hass, services):
    api, device = services
    await _call(hass, "set_passive_mode", {"power": -1500, "duration": 600})
    assert api.set_calls == [PASSIVE]
    assert api.calls[-1] == "mode"  # read back
    api.set_calls.clear()
    api.set_result = False
    with pytest.raises(HomeAssistantError, match="refused"):
        await _call(hass, "set_passive_mode", {"power": -1500, "duration": 600})
    api.set_result = None
    with pytest.raises(HomeAssistantError, match="did not answer"):
        await _call(hass, "set_passive_mode", {"power": -1500, "duration": 600})
    assert len(api.set_calls) == 2


async def test_manual_schedule_service(hass, services):
    api, device = services
    await _call(hass, "set_manual_schedule", {
        "time_num": 2, "start_time": "08:00", "end_time": "16:00",
        "days": ["mon", "tue"], "power": -2000,
    })
    assert api.set_calls == [{"mode": "Manual", "manual_cfg": {
        "time_num": 2, "start_time": "08:00", "end_time": "16:00",
        "week_set": 3, "power": -2000, "enable": 1,
    }}]
    assert device.data["mode"]["mode"] in ("Manual", "Auto")  # read back wins


async def test_multi_slot_services_read_back_once(hass, services):
    api, device = services
    api.calls.clear()
    await _call(hass, "set_manual_schedules", {"schedules": [
        {"time_num": 0, "start_time": "08:00", "end_time": "16:00", "power": -2000},
        {"time_num": 1, "start_time": "18:00", "end_time": "22:00", "power": 800},
    ]})
    assert [c["manual_cfg"]["time_num"] for c in api.set_calls] == [0, 1]
    assert api.calls == ["mode"]
    api.set_calls.clear()
    api.calls.clear()
    await _call(hass, "clear_manual_schedules", {})
    assert [c["manual_cfg"]["enable"] for c in api.set_calls] == [0] * 10
    assert api.calls == []  # Manual already read back: nothing to confirm (lot 1)
    api.set_result = False
    with pytest.raises(HomeAssistantError, match=r"slots: \[0, 1"):
        await _call(hass, "clear_manual_schedules", {})


# ---- limits per model (point 9) ---------------------------------------------

def test_capability_limits():
    from custom_components.marstek_local_api.device_capabilities import (
        max_power_w,
        schedule_slot_count,
    )
    assert max_power_w("VenusE 3.0") == 2500 and schedule_slot_count("VenusE 3.0") == 10
    assert max_power_w("VenusE mini") == 800 and schedule_slot_count("VenusE mini") == 6
    assert max_power_w("VenusA") == 1500 and max_power_w("VenusD 3.0") == 2200
    assert max_power_w("Unknown") == 2500


@pytest.mark.parametrize("power", [2501, -2600])
async def test_power_beyond_venus_e_limit_refused(hass, services, power):
    api, device = services
    with pytest.raises(HomeAssistantError, match="2500 W limit"):
        await _call(hass, "set_passive_mode", {"power": power, "duration": 60})
    with pytest.raises(HomeAssistantError, match="2500 W limit"):
        await _call(hass, "set_manual_schedule", {
            "time_num": 0, "start_time": "08:00", "end_time": "09:00", "power": power,
        })
    assert api.set_calls == []
    await _call(hass, "set_passive_mode", {"power": -2500, "duration": 60})
    assert len(api.set_calls) == 1


async def test_slot_beyond_venus_e_limit_refused(hass, services):
    api, device = services
    config = svc._manual_config(10, "08:00", "09:00", 127, 0, 1)
    with pytest.raises(HomeAssistantError, match="slots 0 to 9"):
        svc._check_limits(device, config)
    svc._check_limits(device, svc._manual_config(9, "08:00", "09:00", 127, 0, 1))


async def test_venus_e_mini_limits(hass, services):
    api, device = services
    device.device_model = "VenusE mini"
    with pytest.raises(HomeAssistantError, match="slots 0 to 5"):
        await _call(hass, "set_manual_schedules", {"schedules": [
            {"time_num": 0, "start_time": "08:00", "end_time": "16:00", "power": -800},
            {"time_num": 6, "start_time": "18:00", "end_time": "22:00", "power": 800},
        ]})
    assert api.set_calls == []  # nothing written when one schedule is invalid
    await _call(hass, "clear_manual_schedules", {})
    assert [c["manual_cfg"]["time_num"] for c in api.set_calls] == list(range(6))


async def test_late_answer_to_set_mode_reads_the_mode_back(hass):
    api = FakeApi()
    c = make(hass, api)
    await run(c)
    api.calls.clear()
    api.on_late_set_mode(PASSIVE, True)  # the client saw a late answer to ES.SetMode
    await hass.async_block_till_done(wait_background_tasks=True)
    assert api.calls == ["mode"]
    await c.async_stop()
    api.calls.clear()
    api.on_late_set_mode(PASSIVE, True)  # entry unloaded: nothing
    await hass.async_block_till_done(wait_background_tasks=True)
    assert api.calls == []


async def test_command_during_a_reload_has_its_own_message(hass):
    from custom_components.marstek_local_api.api import MarstekClientClosed

    api = FakeApi()
    c = make(hass, api)
    await run(c)
    api.set_result = MarstekClientClosed("UDP client for 192.0.2.1 is closed")
    with pytest.raises(HomeAssistantError, match="reloading or stopping") as err:
        await c.async_set_mode(PASSIVE)
    assert "did not answer" not in str(err.value)


async def test_closed_client_raises_the_closed_error():
    from custom_components.marstek_local_api.api import MarstekClientClosed, MarstekUDPClient

    client = MarstekUDPClient(None, host="192.0.2.1")
    await client.disconnect()
    with pytest.raises(MarstekClientClosed):
        await client.set_es_mode({"mode": "Auto"})
