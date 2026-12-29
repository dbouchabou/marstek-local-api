"""Lot 2, function D: availability of the battery and system entities."""
from homeassistant.helpers import entity_registry as er

from custom_components.marstek_local_api.const import DOMAIN
import fakes
from fakes import FakeClient, device_id_of, setup_entry

ONE = {"devices": [
    {"host": "192.0.2.1", "port": 30000, "ble_mac": "bc2a33000001",
     "device": "VenusE 3.0", "firmware": 151},
]}
THREE = {"devices": [
    {"host": f"192.0.2.{i}", "port": 30000, "ble_mac": f"bc2a3300000{i}",
     "device": "VenusE 3.0", "firmware": 151}
    for i in (1, 2, 3)
]}


def _state(hass, platform, unique_id):
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    return hass.states.get(entity_id)


def _silent(api, silent=True):
    api.silence(silent)


async def test_reachable_off_after_missed_polls_then_on_at_first_answer(full_hass, clock):
    hass = full_hass
    await setup_entry(hass, ONE)
    api = FakeClient.instances[0]
    reachable = ("binary_sensor", "bc2a33000001_reachable")
    assert _state(hass, *reachable).state == "on"
    _silent(api)
    await clock.advance(240)  # 2 polls missed: 240 s < 2.5 x 120 s
    assert _state(hass, *reachable).state == "on"
    await clock.advance(120)  # 360 s without answer: off, without any answer
    state = _state(hass, *reachable)
    assert state.state == "off"
    assert "seconds_since_last_message" not in state.attributes
    assert state.attributes["circuit_breaker"] == "open"  # 3 polls without answer
    _silent(api, False)
    await clock.advance(120)
    assert _state(hass, *reachable).state == "on"


async def test_battery_entities_unavailable_except_counters_and_diagnostics(full_hass, clock):
    hass = full_hass
    await setup_entry(hass, ONE)
    _silent(FakeClient.instances[0])
    await clock.advance(360)
    for platform, key in (
        ("sensor", "battery_soc"),
        ("sensor", "operating_mode"),
        ("binary_sensor", "charging_enabled"),
    ):
        assert _state(hass, platform, f"bc2a33000001_{key}").state == "unavailable", key
    # Energy counter: last valid value kept (no gap in the statistics).
    assert _state(hass, "sensor", "bc2a33000001_total_grid_import").state == "2.0"
    assert _state(hass, "sensor", "bc2a33000001_last_message_received").state == "360"
    assert _state(hass, "binary_sensor", "bc2a33000001_reachable").state == "off"


async def test_binary_sensor_unknown_when_its_category_is_stale(full_hass, clock):
    hass = full_hass
    await setup_entry(hass, ONE)
    api = FakeClient.instances[0]
    ct = ("binary_sensor", "bc2a33000001_ct_connected")
    api.values["em"] = {"ct_state": 1}
    await hass.services.async_call(DOMAIN, "request_data_sync", {}, blocking=True)
    assert _state(hass, *ct).state == "on"
    api.values["em"] = None  # EM.GetStatus no longer answered, the rest is
    await clock.advance(1560)  # 2.5 medium periods (1500 s) after the last read
    assert _state(hass, *ct).state == "unknown"
    assert _state(hass, "binary_sensor", "bc2a33000001_charging_enabled").state == "on"


async def test_services_not_blocked_by_unreachability(full_hass, clock):

    hass = full_hass
    await setup_entry(hass, ONE)
    api = FakeClient.instances[0]
    _silent(api)
    await clock.advance(360)
    device_id = device_id_of(hass, "bc2a33000001")
    await hass.services.async_call(
        DOMAIN, "set_passive_mode", {"device_id": device_id, "power": 500, "duration": 60},
        blocking=True,
    )
    assert api.set_calls == [{"mode": "Passive", "passive_cfg": {"power": 500, "cd_time": 60}}]


async def test_system_available_while_one_battery_is_reachable(full_hass, clock):
    hass = full_hass
    await setup_entry(hass, THREE)
    await clock.advance(360)  # first Bat.GetStatus of every battery
    soc = ("sensor", "bc2a33000001_bc2a33000002_bc2a33000003_system_average_soc")
    for api in FakeClient.instances:
        _silent(api)
    await clock.advance(360)
    assert _state(hass, *soc).state == "unavailable"
    # System energy counters keep their last valid value (Energy dashboard).
    total = ("sensor", "bc2a33000001_bc2a33000002_bc2a33000003_system_total_grid_import")
    assert _state(hass, *total).state == "6.0"
    _silent(FakeClient.instances[1], False)
    await clock.advance(120)
    assert _state(hass, *soc).state == "26.0"  # only the fresh battery counted


