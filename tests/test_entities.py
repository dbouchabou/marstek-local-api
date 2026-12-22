"""Entity descriptions (point 6)."""
from homeassistant.const import EntityCategory

from custom_components.marstek_local_api import binary_sensor as bs
from custom_components.marstek_local_api import sensor as se

SENSORS = {d.key: d for d in se.SENSOR_TYPES + se.PV_SENSOR_TYPES}
BINARY = {d.key: d for d in bs.BINARY_SENSOR_TYPES}

DIAG_ENABLED = {"wifi_rssi", "firmware_version", "last_message_received"}
DIAG_DISABLED = {"wifi_ssid", "wifi_ip", "wifi_gateway", "wifi_subnet", "wifi_dns",
                 "device_model", "ble_mac", "wifi_mac", "device_ip"}


def test_removed_sensors():
    assert "ct_parse_state" not in SENSORS
    assert "battery_discharge_flag" not in SENSORS


def test_diagnostic_sensors():
    for key in DIAG_ENABLED | DIAG_DISABLED:
        assert SENSORS[key].entity_category == EntityCategory.DIAGNOSTIC, key
        assert SENSORS[key].entity_registry_enabled_default is (key in DIAG_ENABLED), key
    for key, description in SENSORS.items():
        if key not in DIAG_ENABLED | DIAG_DISABLED:
            assert description.entity_category is None, key
            assert description.entity_registry_enabled_default, key


def test_binary_sensors():
    ble = BINARY["bluetooth_connected"]
    assert ble.entity_category == EntityCategory.DIAGNOSTIC
    assert ble.entity_registry_enabled_default is False
    assert BINARY["charging_enabled"].device_class is None
    assert {k: d.category for k, d in BINARY.items()} == {
        "charging_enabled": "battery",
        "discharging_enabled": "battery",
        "bluetooth_connected": "ble",
        "ct_connected": "em",
        "reachable": None,  # from the coordinator, no data category
    }
    for key in ("charging_enabled", "discharging_enabled", "ct_connected"):
        assert BINARY[key].entity_category is None
        assert BINARY[key].entity_registry_enabled_default


def test_every_declared_category_is_polled_or_static():
    """No dead category: system entities read the system data, not a battery category."""
    from custom_components.marstek_local_api import coordinator as co

    assert all(d.category is None for d in se.AGGREGATE_SENSOR_TYPES)
    known = set(co.CATEGORY_TIERS) | co.STATIC_CATEGORIES
    for description in (*SENSORS.values(), *BINARY.values()):
        assert description.category in known or description.coordinator_fn, description.key
    assert co.STATIC_CATEGORIES == {"device", "wifi", "ble", "_diagnostic"}
