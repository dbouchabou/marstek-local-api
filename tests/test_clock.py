"""Lot 2, function A: one clock and one channel per battery."""
import asyncio
import logging

from homeassistant.helpers import entity_registry as er

from custom_components.marstek_local_api.const import DOMAIN
from fakes import FakeApi, FakeClient, make, make_system, run, setup_entry

THREE = {"devices": [
    {"host": f"192.0.2.{i}", "port": 30000, "wifi_mac": f"60cf8400000{i}",
     "ble_mac": f"bc2a3300000{i}", "device": "VenusE 3.0", "firmware": 151}
    for i in (1, 2, 3)
]}
TOTAL_GRID = "bc2a33000001_bc2a33000002_bc2a33000003_system_total_grid_power"


def _state(hass, unique_id):
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)
    return hass.states.get(entity_id).state


async def test_each_battery_publishes_on_its_own_answer(full_hass, clock):
    hass = full_hass
    await setup_entry(hass, THREE)
    for i, api in enumerate(FakeClient.instances, start=1):
        api.values["es"]["ongrid_power"] = 100 * i
    slow = FakeClient.instances[1].gates["es"] = asyncio.Event()
    await clock.advance(120)
    # Batteries 1 and 3 answered: published at once, with the system values
    # (battery 2 still counted with its last fresh value).
    assert _state(hass, "bc2a33000001_grid_power") == "100.0"
    assert _state(hass, "bc2a33000003_grid_power") == "300.0"
    assert _state(hass, "bc2a33000002_grid_power") == "312.0"
    assert _state(hass, TOTAL_GRID) == "712.0"
    slow.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, "bc2a33000002_grid_power") == "200.0"
    assert _state(hass, TOTAL_GRID) == "600.0"


async def test_silent_battery_abandoned_without_delaying_the_others(full_hass, clock):
    hass = full_hass
    await setup_entry(hass, THREE)
    silent = FakeClient.instances[1]
    silent.values["es"] = None  # no answer to ES.GetStatus
    FakeClient.instances[0].values["es"]["ongrid_power"] = 50
    for api in FakeClient.instances:
        api.calls.clear()
    await clock.advance(120)
    assert silent.calls == ["es"]  # rest of its poll abandoned
    assert FakeClient.instances[0].calls == ["es", "bat", "mode"]  # firmware 151
    assert _state(hass, "bc2a33000001_grid_power") == "50.0"


async def test_fixed_rate_start_to_start(full_hass, clock):
    hass = full_hass
    await setup_entry(hass, {"devices": THREE["devices"][:1]})
    api = FakeClient.instances[0]
    battery = next(iter(hass.config_entries.async_entries(DOMAIN))).runtime_data \
        .coordinator.device_coordinators["bc2a33000001"]
    api.calls.clear()
    gate = api.gates["es"] = asyncio.Event()
    await clock.advance(120)  # poll at 120 s lasts 50 s
    await clock.advance(50)
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    await clock.advance(70)  # 240 s: next poll, not at 170 + 120 = 290 s
    assert api.calls.count("es") == 2
    assert battery.actual_interval == 120


async def test_due_time_skipped_while_previous_poll_runs(full_hass, clock, caplog):
    hass = full_hass
    await setup_entry(hass, {"devices": THREE["devices"][:1]})
    api = FakeClient.instances[0]
    battery = next(iter(hass.config_entries.async_entries(DOMAIN))).runtime_data \
        .coordinator.device_coordinators["bc2a33000001"]
    api.calls.clear()
    gate = api.gates["es"] = asyncio.Event()
    await clock.advance(120)
    with caplog.at_level(logging.DEBUG):
        await clock.advance(120)  # previous poll still waiting: skipped
    assert api.calls == ["es"]
    assert "due time or refresh skipped" in caplog.text
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    api.calls.clear()
    await clock.advance(120)  # never stacked: one poll at the next due time
    assert api.calls.count("es") == 1
    # Measured start to start: 120 s, then 240 s (one due time skipped).
    assert battery.actual_interval == 0.8 * 120 + 0.2 * 240


async def test_setup_does_not_wait_and_unload_during_first_poll(full_hass, clock):
    hass = full_hass
    FakeClient.gates_at_start = {"192.0.2.2": "device"}
    entry = await setup_entry(hass, THREE, wait=False)  # battery 2 never answers
    await clock.advance(0)
    # Entities exist at once; the others answered, battery 2 still waits.
    assert _state(hass, "bc2a33000001_battery_soc") == "26.0"
    assert _state(hass, "bc2a33000002_battery_soc") == "unavailable"
    waiting = entry.runtime_data.coordinator.device_coordinators["bc2a33000002"]
    tasks = set(waiting._tasks)
    assert len(tasks) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert all(task.cancelled() for task in tasks) and not waiting._tasks
    assert all(api.disconnected for api in FakeClient.instances)
    assert not clock.active()  # every clock stopped