async def test_energy_never_goes_back_across_unreachability_and_restart(full_hass, clock, monkeypatch):
    hass = full_hass
    entry = await setup_entry(hass, ONE)
    total = ("sensor", "bc2a33000001_total_grid_import")
    seen = [_state(hass, *total).state]
    api = FakeClient.instances[0]
    _silent(api)
    for _ in range(4):
        await clock.advance(120)
        seen.append(_state(hass, *total).state)
    # Restart while the battery is still silent: no stale value published.
    monkeypatch.setattr(fakes, "ES", {**fakes.ES, "total_grid_input_energy": 2500})
    FakeClient.gates_at_start = {"192.0.2.1": "device"}
    assert await hass.config_entries.async_reload(entry.entry_id)
    await clock.advance(0)
    seen.append(_state(hass, *total).state)
    assert seen[-1] == "unavailable"
    FakeClient.instances[-1].gates["device"].set()
    await hass.async_block_till_done(wait_background_tasks=True)
    seen.append(_state(hass, *total).state)
    numbers = [float(s) for s in seen if s not in ("unknown", "unavailable")]
    assert numbers == sorted(numbers) and numbers[-1] == 2.5


async def test_mode_button_of_an_unreachable_battery_still_sends(full_hass, clock):
    """S.I.M.B.A presses "Auto mode": never dropped silently, error if no answer."""
    import pytest
    from homeassistant.exceptions import HomeAssistantError

    hass = full_hass
    await setup_entry(hass, ONE)
    api = FakeClient.instances[0]
    _silent(api)
    await clock.advance(360)
    button = _state(hass, "button", "bc2a33000001_auto_mode_button")
    assert button.state != "unavailable"
    await hass.services.async_call("button", "press", {"entity_id": button.entity_id}, blocking=True)
    assert api.set_calls == [{"mode": "Auto", "auto_cfg": {"enable": 1}}]
    api.set_result = None  # no answer at all
    with pytest.raises(HomeAssistantError, match="did not answer"):
        await hass.services.async_call(
            "button", "press", {"entity_id": button.entity_id}, blocking=True
        )
    assert len(api.set_calls) == 2


async def test_breaker_open_entities_unavailable_on_time_then_back(full_hass, clock):
    """Breaker open: polls skipped (nothing sent) but published, so the entities
    turn unavailable on time; the probe that gets an answer brings them back."""
    hass = full_hass
    await setup_entry(hass, ONE)
    await clock.advance(360)  # first Bat.GetStatus of every battery
    api = FakeClient.instances[0]
    api.failures_before_unavailable = 1
    api.probe_interval = 1000
    soc = ("sensor", "bc2a33000001_battery_soc")
    _silent(api)
    await clock.advance(120)  # one poll without answer: breaker open
    assert api.breaker_state == "open"
    api.calls.clear()
    await clock.advance(120)
    assert api.calls == [] and _state(hass, *soc).state == "26.0"  # 240 s: still reachable
    await clock.advance(120)
    assert api.calls == [] and _state(hass, *soc).state == "unavailable"  # 360 s, no request
    _silent(api, False)
    await clock.advance(720)  # 1080 s: probe not allowed yet
    assert api.calls == []
    await clock.advance(120)  # 1200 s: probe answered, breaker closed
    assert api.breaker_state == "closed" and _state(hass, *soc).state == "26.0"


def _record(hass, platform, unique_id):
    from homeassistant.core import callback

    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    states = [hass.states.get(entity_id).state]

    @callback
    def record(event):
        new = event.data["new_state"]
        if event.data["entity_id"] == entity_id and new and new.state != states[-1]:
            states.append(new.state)  # state changes only, not attribute ones

    hass.bus.async_listen("state_changed", record)
    return states


