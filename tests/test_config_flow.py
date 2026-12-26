"""Options flow: battery list edits (edit IP, add, rename, remove) store the same data."""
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


@pytest.fixture
def flow_hass(full_hass, monkeypatch):
    monkeypatch.setattr(cf, "MarstekUDPClient", FakeClient)

    async def no_discovery(self):
        self._discovered_devices = []

    monkeypatch.setattr(cf.OptionsFlow, "_async_discover_devices", no_discovery)
    return full_hass


async def _options(hass, entry, *steps):
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    for user_input in steps:
        result = await flow.async_configure(result["flow_id"], user_input)
    await hass.async_block_till_done()
    return result


async def test_edit_ip_of_one_battery_in_a_list(flow_hass):
    hass = flow_hass
    entry = await setup_entry(hass, {"devices": DEVICES})
    FakeClient.answers["192.0.2.9"] = FakeClient.answers["192.0.2.2"]
    await _options(hass, entry, {"action": "edit_device_ip"}, {"device": 1},
                   {"host": "192.0.2.9", "port": 30000})
    assert entry.data == {"devices": [DEVICES[0], {**DEVICES[1], "host": "192.0.2.9"}]}


async def test_edit_ip_refused_for_another_battery(flow_hass):
    hass = flow_hass
    entry = await setup_entry(hass, {"devices": DEVICES})
    FakeClient.answers["192.0.2.8"] = FakeClient.answers["192.0.2.1"]
    result = await _options(hass, entry, {"action": "edit_device_ip"}, {"device": 1},
                            {"host": "192.0.2.8", "port": 30000})
    assert result["errors"] == {"base": "mac_mismatch"}
    assert entry.data == {"devices": DEVICES}


async def test_edit_ip_of_a_one_battery_entry(flow_hass):
    hass = flow_hass
    entry = await setup_entry(hass, SINGLE)
    FakeClient.answers["192.0.2.9"] = {**FakeClient.answers["192.0.2.1"], "ver": 152}
    await _options(hass, entry, {"action": "edit_device_ip"}, {"host": "192.0.2.9", "port": 30000})
    assert entry.data == {**SINGLE, "host": "192.0.2.9", "firmware": 152}


async def test_add_battery_manually(flow_hass):
    hass = flow_hass
    entry = await setup_entry(hass, {"devices": DEVICES})
    FakeClient.answers["192.0.2.3"] = {"device": "VenusE 3.0", "ver": 150,
                                       "ble_mac": "bc2a33000003", "wifi_mac": "60cf84000003"}
    await _options(hass, entry, {"action": "add_device"}, {"device": "manual"},
                   {"host": "192.0.2.3", "port": 30000})
    assert entry.data["devices"] == DEVICES + [
        {"host": "192.0.2.3", "port": 30000, "wifi_mac": "60cf84000003",
         "ble_mac": "bc2a33000003", "device": "VenusE 3.0", "firmware": 150}
    ]
    # The same battery again is refused.
    FakeClient.answers["192.0.2.4"] = FakeClient.answers["192.0.2.3"]
    result = await _options(hass, entry, {"action": "add_device"}, {"device": "manual"},
                            {"host": "192.0.2.4", "port": 30000})
    assert result["errors"] == {"base": "device_already_configured"}
    assert len(entry.data["devices"]) == 3


async def test_rename_and_remove_battery(flow_hass):
    hass = flow_hass
    entry = await setup_entry(hass, {"devices": DEVICES})
    await _options(hass, entry, {"action": "rename_device"}, {"device": 1, "name": "Salon"})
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
    await _options(hass, entry, {"action": "remove_device"}, {"device": 0})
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
