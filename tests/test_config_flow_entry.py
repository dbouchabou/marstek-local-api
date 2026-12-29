"""Config flow (discovery, manual, DHCP): every path creates the right entry, once."""
import pytest
from homeassistant import config_entries
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from custom_components.marstek_local_api.const import DOMAIN
from fakes import FakeClient, setup_entry

DEVICES = [
    {"host": f"192.0.2.{i}", "port": 30000, "wifi_mac": f"60cf8400000{i}",
     "ble_mac": f"bc2a3300000{i}", "device": "VenusE 3.0", "firmware": 151}
    for i in (1, 2, 3)
]
A, B, C = DEVICES
ALL_MACS = "_".join(d["ble_mac"] for d in DEVICES)
NEW_IP = "192.0.2.50"


@pytest.fixture
def batteries(full_hass):
    """Three batteries on the network, none configured."""
    for d in DEVICES:
        answers(d["host"], d)
    FakeClient.discovered = [d["host"] for d in DEVICES]
    return full_hass


def answers(host, device):
    """This battery now answers at that address."""
    FakeClient.answers[host] = {
        "device": device["device"], "ver": device["firmware"],
        "ble_mac": device["ble_mac"], "wifi_mac": device["wifi_mac"],
    }


async def _user(hass, *steps):
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": "user"})
    for user_input in steps:
        result = await flow.async_configure(result["flow_id"], user_input)
    await hass.async_block_till_done(wait_background_tasks=True)
    return result


async def _dhcp(hass, host, mac):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "dhcp"},
        data=DhcpServiceInfo(ip=host, hostname="venus", macaddress=mac),
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    return result


def _manual(host):
    return {"device": "manual"}, {"host": host, "port": 30000}


# ---- creation ---------------------------------------------------------------

async def test_add_all_discovered(batteries):
    result = await _user(batteries, {"device": "__all__"})
    assert (result["type"], result["title"]) == ("create_entry", "Marstek System (3 batteries)")
    assert result["data"] == {"devices": DEVICES}
    assert result["result"].unique_id == ALL_MACS


async def test_add_one_discovered(batteries):
    result = await _user(batteries, {"device": B["ble_mac"]})
    assert (result["title"], result["data"]) == ("VenusE 3.0 (192.0.2.2)", B)
    assert result["result"].unique_id == B["ble_mac"]


async def test_add_manually(batteries):
    result = await _user(batteries, {"device": "manual"}, {"host": " 192.0.2.1 ", "port": 30000})
    assert (result["title"], result["data"]) == ("VenusE 3.0 (bc2a33000001)", A)


async def test_manual_form_without_discovery(batteries):
    FakeClient.discovered = []
    result = await _user(batteries)
    assert (result["type"], result["step_id"]) == ("form", "manual")


async def test_manual_errors(batteries):
    """Blank host: no broadcast that any battery would answer."""
    FakeClient.silent_at_start = {"192.0.2.1"}
    before = len(FakeClient.instances)
    result = await _user(batteries, {"device": "manual"}, {"host": " ", "port": 30000})
    assert result["errors"] == {"base": "cannot_connect"}
    assert len(FakeClient.instances) == before + 1  # the discovery only
    result = await _user(batteries, *_manual("192.0.2.1"))
    assert result["errors"] == {"base": "cannot_connect"}
    FakeClient.no_socket = {"192.0.2.2"}
    result = await _user(batteries, *_manual("192.0.2.2"))
    assert result["errors"] == {"base": "unknown"}


@pytest.mark.parametrize("address", [{"port": 30000}, {"host": "192.0.2.1", "port": 70000}])
async def test_invalid_address_refused_by_the_form(batteries, address):
    from homeassistant.data_entry_flow import InvalidData

    with pytest.raises(InvalidData):
        await _user(batteries, {"device": "manual"}, address)


async def test_dhcp_new_battery(batteries):
    result = await _dhcp(batteries, A["host"], A["wifi_mac"])
    assert (result["type"], result["step_id"]) == ("form", "discovery_confirm")
    assert result["description_placeholders"] == {"name": "VenusE 3.0 (bc2a33000001)"}
    result = await batteries.config_entries.flow.async_configure(result["flow_id"], {})
    assert (result["type"], result["data"]) == ("create_entry", A)


async def test_dhcp_unreachable(batteries):
    FakeClient.silent_at_start = {A["host"]}
    result = await _dhcp(batteries, A["host"], A["wifi_mac"])
    assert (result["type"], result["reason"]) == ("abort", "cannot_connect")


# ---- already configured -----------------------------------------------------

