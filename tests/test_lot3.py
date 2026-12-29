"""Lot 3, reads and values (docs/lot3-charge-reduite.md, C1 to C5, C8, C10)."""
from collections import Counter

import pytest

from custom_components.marstek_local_api import binary_sensor as bs
from custom_components.marstek_local_api import sensor as se
from custom_components.marstek_local_api.api import MarstekResponseError
import fakes
from fakes import FakeApi, FakeEntry, make, make_system, run

DAY = 86400
SENSORS = {d.key: d for d in se.SENSOR_TYPES}
BINARY = {d.key: d for d in bs.BINARY_SENSOR_TYPES}


async def _start(hass, clock, api, *, firmware=151, options=None, model="VenusE 3.0"):
    """Battery on its simulated clock, first poll (burst) done."""
    entry = FakeEntry("e1", {"devices": [
        {"host": api.host, "ble_mac": "aa", "device": model, "firmware": firmware},
    ]}, options)
    c = make(hass, api, model=model, entry=entry, firmware=firmware)
    c.register_category_use("wifi")
    # "battery" read just before the restart, as in everyday use.
    c.restore_battery_status({"read_at": clock.time(), "values": dict(fakes.BAT)}, shift=0)
    c.async_start()
    await clock.advance(0)
    return c


async def _command(c, clock, power, cd_time=3600):
    """Accepted Passive command, applied and read back."""
    await c.async_set_mode(
        {"mode": "Passive", "passive_cfg": {"power": power, "cd_time": cd_time}}
    )
    await clock.advance(0)


# ---- C1, C2: one request at a time ------------------------------------------

