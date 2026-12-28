"""Bat.GetStatus once per hour: computed capacity, extra read when an order does not start."""
import pytest

from custom_components.marstek_local_api import sensor as se
from fakes import FakeApi, age
from test_lot3 import _command, _start

SENSORS = {d.key: d for d in se.SENSOR_TYPES}


async def _polls(clock, count):
    for _ in range(2 * count):
        await clock.advance(60)


async def _ready(hass, clock, ongrid, mode="Passive"):
    """Battery polled for 20 min, Bat.GetStatus read once, in the first burst."""
    api = FakeApi()
    api.values["mode"] = {"mode": mode}
    c = await _start(hass, clock, api)
    await _polls(clock, 10)
    assert api.calls.count("bat") == 1
    api.values["es"]["ongrid_power"] = ongrid
    api.calls.clear()
    return api, c


async def test_remaining_capacity_follows_the_state_of_charge(hass, clock):
    """No Bat.GetStatus needed: 1 % is 51.2 Wh, seen at the next ES.GetStatus."""
    api, c = await _ready(hass, clock, 0)
    remaining = se.MarstekSensor(c, SENSORS["battery_capacity"])
    available = se.MarstekSensor(c, SENSORS["battery_available_capacity"])
    for soc in (0, 26, 100):
        api.values["es"]["bat_soc"] = soc
        await _polls(clock, 1)
        assert remaining.native_value == pytest.approx(5.12 * soc / 100)
        assert remaining.native_value + available.native_value == pytest.approx(5.12)
    assert "bat" not in api.calls
    age(c, 3600, "es")  # silent battery: unknown, not a frozen value
    assert remaining.native_value is None
    await c.async_stop()


@pytest.mark.parametrize("power", [-2500, 800])
async def test_order_not_started_reads_the_flags_once(hass, clock, power):
    """Passive confirmed, no power: Bat.GetStatus at the next half-interval."""
    api, c = await _ready(hass, clock, 0)
    api.values["bat"] = {**api.values["bat"], "charg_flag": False}
    await _command(c, clock, power)
    await _polls(clock, 2)
    # Read-back of the order, then the poll seeing no power, then the flags.
    assert api.calls[:4] == ["mode", "es", "mode", "bat"]
    assert c.data["battery"]["charg_flag"] is False
    await _polls(clock, 24)  # lasting: nothing more before the hourly read
    assert api.calls.count("bat") <= 2
    await c.async_stop()


@pytest.mark.parametrize(("ongrid", "power", "mode"), [
    (-2490, -2500, "Passive"),  # order followed
    (0, 0, "Passive"),          # stopped, as commanded
    (0, -2500, "Auto"),         # the mode explains it
    (900, -2500, "Passive"),    # discharging: not a matter of flags
])
async def test_no_extra_read_otherwise(hass, clock, ongrid, power, mode):
    api, c = await _ready(hass, clock, ongrid)
    await _command(c, clock, power)
    api.values["mode"] = {"mode": mode}
    await _polls(clock, 5)
    assert "bat" not in api.calls
    await c.async_stop()


async def test_extra_reads_are_rare_when_orders_start_and_stop(hass, clock):
    """Power coming and going: at most one extra read per 10 min."""
    api, c = await _ready(hass, clock, 0)
    await _command(c, clock, -2500, cd_time=43200)
    for i in range(30):  # 1 h
        api.values["es"]["ongrid_power"] = 0 if i % 2 else -2490
        await _polls(clock, 1)
    assert api.calls.count("bat") <= 7
    await c.async_stop()


async def test_unanswered_extra_read_does_not_insist(hass, clock):
    api, c = await _ready(hass, clock, 0)
    api.values["bat"] = None
    await _command(c, clock, -2500, cd_time=43200)
    await _polls(clock, 5)
    assert api.calls.count("bat") == 1
    assert c.is_category_fresh("battery") and c.is_category_fresh("em")
    await c.async_stop()