@pytest.mark.parametrize("data", [A, {"devices": DEVICES}], ids=["one", "system"])
async def test_configured_battery_never_added_twice(batteries, caplog, data):
    """One-battery entry or battery of a list: refused by the four paths."""
    hass = batteries
    await setup_entry(hass, data, unique_id="other")
    clients = len(FakeClient.instances)
    result = await _dhcp(hass, A["host"], A["wifi_mac"])
    assert (result["type"], result["reason"]) == ("abort", "already_configured")
    assert len(FakeClient.instances) == clients  # nothing sent to a known battery
    result = await _user(hass, *_manual(A["host"])) if data is A else (
        await _user(hass, {"host": A["host"], "port": 30000})  # nothing new: manual form
    )
    assert (result["type"], result["reason"]) == ("abort", "already_configured")
    result = await _user(hass)
    if data is A:  # the two others only
        assert list(result["data_schema"].schema["device"].container) == [
            "__all__", B["ble_mac"], C["ble_mac"], "manual",
        ]
    else:
        assert result["step_id"] == "manual"
    assert "Unexpected" not in caplog.text


async def test_battery_configured_while_the_form_is_open(batteries):
    hass = batteries
    flow = hass.config_entries.flow
    listed = await flow.async_init(DOMAIN, context={"source": "user"})
    await setup_entry(hass, {"devices": DEVICES})
    result = await flow.async_configure(listed["flow_id"], {"device": A["ble_mac"]})
    assert (result["type"], result["reason"]) == ("abort", "already_configured")


async def test_replaced_battery_under_its_former_mac_is_known(batteries):
    """Configured with the MAC of the battery it replaced: known by its address."""
    hass = batteries
    former = {**A, "ble_mac": "bc2a330000ff", "wifi_mac": "60cf840000ff"}
    entry = await setup_entry(hass, {"devices": [former, B]})
    answers(A["host"], A)
    result = await _dhcp(hass, A["host"], A["wifi_mac"])
    assert (result["type"], result["reason"]) == ("abort", "already_configured")
    assert entry.data == {"devices": [former, B]}


async def test_ignored_battery_can_be_added_by_the_user_only(batteries):
    hass = batteries
    pending = await _dhcp(hass, A["host"], A["wifi_mac"])
    await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_IGNORE},
        data={"unique_id": A["ble_mac"], "title": pending["description_placeholders"]["name"]},
    )
    result = await _dhcp(hass, A["host"], A["wifi_mac"])
    assert (result["type"], result["reason"]) == ("abort", "already_configured")
    assert (await _user(hass, *_manual(A["host"])))["type"] == "create_entry"


# ---- DHCP: new address of a configured battery ------------------------------

@pytest.mark.parametrize("data", [A, {"devices": DEVICES}], ids=["one", "system"])
async def test_dhcp_updates_the_address(batteries, caplog, data):
    hass = batteries
    entry = await setup_entry(hass, data, unique_id=A["ble_mac"])
    answers(NEW_IP, A)
    clients = len(FakeClient.instances)
    result = await _dhcp(hass, NEW_IP, A["wifi_mac"])
    assert (result["type"], result["reason"]) == ("abort", "already_configured")
    moved = {**A, "host": NEW_IP}
    assert entry.data == (moved if data is A else {"devices": [moved, B, C]})
    # One client to identify the battery, then one reload.
    assert len(FakeClient.instances) == clients + 1 + (1 if data is A else 3)
    assert "Unexpected" not in caplog.text and "update listener" not in caplog.text


async def test_dhcp_swapped_addresses(batteries):
    hass = batteries
    entry = await setup_entry(hass, {"devices": DEVICES})
    answers(A["host"], B)
    answers(B["host"], A)
    for host, device in ((B["host"], A), (A["host"], B)):
        assert (await _dhcp(hass, host, device["wifi_mac"]))["reason"] == "already_configured"
    assert entry.data == {"devices": [{**A, "host": B["host"]}, {**B, "host": A["host"]}, C]}


async def test_dhcp_unknown_wifi_mac_at_a_configured_address(batteries):
    """Only the answer tells which battery is at that address."""
    hass = batteries
    former = {**A, "wifi_mac": None}
    entry = await setup_entry(hass, {"devices": [former, B]})
    answers(B["host"], A)
    assert (await _dhcp(hass, B["host"], A["wifi_mac"]))["reason"] == "already_configured"
    assert entry.data == {"devices": [{**former, "host": B["host"]}, {**B, "host": A["host"]}]}


# ---- pending DHCP card ------------------------------------------------------

@pytest.mark.parametrize("steps", [_manual(A["host"]), ({"device": A["ble_mac"]},)])
async def test_pending_dhcp_card_does_not_block_the_user(batteries, steps):
    hass = batteries
    card = await _dhcp(hass, A["host"], A["wifi_mac"])
    again = await _dhcp(hass, A["host"], A["wifi_mac"])
    assert (again["type"], again["reason"]) == ("abort", "already_in_progress")
    assert (await _user(hass, *steps))["type"] == "create_entry"
    assert card["flow_id"] not in {f["flow_id"] for f in hass.config_entries.flow.async_progress()}


async def test_dhcp_card_confirmed_after_the_system_was_added(batteries):
    hass = batteries
    card = await _dhcp(hass, A["host"], A["wifi_mac"])
    await _user(hass, {"device": "__all__"})
    result = await hass.config_entries.flow.async_configure(card["flow_id"], {})
    assert (result["type"], result["reason"]) == ("abort", "already_configured")
