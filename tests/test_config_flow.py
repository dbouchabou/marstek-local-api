"""Options flow: battery list edits (edit IP, add, rename, remove) store the same data."""
import json
from pathlib import Path

import pytest
from homeassistant.helpers import device_registry as dr

from custom_components.marstek_local_api import config_flow as cf
from fakes import FakeClient, device_id_of, setup_entry

DEVICES = [
    {"host": f"192.0.2.{i}", "port": 30000, "wifi_mac": f"60cf8400000{i}",
     "ble_mac": f"bc2a3300000{i}", "device": "VenusE 3.0", "firmware": 151}
    for i in (1, 2)
]
SINGLE = dict(DEVICES[0])


async def _options(hass, entry, *steps):
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    for user_input in steps:
        result = await flow.async_configure(result["flow_id"], user_input)
    await hass.async_block_till_done()
    return result


async def test_edit_ip_of_one_battery_in_a_list(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, {"devices": DEVICES})
    FakeClient.answers["192.0.2.9"] = FakeClient.answers["192.0.2.2"]
    await _options(hass, entry, {"next_step_id": "edit_device_ip"}, {"device": 1},
                   {"host": "192.0.2.9", "port": 30000})
    assert entry.data == {"devices": [DEVICES[0], {**DEVICES[1], "host": "192.0.2.9"}]}


async def test_edit_ip_refused_for_another_battery(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, {"devices": DEVICES})
    FakeClient.answers["192.0.2.8"] = FakeClient.answers["192.0.2.1"]
    result = await _options(hass, entry, {"next_step_id": "edit_device_ip"}, {"device": 1},
                            {"host": "192.0.2.8", "port": 30000})
    assert result["errors"] == {"base": "mac_mismatch"}
    assert entry.data == {"devices": DEVICES}


async def test_edit_ip_of_a_one_battery_entry(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, SINGLE)
    FakeClient.answers["192.0.2.9"] = {**FakeClient.answers["192.0.2.1"], "ver": 152}
    await _options(hass, entry, {"next_step_id": "edit_device_ip"}, {"host": "192.0.2.9", "port": 30000})
    assert entry.data == {**SINGLE, "host": "192.0.2.9", "firmware": 152}


async def test_add_battery_manually(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, {"devices": DEVICES})
    FakeClient.answers["192.0.2.3"] = {"device": "VenusE 3.0", "ver": 150,
                                       "ble_mac": "bc2a33000003", "wifi_mac": "60cf84000003"}
    await _options(hass, entry, {"next_step_id": "add_device"}, {"device": "manual"},
                   {"host": "192.0.2.3", "port": 30000})
    assert entry.data["devices"] == DEVICES + [
        {"host": "192.0.2.3", "port": 30000, "wifi_mac": "60cf84000003",
         "ble_mac": "bc2a33000003", "device": "VenusE 3.0", "firmware": 150}
    ]
    # The same battery again is refused.
    FakeClient.answers["192.0.2.4"] = FakeClient.answers["192.0.2.3"]
    result = await _options(hass, entry, {"next_step_id": "add_device"}, {"device": "manual"},
                            {"host": "192.0.2.4", "port": 30000})
    assert result["errors"] == {"base": "device_already_configured"}
    assert len(entry.data["devices"]) == 3


async def test_rename_and_remove_battery(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, {"devices": DEVICES})
    await _options(hass, entry, {"next_step_id": "rename_device"}, {"device": 1, "name": "Salon"})
    # The name has its own field; "device" stays the model.
    renamed = {**DEVICES[1], "name": "Salon"}
    assert entry.data == {"devices": [DEVICES[0], renamed]}
    await hass.async_block_till_done(wait_background_tasks=True)
    battery = entry.runtime_data.coordinator.device_coordinators["bc2a33000002"]
    battery._update_device_version({"device": "VenusE 3.0", "ver": 152})  # keeps the name
    renamed["firmware"] = 152
    assert entry.data == {"devices": [DEVICES[0], renamed]}
    FakeClient.answers["192.0.2.2"]["ver"] = 152
    device = dr.async_get(hass).async_get(device_id_of(hass, "bc2a33000002"))
    assert (device.name, device.model) == ("Salon", "VenusE 3.0")
    await _options(hass, entry, {"next_step_id": "remove_device"}, {"device": 0})
    assert entry.data == {"devices": [renamed]}


@pytest.mark.parametrize("fails", [False, True])
async def test_discovery_client_closed_once(hass, monkeypatch, fails):
    """One discovery function for the config and options flows: its client is
    closed exactly once, an error gives no device."""
    clients = []

    class Client:
        def __init__(self, hass, host=None, remote_port=30000, **_kwargs):
            self.disconnects = 0
            clients.append(self)

        async def connect(self):
            return None

        async def discover_devices(self):
            if fails:
                raise OSError("no network")
            return [{"name": "VenusE 3.0", "ip": "192.0.2.1", "mac": "aa"}]

        async def disconnect(self):
            self.disconnects += 1

    monkeypatch.setattr(cf, "MarstekUDPClient", Client)
    devices = await cf.discover_batteries(hass)
    assert devices == ([] if fails else [{"name": "VenusE 3.0", "ip": "192.0.2.1", "mac": "aa"}])
    assert [c.disconnects for c in clients] == [1]


# ---- options ----------------------------------------------------------------