async def test_reachable_unknown_at_start_never_off_before_the_threshold(full_hass, clock):
    hass = full_hass
    entry = await setup_entry(hass, ONE)
    reachable = ("binary_sensor", "bc2a33000001_reachable")
    # Restart, the battery answering a few seconds later.
    FakeClient.gates_at_start = {"192.0.2.1": "device"}
    assert await hass.config_entries.async_reload(entry.entry_id)
    await clock.advance(0)
    states = _record(hass, *reachable)
    FakeClient.instances[-1].gates["device"].set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert states == ["unknown", "on"]


async def test_reachable_silent_at_start_off_once_late(full_hass, clock):
    hass = full_hass
    entry = await setup_entry(hass, ONE)
    reachable = ("binary_sensor", "bc2a33000001_reachable")
    FakeClient.silent_at_start = {"192.0.2.1"}  # silent after the restart
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    states = _record(hass, *reachable)
    await clock.advance(240)  # 240 s < 2.5 x 120 s since the start
    assert states[-1] == "unknown"
    await clock.advance(120)  # 360 s: late, off
    assert states == ["unknown", "off"]


async def test_reachable_writes_no_state_while_reachable(full_hass, clock):
    """An hour of polls and of a Passive command every minute (S.I.M.B.A):
    no state_changed on Reachable."""

    hass = full_hass
    await setup_entry(hass, ONE)
    entity_id = _state(hass, "binary_sensor", "bc2a33000001_reachable").entity_id
    device_id = device_id_of(hass, "bc2a33000001")
    changes = []
    hass.bus.async_listen(
        "state_changed",
        lambda event: changes.append(1) if event.data["entity_id"] == entity_id else None,
    )
    for _ in range(60):
        await clock.advance(37)
        await hass.services.async_call(
            DOMAIN, "set_passive_mode", {"device_id": device_id, "power": 500, "duration": 300},
            blocking=True,
        )
        await clock.advance(23)
    await hass.async_block_till_done()
    assert changes == []


async def test_second_outage_detected_as_fast_as_the_first(full_hass, clock):
    """After a long outage (polls skipped, breaker open) the measured cadence
    is inflated: reachability and freshness must still use scan_interval."""
    hass = full_hass
    await setup_entry(hass, ONE)
    api = FakeClient.instances[0]
    api.failures_before_unavailable = 1
    api.probe_interval = 1000
    reachable = ("binary_sensor", "bc2a33000001_reachable")
    soc = ("sensor", "bc2a33000001_battery_soc")
    for _outage in range(2):
        _silent(api)
        await clock.advance(240)
        assert _state(hass, *reachable).state == "on"
        await clock.advance(120)  # 360 s after the last answer
        assert _state(hass, *reachable).state == "off"
        assert _state(hass, *soc).state == "unavailable"
        _silent(api, False)
        await clock.advance(1200)  # the probe gets an answer: back
        assert _state(hass, *reachable).state == "on"


async def test_answer_to_a_mode_command_makes_the_battery_reachable(full_hass, clock):
    hass = full_hass
    await setup_entry(hass, ONE)
    api = FakeClient.instances[0]
    reachable = ("binary_sensor", "bc2a33000001_reachable")
    _silent(api)  # reads unanswered...
    await clock.advance(360)
    assert _state(hass, *reachable).state == "off"
    battery = next(iter(hass.config_entries.async_entries(DOMAIN))).runtime_data \
        .coordinator.device_coordinators["bc2a33000001"]
    await battery.async_set_mode({"mode": "Auto", "auto_cfg": {"enable": 1}})  # ...but SetMode is
    assert _state(hass, *reachable).state == "on"
    assert _state(hass, "sensor", "bc2a33000001_last_message_received").state == "0"
    await clock.advance(360)
    assert _state(hass, *reachable).state == "off"
    battery._on_late_set_mode({"mode": "Auto"}, True)  # a late answer is an answer too
    assert _state(hass, *reachable).state == "on"


async def test_counters_unavailable_until_the_first_answer(full_hass, clock):
    """No value kept from before: not even the counters."""
    FakeClient.silent_at_start = {"192.0.2.1"}
    await setup_entry(full_hass, ONE)
    for key in ("bc2a33000001_total_grid_import", "bc2a33000001_system_total_grid_import"):
        assert _state(full_hass, "sensor", key).state == "unavailable"
    _silent(FakeClient.instances[0], False)
    await clock.advance(120)
    assert _state(full_hass, "sensor", "bc2a33000001_total_grid_import").state == "2.0"
