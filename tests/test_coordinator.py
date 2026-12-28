import logging
import time

from homeassistant.helpers import issue_registry as ir

from custom_components.marstek_local_api import coordinator as co
from custom_components.marstek_local_api.const import DOMAIN
from custom_components.marstek_local_api.device_capabilities import device_supports
from fakes import BAT, ES, FakeApi, FakeEntry, make, make_system, run


def test_capabilities():
    assert not device_supports("VenusE 3.0", "pv")
    assert device_supports("VenusD 3.0", "pv")
    assert not device_supports("VenusE 3.0", "bat_electrical")
    assert device_supports("VenusE 3.0", None)
    assert not device_supports("VenusE mini", "pv")


async def test_first_update_derives_power_and_skips_pv(hass):
    api = FakeApi(ES, BAT)
    c = make(hass, api)
    data = await run(c)
    assert data["es"]["bat_power"] == -312 and data["es"]["bat_power_derived"]
    assert "pv" not in api.calls
    assert api.calls == ["device", "es", "bat", "em", "mode"]
    assert c.is_category_fresh("em") and c.is_category_fresh("es")


async def test_tiers_are_time_based_and_out_of_cycle_refresh_does_not_shift(hass):
    api = FakeApi(ES, BAT)
    c = make(hass, api)
    await run(c)
    api.calls.clear()
    # 1 min later (out of cycle): only the fast tier
    c.category_last_read = {k: v - 60 for k, v in c.category_last_read.items()}
    await run(c)
    assert api.calls == ["es"]
    api.calls.clear()
    # 9.5 min after medium: medium due again (540 s threshold for 600 s)
    for category in ("battery", "em", "mode"):
        c.category_last_read[category] -= 500
    await run(c)
    assert api.calls == ["es", "em", "mode"]
    api.calls.clear()
    # "battery" once per hour (3540 s threshold)
    c.category_last_read["battery"] -= 3000
    await run(c)
    assert api.calls == ["es", "bat"]


async def test_staleness_uses_scan_interval_not_the_measured_cycle(hass):
    """Fixed-rate clock: freshness follows scan_interval; the measured cadence
    (diagnostics) may be inflated after an outage and must not delay it."""
    api = FakeApi(ES, BAT)
    c = make(hass, api)
    await run(c)
    c._actual_interval = 480  # e.g. after an outage
    now = time.time()
    c.category_last_updated["es"] = now - 290  # 2.5 x 120 s = 300 s
    assert c.is_category_fresh("es")
    c.category_last_updated["es"] = now - 301
    assert not c.is_category_fresh("es")
    c.category_last_updated["em"] = now - 1490  # medium: 2.5 x 600 s = 1500 s
    assert c.is_category_fresh("em")


async def test_spike_filtered_in_coordinator(hass):
    api = FakeApi(ES, BAT)
    c = make(hass, api)
    await run(c)
    api.es = {**ES, "total_grid_input_energy": 42949674060834, "ongrid_power": 4294967295226}
    api.bat = {**BAT, "bat_temp": 53689047632}
    c.force_full_poll()  # Bat.GetStatus is in the medium tier
    data = await run(c)
    assert data["es"]["total_grid_input_energy"] == 2000
    assert data["es"]["ongrid_power"] == 312
    assert data["battery"]["bat_temp"] == 24
    assert data["_diagnostic"]["rejected_values"]["battery.bat_temp"] == 1


async def test_identity_issue(hass):
    api = FakeApi(ES, BAT, device={"device": "VenusE 3.0", "ver": 148, "ble_mac": "9030d61e4dac"})
    entry = FakeEntry("e1", {"devices": [{"ble_mac": "bc2a33601e57", "device": "VenusE 3.0", "firmware": 148}]})
    c = make(hass, api, "bc2a33601e57", entry=entry, firmware=148)
    issues = ir.async_get(hass)
    await run(c)
    assert issues.async_get_issue(DOMAIN, "identity_bc2a33601e57") is not None
    api.device = {"device": "VenusE 3.0", "ver": 151, "ble_mac": "bc2a33601e57"}
    c._store_device_info(api.device)
    assert issues.async_get_issue(DOMAIN, "identity_bc2a33601e57") is None
    assert entry.data["devices"][0]["firmware"] == 151 and c.firmware_version == 151


async def test_aggregates_exclude_stale_and_counters_monotonic(hass):
    a = make(hass, FakeApi(ES, BAT), "a")
    b = make(hass, FakeApi({**ES, "ongrid_power": -2489, "total_grid_input_energy": 5000}, BAT), "b")
    m = make_system(hass, a, b)
    for c in (a, b):
        await run(c)
    agg = m._calculate_aggregates()
    assert agg["total_grid_import"] == 7000
    assert agg["total_battery_power"] == -312 + 2489
    assert agg["combined_state"] == "conflicting"
    assert agg["total_rated_capacity"] == 10240
    assert agg["total_available_capacity"] == 2 * 3788.8  # (100 - 26) % of 5120 Wh each
    # b goes silent: its power is no longer counted, counters keep their total
    b.category_last_updated = {k: v - 3600 for k, v in b.category_last_updated.items()}
    b.data["es"] = {**b.data["es"], "total_grid_input_energy": 0}
    agg = m._calculate_aggregates()
    assert agg["total_battery_power"] == -312
    assert agg["total_grid_import"] == 7000
    assert agg["total_rated_capacity"] == 10240
    assert agg["combined_state"] == "discharging"


