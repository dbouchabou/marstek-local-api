import asyncio
import sys
import time
from datetime import timedelta

sys.path.insert(0, "/home/claude/marstek/stubs")
sys.path.insert(0, "/home/claude/marstek/pkg")

from mla import coordinator as co  # noqa: E402
from mla.device_capabilities import device_supports  # noqa: E402
from homeassistant.helpers import issue_registry as ir  # noqa: E402


class FakeApi:
    host = "192.168.1.3"
    is_available = True
    consecutive_failures = 0

    def __init__(self, es, bat, device=None, mode=None, em=None):
        self.es, self.bat = es, bat
        self.device = device or {"device": "VenusE 3.0", "ver": 151, "ble_mac": "aa"}
        self.mode = mode or {"mode": "Auto"}
        self.em = em or {"a_power": 100, "total_power": 100}
        self.calls = []

    async def _r(self, name, value):
        self.calls.append(name)
        return dict(value) if value is not None else None

    async def get_device_info(self, **kw): return await self._r("device", self.device)
    async def get_es_status(self, **kw): return await self._r("es", self.es)
    async def get_battery_status(self, **kw): return await self._r("bat", self.bat)
    async def get_em_status(self, **kw): return await self._r("em", self.em)
    async def get_es_mode(self, **kw): return await self._r("mode", self.mode)
    async def get_pv_status(self, **kw): return await self._r("pv", {})
    async def get_wifi_status(self, **kw): return await self._r("wifi", {"rssi": -45})
    async def get_ble_status(self, **kw): return await self._r("ble", {"state": "connect"})
    def get_command_stats(self, m): return None


class Hass:
    def __init__(self):
        self.data = {}


def run(c):
    c.data = asyncio.run(c._async_update_data())
    return c.data


def make(api, mac="aa"):
    return co.MarstekDataUpdateCoordinator(Hass(), api, "VenusE 3.0", 151, "VenusE 3.0", 120, None, mac)


ES = {"bat_soc": 26, "bat_cap": 5120, "pv_power": 0, "ongrid_power": 312, "offgrid_power": 0,
      "total_pv_energy": 0, "total_grid_output_energy": 1000, "total_grid_input_energy": 2000,
      "total_load_energy": 0}
BAT = {"soc": 26, "bat_temp": 24, "bat_capacity": 1331, "rated_capacity": 5120,
       "charg_flag": True, "dischrg_flag": True}


def test_capabilities():
    assert not device_supports("VenusE 3.0", "pv")
    assert device_supports("VenusD 3.0", "pv")
    assert not device_supports("VenusE 3.0", "bat_electrical")
    assert device_supports("VenusE 3.0", None)
    assert not device_supports("VenusE mini", "pv")


def test_first_update_derives_power_and_skips_pv():
    api = FakeApi(ES, BAT)
    c = make(api)
    data = run(c)
    assert data["es"]["bat_power"] == -312 and data["es"]["bat_power_derived"]
    assert "pv" not in api.calls
    assert api.calls == ["device", "es", "bat", "em", "mode"]
    assert c.is_category_fresh("em") and c.is_category_fresh("es")


def test_tiers_are_time_based_and_out_of_cycle_refresh_does_not_shift():
    api = FakeApi(ES, BAT)
    c = make(api)
    run(c)
    c.data = c.data
    api.calls.clear()
    # 1 min later (out of cycle): only fast tier
    c.tier_last_polled = {k: v - 60 for k, v in c.tier_last_polled.items()}
    c._last_update_start -= 60
    run(c)
    assert api.calls == ["es", "bat"]
    api.calls.clear()
    # 9.5 min after medium: medium due again (540 s threshold for 600 s)
    c.tier_last_polled["medium"] -= 500
    run(c)
    assert api.calls == ["es", "bat", "em", "mode"]