async def test_each_option_saved_the_others_kept(full_hass):
    hass = full_hass
    options = {"scan_interval": 120, "request_delay": 3.0, "poll_em": True, "poll_mode": True}
    entry = await setup_entry(hass, {"devices": DEVICES}, options=options)
    for step, values in (
        ("scan_interval", {"scan_interval": 60}),
        ("request_delay", {"request_delay": 1.5}),
        ("max_failures", {"max_failures": 5}),
        ("poll_settings", {"poll_mode": False, "poll_em": False}),
    ):
        clients = len(FakeClient.instances)
        await _options(hass, entry, {"next_step_id": step}, values)
        options = {**options, **values}
        assert entry.options == options
        assert len(FakeClient.instances) == clients + 2  # one reload
    # An action on the batteries keeps the options.
    await _options(hass, entry, {"next_step_id": "rename_device"}, {"device": 0, "name": "Bureau"})
    assert entry.options == options


async def test_menu_offers_battery_actions_to_lists_only(full_hass):
    entry = await setup_entry(full_hass, SINGLE)
    common = ["scan_interval", "request_delay", "max_failures", "poll_settings",
              "edit_device_ip", "replace_device"]
    assert (await _options(full_hass, entry))["menu_options"] == common
    entry = await setup_entry(full_hass, {"devices": [DEVICES[1]]}, unique_id="list")
    result = await _options(full_hass, entry)
    assert result["menu_options"] == [*common, "rename_device", "remove_device", "add_device"]


async def test_add_discovered_battery(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, {"devices": DEVICES})
    third = {**DEVICES[0], "host": "192.0.2.3", "ble_mac": "bc2a33000003", "wifi_mac": "60cf84000003"}
    FakeClient.answers["192.0.2.3"] = {"device": "VenusE 3.0", "ver": 151,
                                       "ble_mac": "bc2a33000003", "wifi_mac": "60cf84000003"}
    FakeClient.discovered = ["192.0.2.1", "192.0.2.3"]
    result = await _options(hass, entry, {"next_step_id": "add_device"})
    assert list(result["data_schema"].schema["device"].container) == ["bc2a33000003", "manual"]
    await _options(hass, entry, {"next_step_id": "add_device"}, {"device": "bc2a33000003"})
    assert entry.data == {"devices": [*DEVICES, third]}


async def test_add_battery_known_by_its_wifi_mac_or_in_another_entry(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, {"devices": [{**DEVICES[0], "ble_mac": None}]})
    await setup_entry(hass, DEVICES[1], unique_id="one")
    FakeClient.answers["192.0.2.8"] = {**FakeClient.answers["192.0.2.1"], "ble_mac": "bc2a33000001"}
    FakeClient.answers["192.0.2.9"] = FakeClient.answers["192.0.2.2"]
    for host in ("192.0.2.8", "192.0.2.9"):
        result = await _options(hass, entry, {"next_step_id": "add_device"}, {"device": "manual"},
                                {"host": host, "port": 30000})
        assert result["errors"] == {"base": "device_already_configured"}


async def test_edit_ip_unchanged_or_used_by_another_battery(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, {"devices": DEVICES})
    clients = len(FakeClient.instances)
    result = await _options(hass, entry, {"next_step_id": "edit_device_ip"}, {"device": 0},
                            {"host": "192.0.2.1", "port": 30000})
    assert result["type"] == "create_entry" and len(FakeClient.instances) == clients
    result = await _options(hass, entry, {"next_step_id": "edit_device_ip"}, {"device": 0},
                            {"host": "192.0.2.2", "port": 30000})
    assert result["errors"] == {"host": "host_already_configured"}
    assert entry.data == {"devices": DEVICES}


async def test_edit_ip_repairs_swapped_addresses(full_hass):
    """The router swapped two batteries: one edit gives both their address."""
    hass = full_hass
    entry = await setup_entry(hass, {"devices": DEVICES})
    answers = FakeClient.answers
    answers["192.0.2.1"], answers["192.0.2.2"] = answers["192.0.2.2"], answers["192.0.2.1"]
    result = await _options(hass, entry, {"next_step_id": "edit_device_ip"}, {"device": 0},
                            {"host": "192.0.2.2", "port": 30000})
    assert result["type"] == "create_entry"
    assert entry.data == {"devices": [{**DEVICES[0], "host": "192.0.2.2"},
                                      {**DEVICES[1], "host": "192.0.2.1"}]}


async def test_rename_and_remove_refusals(full_hass):
    hass = full_hass
    entry = await setup_entry(hass, {"devices": [DEVICES[0]]})
    result = await _options(hass, entry, {"next_step_id": "rename_device"}, {"device": 0, "name": " "})
    assert result["errors"] == {"name": "invalid_name"}
    result = await _options(hass, entry, {"next_step_id": "remove_device"}, {"device": 0})
    assert result["errors"] == {"base": "cannot_remove_last_device"}
    assert entry.data == {"devices": [DEVICES[0]]}


# ---- texts ------------------------------------------------------------------

def _leaves(node, path=""):
    if not isinstance(node, dict):
        return {path}
    return {leaf for key, value in node.items() for leaf in _leaves(value, f"{path}/{key}")}


def test_texts_complete_in_every_language():
    folder = Path(cf.__file__).parent
    strings, en, fr = (
        json.loads((folder / name).read_text())
        for name in ("strings.json", "translations/en.json", "translations/fr.json")
    )
    assert strings == en and _leaves(fr) == _leaves(en)
    steps = {name.removeprefix("async_step_") for name in vars(cf.OptionsFlow) if "_step_" in name}
    assert set(en["options"]["step"]) == steps
    assert set(en["options"]["step"]["init"]["menu_options"]) == {
        "scan_interval", "request_delay", "max_failures", "poll_settings",
        "edit_device_ip", "replace_device", "rename_device", "remove_device", "add_device",
    }
    assert set(en["config"]["abort"]) == {
        "already_configured", "already_in_progress", "cannot_connect", "unknown",
    }