async def test_request_sync_does_not_wait_for_a_slow_battery(full_hass, clock):
    hass = full_hass
    await setup_entry(hass, THREE)
    for api in FakeClient.instances:
        api.calls.clear()
    slow = FakeClient.instances[1].gates["es"] = asyncio.Event()
    due = [t["next"] for t in clock.active()]
    sync = hass.async_create_task(
        hass.services.async_call(DOMAIN, "request_data_sync", {}, blocking=True)
    )
    await clock.advance(0)
    full = ["es", "bat", "em", "mode", "device", "wifi"]
    assert FakeClient.instances[0].calls == full
    assert FakeClient.instances[2].calls == full
    assert FakeClient.instances[1].calls == ["es"]
    assert not sync.done()
    slow.set()
    await sync
    assert FakeClient.instances[1].calls == full
    assert [t["next"] for t in clock.active()] == due  # clocks not moved


async def test_es_failure_abandons_the_poll(hass):
    api = FakeApi()
    api.values["es"] = None
    c = make(hass, api)
    await run(c)
    assert api.calls == ["device", "es"]
    assert c.data["device"]["device"] == "VenusE 3.0"  # identity still read
    api.calls.clear()
    await run(c)
    assert api.calls == ["es"]


async def test_publication_of_a_skipped_poll_keeps_freshness_current(hass, clock):
    """Breaker open: nothing read, but the battery's entities are refreshed
    (freshness), and the system once its values change (battery stale)."""
    api = FakeApi()
    battery = make(hass, api)
    system = make_system(hass, battery)
    battery.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    notified = []
    battery.async_add_listener(lambda: notified.append("battery"))
    system.async_add_listener(lambda: notified.append("system"))
    api.is_available = False
    api.calls.clear()
    await clock.advance(120)
    assert api.calls == [] and notified == ["battery"]  # system values unchanged
    battery.category_last_updated = {k: v - 3600 for k, v in battery.category_last_updated.items()}
    await clock.advance(120)
    assert notified == ["battery", "battery", "system"]  # stale: aggregates change
    await battery.async_stop()


async def test_nothing_runs_after_unload(full_hass, clock):
    """A sync waiting behind a poll, then an unload: no request, publication or save after."""
    hass = full_hass
    entry = await setup_entry(hass, THREE)
    coordinator = entry.runtime_data.coordinator
    battery = coordinator.device_coordinators["bc2a33000001"]
    api = FakeClient.instances[0]
    gate = api.gates["es"] = asyncio.Event()
    await clock.advance(120)  # battery 1's poll waits for ES.GetStatus
    sync = hass.async_create_task(
        hass.services.async_call(DOMAIN, "request_data_sync", {}, blocking=True)
    )
    await clock.advance(0)
    published = []
    battery.async_add_listener(lambda: published.append("battery"))
    coordinator.async_add_listener(lambda: published.append("system"))
    api.calls.clear()
    assert await hass.config_entries.async_unload(entry.entry_id)
    gate.set()
    await sync  # ends without error
    await hass.async_block_till_done(wait_background_tasks=True)
    assert api.calls == [] and published == []
    assert not battery._tasks and coordinator._store._delay_handle is None
    # Nothing can start any more: read-back, publication, save.
    battery.schedule_mode_read_back("Passive")
    battery._publish()
    coordinator._schedule_save()
    assert not battery._tasks and published == []
    assert coordinator._store._delay_handle is None


async def test_request_sync_of_one_battery_polls_only_that_one(full_hass, clock):
    from homeassistant.helpers import device_registry as dr

    hass = full_hass
    await setup_entry(hass, THREE)
    for api in FakeClient.instances:
        api.calls.clear()
    registry = dr.async_get(hass)
    battery_2 = registry.async_get_device(identifiers={(DOMAIN, "bc2a33000002")}).id
    await hass.services.async_call(
        DOMAIN, "request_data_sync", {"device_id": battery_2}, blocking=True
    )
    assert [bool(api.calls) for api in FakeClient.instances] == [False, True, False]
    # The system device still means every battery of its entry.
    system = registry.async_get_device(
        identifiers={(DOMAIN, "system_bc2a33000001_bc2a33000002_bc2a33000003")}
    ).id
    await hass.services.async_call(DOMAIN, "request_data_sync", {"device_id": system}, blocking=True)
    assert all(api.calls for api in FakeClient.instances)