def test_staleness_uses_measured_cycle():
    api = FakeApi(ES, BAT)
    c = make(api)
    run(c)
    c._actual_interval = 148
    now = time.time()
    c.category_last_updated["es"] = now - 360   # old rule (3x120) would say stale
    assert c.is_category_fresh("es")
    c.category_last_updated["es"] = now - 371
    assert not c.is_category_fresh("es")
    c.category_last_updated["em"] = now - 700   # medium: 2.5 x 740 = 1850 s
    assert c.is_category_fresh("em")


def test_spike_filtered_in_coordinator():
    api = FakeApi(ES, BAT)
    c = make(api)
    run(c)
    api.es = {**ES, "total_grid_input_energy": 42949674060834, "ongrid_power": 4294967295226}
    api.bat = {**BAT, "bat_temp": 53689047632}
    data = run(c)
    assert data["es"]["total_grid_input_energy"] == 2000
    assert data["es"]["ongrid_power"] == 312
    assert data["battery"]["bat_temp"] == 24
    assert data["_diagnostic"]["rejected_values"]["battery.bat_temp"] == 1


def test_identity_issue():
    api = FakeApi(ES, BAT, device={"device": "VenusE 3.0", "ver": 148, "ble_mac": "9030d61e4dac"})

    class Entry:
        entry_id = "e1"
        options = {}
        data = {"devices": [{"ble_mac": "bc2a33601e57", "device": "VenusE 3.0", "firmware": 148}]}

    hass = Hass()

    class CE:
        def async_update_entry(self, entry, data): entry.data = data
    hass.config_entries = CE()

    class Reg:
        def async_get_device(self, identifiers): return None
    hass.dev_reg = Reg()
    c = co.MarstekDataUpdateCoordinator(hass, api, "VenusE 3.0", 148, "VenusE 3.0", 120, Entry(), "bc2a33601e57")
    run(c)
    assert "identity_bc2a33601e57" in ir.CREATED
    api.device = {"device": "VenusE 3.0", "ver": 151, "ble_mac": "bc2a33601e57"}
    c._store_device_info({}, api.device)
    assert "identity_bc2a33601e57" not in ir.CREATED
    assert Entry.data["devices"][0]["firmware"] == 151 or c.firmware_version == 151


def test_aggregates_exclude_stale_and_counters_monotonic():
    class Entry:
        entry_id = "e1"
        options = {}

    m = co.MarstekMultiDeviceCoordinator(Hass(), [{"ble_mac": "a"}, {"ble_mac": "b"}], 120, Entry())
    a = make(FakeApi(ES, BAT), "a")
    b = make(FakeApi({**ES, "ongrid_power": -2489, "total_grid_input_energy": 5000}, BAT), "b")
    m.device_coordinators = {"a": a, "b": b}
    for c in (a, b):
        run(c)
    agg = m._calculate_aggregates()
    assert agg["total_grid_import"] == 7000
    assert agg["total_battery_power"] == -312 + 2489
    assert agg["combined_state"] == "conflicting"
    assert agg["total_rated_capacity"] == 10240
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


def test_publish_keeps_schedule():
    c = make(FakeApi(ES, BAT))
    c.async_set_updated_data({"x": 1})
    assert c.data == {"x": 1} and c.notified == 1 and c.last_update_success


def test_identity_warned_once(caplog):
    import logging
    api = FakeApi(ES, BAT, device={"device": "VenusE 3.0", "ver": 148, "ble_mac": "9030d61e4dac"})

    class Entry:
        entry_id = "e2"
        options = {}
        data = {"devices": [{"ble_mac": "bc2a33601e57", "device": "VenusE 3.0", "firmware": 148}]}

    hass = Hass()
    c = co.MarstekDataUpdateCoordinator(hass, api, "VenusE 3.0", 148, "VenusE 3.0", 120, Entry(), "bc2a33601e57")
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            c._check_identity(api.device)
    assert sum("answers with MAC" in r.message for r in caplog.records) == 1