def test_combined_state():
    assert co._combined_state([]) is None
    assert co._combined_state(["idle", "charging"]) == "partly_charging"
    assert co._combined_state(["charging", "charging"]) == "charging"


async def test_publications_never_move_the_clock(hass, clock):
    battery = make(hass, FakeApi(ES, BAT))
    c = make_system(hass, battery)
    battery.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    notified = []
    battery.async_add_listener(lambda: notified.append(1))
    due = [t["next"] for t in clock.active()]
    for _ in range(10):  # mode changes every few seconds
        battery._publish()
    assert len(notified) == 10 and battery.last_update_success and c.data
    assert [t["next"] for t in clock.active()] == due  # next poll not postponed
    await battery.async_stop()


async def test_no_end_plus_interval_timer(hass):
    """DataUpdateCoordinator's timer (end + interval) is used by nobody."""
    battery = make(hass, FakeApi(ES, BAT))
    system = make_system(hass, battery)
    battery.async_add_listener(lambda: None)
    system.async_add_listener(lambda: None)
    assert battery.update_interval is None and battery._unsub_refresh is None
    assert system.update_interval is None and system._unsub_refresh is None
    assert battery.scan_interval == 120  # tiers still follow the scan interval


async def test_identity_warned_once(hass, caplog):
    api = FakeApi(ES, BAT, device={"device": "VenusE 3.0", "ver": 148, "ble_mac": "9030d61e4dac"})
    entry = FakeEntry("e2", {"devices": [{"ble_mac": "bc2a33601e57", "device": "VenusE 3.0", "firmware": 148}]})
    c = make(hass, api, "bc2a33601e57", entry=entry, firmware=148)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            c._check_identity(api.device)
    assert sum("answers with MAC" in r.message for r in caplog.records) == 1


async def test_skip_reload_cleared_when_entry_unchanged(hass):
    entry = FakeEntry("e3", {"devices": [{"ble_mac": "aa", "device": "VenusE 3.0", "firmware": 151}]})
    c = make(hass, FakeApi(), "aa", entry=entry, firmware=148)
    entry.runtime_data = co.MarstekRuntimeData(coordinator=None)
    hass.data[DOMAIN] = {"e3": entry}
    # Version differs from the coordinator, but the entry already holds it.
    c._update_device_version({"device": "VenusE 3.0", "ver": 151})
    assert hass.config_entries.updates == []
    assert entry.runtime_data.skip_reload is False
    # A real change keeps the flag for the update listener.
    c._update_device_version({"device": "VenusE 3.0", "ver": 152})
    assert hass.config_entries.updates and entry.runtime_data.skip_reload is True


async def test_one_battery_entry_version_stored_at_top_level(hass):
    entry = FakeEntry("e5", {"host": "192.0.2.1", "ble_mac": "aa", "device": "VenusE 3.0", "firmware": 151})
    c = make(hass, FakeApi(), "aa", entry=entry)
    c._update_device_version({"device": "VenusE 3.0", "ver": 152})
    assert entry.data == {"host": "192.0.2.1", "ble_mac": "aa", "device": "VenusE 3.0", "firmware": 152}


async def test_counter_save_never_postponed_by_publications(hass, monkeypatch):
    """Three batteries publishing all the time: one save a minute still happens."""
    batteries = [make(hass, FakeApi(ES, BAT), mac) for mac in ("a", "b", "c")]
    m = make_system(hass, *batteries, entry_id="e4")
    saves = []
    monkeypatch.setattr(m._store, "async_delay_save", lambda fn, delay: saves.append((fn, delay)))
    for _ in range(30):  # polls, mode changes, read-backs of the three
        for battery in batteries:
            battery._publish()
    assert [delay for _fn, delay in saves] == [60]  # scheduled once, not restarted
    data = saves[0][0]()  # the Store writes after 60 s
    assert set(data["devices"]) == {"a", "b", "c"}
    batteries[0]._publish()
    assert len(saves) == 2  # the next minute's save


async def test_system_notified_only_when_its_values_change(hass):
    battery = make(hass, FakeApi(ES, BAT), "a")
    system = make_system(hass, battery)
    await run(battery)
    notified = []
    system.async_add_listener(lambda: notified.append(1))
    battery._publish()
    battery._publish()  # e.g. mode commands: same aggregates
    assert notified == []
    battery.api.values["es"]["ongrid_power"] = 100
    await run(battery)  # polls and publishes
    assert notified == [1]
    # A battery going stale changes the aggregates: entities re-evaluated.
    battery.category_last_updated = {k: v - 3600 for k, v in battery.category_last_updated.items()}
    battery._publish()
    assert notified == [1, 1]
    assert system.data["aggregates"]["total_grid_power"] is None
