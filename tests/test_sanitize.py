import time

from custom_components.marstek_local_api import sanitize as s

T0 = 1_000_000.0


def test_gauge_spike_replaced_by_last_valid():
    p = s.PayloadSanitizer("t")
    assert p.sanitize("battery", {"bat_temp": 24.0}, T0)["bat_temp"] == 24.0
    out = p.sanitize("battery", {"bat_temp": 53689047632}, T0 + 120)
    assert out["bat_temp"] == 24.0
    assert p.rejected["battery.bat_temp"] == 1


def test_gauge_spike_without_history_is_removed():
    p = s.PayloadSanitizer("t")
    assert "a_power" not in p.sanitize("em", {"a_power": 4294967295226}, T0)


def test_power16_wrap_decoded():
    p = s.PayloadSanitizer("t")
    out = p.sanitize("es", {"offgrid_power": 65526, "ongrid_power": -2489}, T0)
    assert out["offgrid_power"] == -10
    assert out["ongrid_power"] == -2489


def test_capacity_bounded_by_rated():
    p = s.PayloadSanitizer("t")
    out = p.sanitize("battery", {"rated_capacity": 5120, "bat_capacity": 5369076685.12}, T0)
    assert "bat_capacity" not in out
    out = p.sanitize("battery", {"rated_capacity": 5120, "bat_capacity": 2560}, T0 + 1)
    assert out["bat_capacity"] == 2560
    # rated itself corrupted: falls back on last valid rated
    out = p.sanitize("battery", {"rated_capacity": 0, "bat_capacity": 3000}, T0 + 2)
    assert out["rated_capacity"] == 5120 and out["bat_capacity"] == 3000


def test_counter_spike_and_negative_rejected():
    p = s.PayloadSanitizer("t")
    assert p.sanitize("es", {"total_grid_input_energy": 300000}, T0)["total_grid_input_energy"] == 300000
    for i, bad in enumerate([42949674060834, 300100 - 4294967295, 300100 + 4294967295]):
        out = p.sanitize("es", {"total_grid_input_energy": bad}, T0 + 120 * (i + 1))
        assert out["total_grid_input_energy"] == 300000
    out = p.sanitize("es", {"total_grid_input_energy": 300150}, T0 + 600)
    assert out["total_grid_input_energy"] == 300150


def test_counter_reset_accepted_after_three_readings():
    p = s.PayloadSanitizer("t")
    p.sanitize("es", {"total_grid_output_energy": 800000}, T0)
    seen = [p.sanitize("es", {"total_grid_output_energy": v}, T0 + 120 * i)["total_grid_output_energy"]
            for i, v in enumerate([0, 10, 20, 30], start=1)]
    assert seen == [800000, 800000, 20, 30]
    assert p.resets_accepted["total_grid_output_energy"] == 1


def test_isolated_low_glitch_does_not_reset():
    p = s.PayloadSanitizer("t")
    p.sanitize("es", {"total_grid_output_energy": 800000}, T0)
    vals = [5, 800010, 3, 800020, 800030]
    seen = [p.sanitize("es", {"total_grid_output_energy": v}, T0 + 120 * i)["total_grid_output_energy"]
            for i, v in enumerate(vals, start=1)]
    assert seen == [800000, 800010, 800010, 800020, 800030]


def test_counter_persistence_roundtrip():
    p = s.PayloadSanitizer("t")
    p.sanitize("es", {"total_grid_output_energy": 1000, "ongrid_power": 5}, T0)
    state = p.export_state()
    assert state == {"es": {"total_grid_output_energy": {"v": 1000.0, "t": T0}}}
    q = s.PayloadSanitizer("t")
    q.load_state(state)
    assert q.sanitize("es", {"total_grid_output_energy": 4294968295}, T0 + 60)["total_grid_output_energy"] == 1000


def test_derive_battery_power_and_state():
    assert s.derive_battery_power({"ongrid_power": 312, "offgrid_power": 0}) == -312
    assert s.derive_battery_power({"ongrid_power": -2489}) == 2489
    assert s.derive_battery_power({}) is None
    assert s.battery_state(2489) == "charging"
    assert s.battery_state(-312) == "discharging"
    assert s.battery_state(-5) == "idle"
    assert s.battery_state(None) is None


def test_system_counters_waits_for_all_then_accumulates():
    c = s.SystemCounters(["a", "b", "c"])
    c.update("x", "a", 100)
    c.update("x", "b", 200)
    assert c.total("x") is None
    c.update("x", "c", 300)
    assert c.total("x") == 600
    c.update("x", "a", 110)          # +10
    c.update("x", "b", 0)            # reset accepted upstream: +0
    c.update("x", "b", 5)            # +5
    assert c.total("x") == 615
    # missing device adds nothing, total never decreases
    c.update("x", "c", None)
    assert c.total("x") == 615


def test_system_counters_persistence_and_grace():
    c = s.SystemCounters(["a", "b"])
    c.update("x", "a", 100)
    c.update("x", "b", 50)
    d = s.SystemCounters(["a", "b"])
    d.load_state(c.export_state())
    d.update("x", "a", 120)
    # The saved total may lag behind (abrupt stop): unknown until "b" adds
    # its growth since the save, so it never goes back.
    assert d.total("x") is None
    d.update("x", "b", 50)
    assert d.total("x") == 170
    e = s.SystemCounters(["a", "b"], grace=0)
    e._started = time.time() - 10
    e.update("x", "a", 100)
    assert e.total("x") == 100


def test_unknown_category_and_non_numbers():
    p = s.PayloadSanitizer("t")
    assert p.sanitize("wifi", {"rssi": -45}, T0) == {"rssi": -45}
    out = p.sanitize("battery", {"soc": "abc", "charg_flag": True}, T0)
    assert "soc" not in out and out["charg_flag"] is True
    assert p.sanitize("battery", {"soc": "42"}, T0)["soc"] == 42.0


def test_available_capacity_shared_by_sensor_and_system():
    from custom_components.marstek_local_api import sensor as se

    assert s.available_capacity_wh(26, 5120) == 3788.8
    assert s.available_capacity_wh(None, 5120) is None
    assert s.available_capacity_wh("x", 5120) is None
    assert se._available_capacity_kwh({"battery": {"soc": 26, "rated_capacity": 5120}}) == 3.7888
