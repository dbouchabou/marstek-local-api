"""System energy totals never go back across a reload or a restart (lot 2, review of A)."""
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er

from custom_components.marstek_local_api import coordinator as co
from custom_components.marstek_local_api.const import DOMAIN
import fakes
from fakes import FakeClient, setup_entry

THREE = {"devices": [
    {"host": f"192.0.2.{i}", "port": 30000, "ble_mac": f"bc2a3300000{i}",
     "device": "VenusE 3.0", "firmware": 151}
    for i in (1, 2, 3)
]}
TOTAL = "bc2a33000001_bc2a33000002_bc2a33000003_system_total_grid_import"


def _history(hass):
    """Every state of the system total, in order."""
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, TOTAL)
    states = [hass.states.get(entity_id).state]

    @callback
    def record(event):
        if event.data["entity_id"] == entity_id and event.data["new_state"]:
            states.append(event.data["new_state"].state)

    hass.bus.async_listen("state_changed", record)
    return states


def _numbers(states):
    return [float(s) for s in states if s not in ("unknown", "unavailable")]


async def _grow(hass, clock, wh):
    """Every battery's import counter grows by ``wh``, seen at the next poll."""
    for api in FakeClient.instances[-3:]:
        api.values["es"]["total_grid_input_energy"] += wh
    await clock.advance(120)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _setup_with_a_saved_state(hass, clock, monkeypatch):
    """Totals saved once (6.0 kWh), then grown to 7.2 kWh, save not yet due."""
    monkeypatch.setattr(co, "STORAGE_SAVE_DELAY", 0)
    entry = await setup_entry(hass, THREE)
    await hass.async_block_till_done()
    monkeypatch.setattr(co, "STORAGE_SAVE_DELAY", 60)  # next save in a minute
    states = _history(hass)
    await _grow(hass, clock, 400)
    assert _numbers(states)[-1] == 7.2
    return entry, states


async def test_reload_less_than_a_minute_after_a_save(full_hass, clock, monkeypatch):
    hass = full_hass
    entry, states = await _setup_with_a_saved_state(hass, clock, monkeypatch)
    # The batteries answer the same counters after the reload.
    monkeypatch.setattr(fakes, "ES", {**fakes.ES, "total_grid_input_energy": 2400})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    numbers = _numbers(states)
    assert numbers == sorted(numbers) and numbers[-1] == 7.2


async def test_restart_with_a_silent_battery(full_hass, clock, monkeypatch):
    hass = full_hass
    entry, states = await _setup_with_a_saved_state(hass, clock, monkeypatch)
    monkeypatch.setattr(fakes, "ES", {**fakes.ES, "total_grid_input_energy": 2400})
    FakeClient.gates_at_start = {"192.0.2.2": "device"}  # battery 2 silent
    assert await hass.config_entries.async_reload(entry.entry_id)
    await clock.advance(0)
    numbers = _numbers(states)
    assert numbers == sorted(numbers) and numbers[-1] == 7.2
    await hass.config_entries.async_unload(entry.entry_id)


async def test_abrupt_stop_total_unknown_until_every_battery_answered(full_hass, clock, monkeypatch):
    """Saved state a minute late (no save at stop): the old total is never shown."""
    hass = full_hass
    entry, states = await _setup_with_a_saved_state(hass, clock, monkeypatch)
    # Simulate a power cut: the unload does not save.
    async def no_save(data):
        return None

    coordinator = entry.runtime_data.coordinator
    monkeypatch.setattr(coordinator._store, "async_save", no_save)
    monkeypatch.setattr(fakes, "ES", {**fakes.ES, "total_grid_input_energy": 2400})
    FakeClient.gates_at_start = {"192.0.2.2": "device"}  # battery 2 late
    assert await hass.config_entries.async_reload(entry.entry_id)
    await clock.advance(0)
    assert states[-1] in ("unknown", "unavailable")  # 6.0 + growth of 1 and 3 not shown
    slow = FakeClient.instances[-2]
    slow.gates["device"].set()
    await hass.async_block_till_done(wait_background_tasks=True)
    numbers = _numbers(states)
    assert numbers == sorted(numbers) and numbers[-1] == 7.2