@pytest.mark.parametrize("firmware", [148, 150, 151])
async def test_24_hours_of_one_battery(hass, clock, firmware):
    api = FakeApi(device={"device": "VenusE 3.0", "ver": firmware, "ble_mac": "aa"})
    c = await _start(hass, clock, api, firmware=firmware)
    assert api.calls == ["device", "es", "em", "mode", "wifi"]  # first poll: burst
    api.log.clear()
    for _ in range(DAY // 30):
        await clock.advance(30)
        assert all(c.is_category_fresh(name) for name in ("es", "battery", "em", "mode"))
    counts = Counter(name for _, name in api.log)
    # Every poll, every 5 polls, every 30 polls (the first reads being in the burst).
    assert counts == {"es": 720, "em": 143, "mode": 143, "bat": 24, "device": 23, "wifi": 23}
    times = [at for at, _ in api.log]
    assert min(b - a for a, b in zip(times, times[1:])) >= 5
    await c.async_stop()


@pytest.mark.parametrize("interval", [30, 60])
async def test_short_interval_only_speeds_up_es(hass, clock, interval):
    api = FakeApi()
    c = make(hass, api)
    c._scan_interval = interval
    c.register_category_use("wifi")
    c.async_start()
    await clock.advance(0)
    api.log.clear()
    for _ in range(DAY // interval):
        await clock.advance(interval)
        assert all(c.is_category_fresh(name) for name in ("es", "battery", "em", "mode"))
    counts = Counter(name for _, name in api.log)
    assert counts["es"] == DAY // interval
    assert all(125 <= counts[name] <= 152 for name in ("em", "mode"))
    assert all(20 <= counts[name] <= 25 for name in ("bat", "device", "wifi"))
    times = [at for at, _ in api.log]
    assert min(b - a for a, b in zip(times, times[1:])) >= 15
    await c.async_stop()


async def test_every_category_of_a_pv_model_stays_fresh(hass, clock):
    api = FakeApi(device={"device": "VenusD", "ver": 151, "ble_mac": "aa"})
    api.values["pv"] = {"pv_power": 100}
    c = await _start(hass, clock, api, model="VenusD")
    c.register_category_use("ble")
    for _ in range(DAY // 60):
        await clock.advance(60)
        assert all(c.is_category_fresh(name) for name in ("es", "battery", "em", "pv", "mode"))
    await c.async_stop()


async def test_clock_poll_then_one_read_half_way(hass, clock):
    api = FakeApi()
    c = await _start(hass, clock, api)
    c.category_last_read.clear()  # everything due
    c.category_last_attempt.clear()
    start = clock.now
    api.log.clear()
    await clock.advance(5 * 120)
    halves = [(at - start, name) for at, name in api.log if name != "es"]
    # Never attempted: declaration order; exactly one per half-interval.
    assert halves == [(60 + 120 * i, name) for i, name in
                      enumerate(["bat", "em", "mode", "device", "wifi"])]
    assert [at - start for at, name in api.log if name == "es"] == [120 * i for i in range(1, 6)]
    await c.async_stop()


@pytest.mark.parametrize("failure", [None, MarstekResponseError("API error -32603: busy")])
async def test_failing_category_does_not_starve_the_others(hass, clock, failure):
    api = FakeApi()
    api.values["bat"] = failure  # first of the order, always due
    c = await _start(hass, clock, api)
    api.log.clear()
    start = clock.now
    for _ in range(DAY // 60):
        await clock.advance(60)
        if clock.now >= start + 1500:
            assert c.is_category_fresh("em") and c.is_category_fresh("mode")
    counts = Counter(name for _, name in api.log)
    assert counts["em"] >= 100 and counts["mode"] >= 100 and counts["device"] >= 20
    await c.async_stop()


async def test_no_half_read_without_es_answer(hass, clock):
    api = FakeApi()
    c = await _start(hass, clock, api)
    await clock.advance(60)
    c.category_last_read.clear()
    api.values["es"] = None
    await clock.advance(60)
    api.calls.clear()
    await clock.advance(60)
    assert api.calls == []
    # An error is an answer: the half-interval read is made.
    api.values["es"] = MarstekResponseError("API error -32603: busy")
    await clock.advance(120)
    assert api.calls == ["es", "bat"]
    await c.async_stop()


async def test_no_half_read_breaker_open_poll_running_or_unloaded(hass, clock):
    api = FakeApi()
    c = await _start(hass, clock, api)
    await clock.advance(120)
    c.category_last_read.clear()
    api.calls.clear()
    api.is_available = False
    await clock.advance(60)
    assert api.calls == []
    api.is_available = True
    await clock.advance(60)
    async with c._poll_lock:  # a poll runs
        api.calls.clear()
        await clock.advance(60)
        assert api.calls == []
    await clock.advance(60)
    api.calls.clear()
    assert len(clock.active()) == 2  # clock and half-interval timer
    await c.async_stop()
    assert not clock.active()
    await clock.advance(600)
    assert api.calls == []


async def test_real_half_interval_timer(hass):
    """async_call_later of the installed Home Assistant, cancelled at the stop."""
    c = make(hass, FakeApi())
    c.async_start()
    assert c._unsub_half is not None
    await hass.async_block_till_done(wait_background_tasks=True)
    await c.async_stop()
    assert c._unsub_half is None


async def test_battery_read_at_every_poll_without_soc_in_es(hass, clock):
    es = {k: v for k, v in fakes.ES.items() if k != "bat_soc"}
    api = FakeApi(es=es)
    c = await _start(hass, clock, api)
    assert c.soc == 26  # from Bat.GetStatus
    api.log.clear()
    await clock.advance(4 * 120)
    assert [name for _, name in api.log] == ["bat", "es"] * 4
    await c.async_stop()


# ---- C3: state of charge ----------------------------------------------------

async def test_soc_from_es_then_battery_then_unknown(hass):
    api = FakeApi(es={**fakes.ES, "bat_soc": 40})
    c = make(hass, api)
    system = make_system(hass, c)
    await run(c)

    def values():
        aggregates = system._calculate_aggregates()
        return (se.MarstekSensor(c, SENSORS["battery_soc"]).native_value,
                se.MarstekSensor(c, SENSORS["battery_available_capacity"]).native_value,
                aggregates["average_soc"], aggregates["total_available_capacity"])

    assert values() == (40, 3.072, 40, 3072)
    fakes.age(c, 3600, "battery")  # the rated capacity stays known
    assert values() == (40, 3.072, 40, 3072)
    fakes.age(c, 3600, "es")
    assert values() == (None, None, None, None)
    fakes.age(c, -3600, "battery")  # an older source never replaces it
    assert values() == (None, None, None, None)
    del c.data["es"]["bat_soc"]  # firmware without it: other source
    fakes.age(c, -3600, "es")
    assert values() == (26, 3.7888, 26, 3788.8)


# ---- C4: abandon at the first silence ---------------------------------------

async def test_burst_abandoned_at_first_silence_not_at_an_error(hass):
    api = FakeApi()
    c = make(hass, api)
    await run(c)
    api.values["bat"] = MarstekResponseError("API error -32603: busy")
    api.values["em"] = None
    api.calls.clear()
    c.force_full_poll()
    await run(c)
    assert api.calls == ["es", "bat", "em"]


async def test_silent_identity_abandons_the_first_poll(hass):
    api = FakeApi()
    api.silence()
    c = make(hass, api)
    await run(c)
    assert api.calls == ["device"]


# ---- C5: power contradicting the command ------------------------------------

@pytest.mark.parametrize(("power", "ongrid", "contradicted"), [
    (0, 50, False), (0, 51, True), (0, -51, True),
    (-2500, -2490, False), (-2500, -50, False), (-2500, -49, True), (-2500, 2490, True),
    (800, 790, False), (800, 50, False), (800, 0, True), (800, -300, True),
    (800, None, False), (-30, -30, False), (-30, 0, True),
])
async def test_mode_read_when_power_contradicts_the_command(hass, clock, power, ongrid, contradicted):
    api = FakeApi()
    api.values["es"]["ongrid_power"] = ongrid
    c = await _start(hass, clock, api, firmware=148)
    await _command(c, clock, power)
    api.calls.clear()
    await clock.advance(120)
    assert api.calls == (["es", "mode"] if contradicted else ["es"])
    await c.async_stop()


async def test_recent_command_not_checked(hass, clock):
    api = FakeApi()  # discharging 312 W
    c = await _start(hass, clock, api)
    await clock.advance(90)
    await _command(c, clock, -2500)
    api.calls.clear()
    await clock.advance(30)  # poll 30 s after the command
    assert api.calls == ["es"]
    await c.async_stop()


async def test_passive_left_by_itself_shown_at_the_next_poll(hass, clock):
    """26/12/2026: -2 500 W commanded, 2 490 W discharged, Passive displayed."""
    api = FakeApi()
    api.values["es"]["ongrid_power"] = -2500
    c = await _start(hass, clock, api, firmware=148)
    await _command(c, clock, -2500)
    await clock.advance(120)
    api.values["es"]["ongrid_power"] = 2490
    api.values["mode"] = {"mode": "Auto"}
    c.category_last_read.pop("battery")  # due
    api.calls.clear()
    await clock.advance(120)
    assert api.calls[-2:] == ["es", "mode"] and c.data["mode"]["mode"] == "Auto"
    api.calls.clear()
    await clock.advance(60)
    assert api.calls == []  # half-interval read of that cycle skipped
    await clock.advance(60)
    assert api.calls == ["es"]  # known to have left Passive: nothing to check
    await c.async_stop()


async def test_expired_passive_read_once(hass, clock):
    api = FakeApi()
    api.values["es"]["ongrid_power"] = 500
    c = await _start(hass, clock, api)
    await _command(c, clock, 500, cd_time=100)
    api.calls.clear()
    await clock.advance(120)  # expired, power still as commanded
    assert api.calls == ["es", "mode"]
    api.calls.clear()
    await clock.advance(120)  # read since: Passive, power as commanded
    assert api.calls == ["es"]
    await c.async_stop()


@pytest.mark.parametrize(("ongrid", "mode_reads"), [(0, (60, 80)), (900, (360, 360))])
async def test_lasting_contradiction_does_not_starve_the_others(hass, clock, ongrid, mode_reads):
    """Told to charge, the mode staying Passive: full battery (idle) or discharging."""
    api = FakeApi()
    api.values["mode"] = {"mode": "Passive"}
    api.values["es"]["ongrid_power"] = ongrid
    c = await _start(hass, clock, api)
    await _command(c, clock, -2500, cd_time=DAY)
    api.log.clear()
    for _ in range(DAY // 2 // 60):
        await clock.advance(60)
        assert all(c.is_category_fresh(name) for name in ("es", "battery", "em", "mode"))
    counts = Counter(name for _, name in api.log)
    assert counts["es"] == 360 and counts["device"] >= 5
    assert mode_reads[0] <= counts["mode"] <= mode_reads[1]
    await c.async_stop()


async def test_full_battery_then_reversed_is_seen_at_the_next_poll(hass, clock):
    """Idle confirmed once, then the battery returns to Auto and discharges."""
    api = FakeApi()
    api.values["mode"] = {"mode": "Passive"}
    api.values["es"]["ongrid_power"] = 0
    c = await _start(hass, clock, api)
    await _command(c, clock, -2500)
    await clock.advance(360)
    api.values["mode"] = {"mode": "Auto"}
    api.values["es"]["ongrid_power"] = 2490
    await clock.advance(120)
    assert c.data["mode"]["mode"] == "Auto"
    await c.async_stop()


async def test_contradiction_with_poll_mode_off(hass, clock):
    api = FakeApi()
    c = await _start(hass, clock, api, options={"poll_mode": False})
    await _command(c, clock, -2500)
    c.category_last_read.pop("battery")
    api.calls.clear()
    await clock.advance(180)
    assert "mode" not in api.calls and "bat" in api.calls
    await c.async_stop()


async def test_unexpected_content_keeps_old_values(hass, caplog):
    api = FakeApi()
    c = make(hass, api)
    await run(c)
    api.values["bat"] = {**fakes.BAT, "bat_temp": "hot"}
    await c._async_read_and_publish("battery")
    assert c.data["battery"]["bat_temp"] == 24 and "unusable battery answer" in caplog.text


# ---- C8: unknown instead of false values ------------------------------------

async def test_missing_values_are_unknown(hass):
    api = FakeApi(es={"bat_soc": 26}, bat={"soc": 26})
    c = make(hass, api)
    await run(c)
    for key in ("battery_power_in", "battery_power_out"):
        assert se.MarstekSensor(c, SENSORS[key]).native_value is None
    for key in ("charging_enabled", "discharging_enabled"):
        assert bs.MarstekBinarySensor(c, BINARY[key]).is_on is None
    api.values["es"] = {**fakes.ES, "bat_power": -300}
    api.values["bat"] = {**fakes.BAT, "charg_flag": False}
    c.force_full_poll()
    await run(c)
    assert se.MarstekSensor(c, SENSORS["battery_power_in"]).native_value == 0
    assert se.MarstekSensor(c, SENSORS["battery_power_out"]).native_value == 300
    assert bs.MarstekBinarySensor(c, BINARY["charging_enabled"]).is_on is False


# ---- C10: system clock set back ---------------------------------------------

async def test_system_clock_set_back(hass, clock):
    api = FakeApi()
    c = await _start(hass, clock, api)
    await clock.advance(120)
    clock.wall_offset = -7200  # every last read is now in the future
    api.log.clear()
    await clock.advance(5 * 120)
    assert [name for _, name in api.log if name != "es"] == ["bat", "em", "mode", "device", "wifi"]
    await c.async_stop()


async def test_silent_category_after_a_clock_set_back(hass, clock):
    """The order of the reads does not depend on the system clock."""
    api = FakeApi()
    c = await _start(hass, clock, api)
    api.values["em"] = None
    clock.wall_offset = -7200
    api.calls.clear()
    await clock.advance(5 * 120)
    assert {"bat", "mode", "device", "wifi"} <= set(api.calls)
    await c.async_stop()
