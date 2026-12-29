"""Options "Replace a battery": the new battery takes the identity of the old one.

Real registries and storage of Home Assistant. Case of the Salon battery:
configured under bc2a33601e57, its address answered by 9030d61e4dac.
"""
import asyncio
import json

import attr
import pytest
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import (
    area_registry as ar, device_registry as dr, entity_registry as er,
    issue_registry as ir, label_registry as lr,
)

import custom_components.marstek_local_api as integration
from custom_components.marstek_local_api import coordinator as co
from custom_components.marstek_local_api.const import DOMAIN
from conftest import _core
from fakes import FakeClient, device_id_of, setup_entry


def _battery(i, ble_mac, wifi_mac, **more):
    return {"host": f"192.0.2.{i}", "port": 30000, "wifi_mac": wifi_mac, "ble_mac": ble_mac,
            "device": "VenusE 3.0", "firmware": 151, **more}


OLD, NEW = "bc2a33601e57", "9030d61e4dac"
BUREAU = _battery(1, "bc2a33600001", "60cf84000001")
SALON = _battery(2, OLD, "60cf84000002", name="Salon")
CELLIER = _battery(3, "bc2a33900003", "60cf84000003")
THREE = {"devices": [BUREAU, SALON, CELLIER]}
MACS = [device["ble_mac"] for device in THREE["devices"]]
ANSWER = {"device": "VenusE 3.0", "ver": 155, "ble_mac": NEW, "wifi_mac": "9030d61e4dad"}
IN_PLACE = {"host": SALON["host"], "port": 30000}
OPTIONS = {"scan_interval": 60, "poll_em": False}


def _system(macs):
    return "_".join(sorted(macs))


async def _setup(hass, data=THREE):
    macs = [device["ble_mac"] for device in data.get("devices", [data])]
    return await setup_entry(hass, data, options=OPTIONS, unique_id=_system(macs))


async def _replace(hass, entry, address=IN_PLACE, battery=1):
    """Go through the forms; ``battery`` None: one-battery entry."""
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    choice = [] if battery is None else [{"device": battery}]
    for user_input in ({"next_step_id": "replace_device"}, *choice, address):
        result = await flow.async_configure(result["flow_id"], user_input)
    await hass.async_block_till_done(wait_background_tasks=True)
    return result


def _registries(hass, entry):
    """Everything the registries hold for this entry, but dates."""
    ignored = {"modified_at", "previous_unique_id"}

    def content(item):
        return {field.name: getattr(item, field.name) for field in attr.fields(type(item))
                if field.name not in ignored and not field.name.startswith("_")}

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    return (
        {device.id: content(device) for device in devices},
        {entity.entity_id: content(entity) for entity in entities},
    )


def _kept(registries):
    """What a replacement must keep: all but the identities and what the battery tells."""
    devices, entities = registries
    told = {"identifiers", "sw_version", "name"}
    return (
        {key: {k: v for k, v in d.items() if k not in told} for key, d in devices.items()},
        {key: {k: v for k, v in e.items() if k != "unique_id"} for key, e in entities.items()},
    )


def _unique_ids(hass, entry):
    return {key: e["unique_id"] for key, e in _registries(hass, entry)[1].items()}


def _customise(hass, entry):
    """Names, areas, labels, renamed and disabled entities, for every battery."""
    area = ar.async_get(hass).async_get_or_create("Garage").id
    label = lr.async_get(hass).async_create("Batteries").label_id
    devices, entities = dr.async_get(hass), er.async_get(hass)
    for mac in MACS + [f"system_{_system(MACS)}"]:
        devices.async_update_device(
            device_id_of(hass, mac), name_by_user=f"Ma {mac}", area_id=area, labels={label}
        )
    for mac in MACS:
        soc = entities.async_get_entity_id("sensor", DOMAIN, f"{mac}_battery_soc")
        entities.async_update_entity(
            soc, new_entity_id=f"sensor.soc_{mac}", name=f"Charge {mac}", labels={label},
            icon="mdi:battery",
        )
        entities.async_update_entity(
            entities.async_get_entity_id("sensor", DOMAIN, f"{mac}_battery_temperature"),
            disabled_by=er.RegistryEntryDisabler.USER,
        )
    power = entities.async_get_entity_id("sensor", DOMAIN, f"{_system(MACS)}_system_total_power")
    entities.async_update_entity(power, new_entity_id="sensor.puissance_totale")


def _issues(hass):
    return {issue_id for domain, issue_id in ir.async_get(hass).issues if domain == DOMAIN}


# ---- identities -------------------------------------------------------------

async def test_salon_replaced_at_the_same_address(full_hass):
    hass = full_hass
    entry = await _setup(hass)
    _customise(hass, entry)
    FakeClient.answers[SALON["host"]] = dict(ANSWER)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _issues(hass) == {f"identity_{OLD}"}
    before, unique_ids = _registries(hass, entry), _unique_ids(hass, entry)
    clients = len(FakeClient.instances)

    assert (await _replace(hass, entry))["type"] == "create_entry"

    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert len(FakeClient.instances) == clients + 1 + 3  # one identification, one reload
    after = _registries(hass, entry)
    assert _kept(after) == _kept(before)
    new_macs = [BUREAU["ble_mac"], NEW, CELLIER["ble_mac"]]
    assert _unique_ids(hass, entry) == {
        entity_id: unique_id.replace(_system(MACS), _system(new_macs)).replace(OLD, NEW)
        for entity_id, unique_id in unique_ids.items()
    }
    assert {i for d in after[0].values() for _, i in d["identifiers"]} == {
        *new_macs, f"system_{_system(new_macs)}",
    }
    assert after[0][device_id_of(hass, NEW)]["sw_version"] == "155"
    salon = {**SALON, "ble_mac": NEW, "wifi_mac": ANSWER["wifi_mac"], "firmware": 155}
    assert entry.data == {"devices": [BUREAU, salon, CELLIER]}
    assert entry.unique_id == _system(new_macs)
    assert entry.options == OPTIONS
    assert _issues(hass) == set()
    # Every enabled entity lives again, none was created or left behind.
    assert hass.states.get(f"sensor.soc_{OLD}").state == "26.0"
    assert not [s for s in hass.states.async_all() if s.attributes.get("restored")]


@pytest.mark.parametrize("index", [0, 1, 2])
async def test_any_battery_replaced_at_another_address(full_hass, index):
    """Whatever the place of its key in the system identifier (first: same prefix)."""
    hass = full_hass
    entry = await _setup(hass)
    before, unique_ids = _registries(hass, entry), _unique_ids(hass, entry)
    FakeClient.answers["192.0.2.9"] = dict(ANSWER)
    await _replace(hass, entry, {"host": "192.0.2.9", "port": 30001}, index)
    new_macs = [NEW if i == index else mac for i, mac in enumerate(MACS)]
    assert _kept(_registries(hass, entry)) == _kept(before)
    assert _unique_ids(hass, entry) == {
        entity_id: unique_id.replace(_system(MACS), _system(new_macs)).replace(MACS[index], NEW)
        for entity_id, unique_id in unique_ids.items()
    }
    device = entry.data["devices"][index]
    assert (device["host"], device["port"], device["ble_mac"]) == ("192.0.2.9", 30001, NEW)


async def test_key_starting_like_another_one(full_hass):
    """Keys "ab" and "ab_cd", and entities left by a former system "ab_x"."""
    hass = full_hass
    data = {"devices": [{**BUREAU, "ble_mac": "ab"}, {**CELLIER, "ble_mac": "ab_cd"}]}
    entry = await _setup(hass, data)
    entities = er.async_get(hass)
    left = entities.async_get_or_create(
        "sensor", DOMAIN, "ab_x_system_total_power", config_entry=entry
    ).entity_id
    before = _unique_ids(hass, entry)
    FakeClient.answers["192.0.2.9"] = dict(ANSWER)
    await _replace(hass, entry, {"host": "192.0.2.9", "port": 30000}, 0)
    after = _unique_ids(hass, entry)
    assert after.keys() == before.keys()
    assert after[left] == "ab_x_system_total_power"
    changed = {k for k in before if before[k] != after[k]}
    assert not any(before[k].startswith("ab_cd_") for k in changed)
    assert {after[k].split("_")[0] for k in changed} == {NEW}


async def test_one_battery_entry(full_hass):
    hass = full_hass
    entry = await _setup(hass, SALON)
    before = _registries(hass, entry)
    FakeClient.answers[SALON["host"]] = dict(ANSWER)
    assert (await _replace(hass, entry, battery=None))["type"] == "create_entry"
    assert _kept(_registries(hass, entry)) == _kept(before)
    assert all(u.startswith(f"{NEW}_") for u in _unique_ids(hass, entry).values())
    assert entry.data == {
        **SALON, "ble_mac": NEW, "wifi_mac": ANSWER["wifi_mac"], "firmware": 155,
    }
    assert entry.unique_id == NEW


async def test_controller_keeps_its_device_id(full_hass):
    """S.I.M.B.A commands by device_id and reads by entity_id: nothing to change."""
    hass = full_hass
    entry = await _setup(hass)
    device_id = device_id_of(hass, OLD)
    soc = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{OLD}_battery_soc")
    button = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{OLD}_auto_mode_button")
    FakeClient.answers["192.0.2.9"] = dict(ANSWER)
    await _replace(hass, entry, {"host": "192.0.2.9", "port": 30000})
    await hass.services.async_call(
        DOMAIN, "set_passive_mode", {"device_id": device_id, "power": -800, "duration": 300},
        blocking=True,
    )
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    commanded = [api for api in FakeClient.instances if api.set_calls]
    assert [api.host for api in commanded] == ["192.0.2.9"]
    assert [call["mode"] for call in commanded[0].set_calls] == ["Passive", "Auto"]
    assert hass.states.get(soc).state == "26.0"


# ---- counters ---------------------------------------------------------------

@pytest.fixture
def imported(monkeypatch):
    """Import counter (Wh) of the battery at each address, read by new clients."""
    counters = {}
    init = FakeClient.__init__

    def with_counter(self, hass, host=None, *args, **kwargs):
        init(self, hass, host, *args, **kwargs)
        if host in counters:
            self.values["es"]["total_grid_input_energy"] = counters[host]

    monkeypatch.setattr(FakeClient, "__init__", with_counter)
    return counters


async def _grow(hass, clock, wh):
    for api in FakeClient.instances[-3:]:
        api.values["es"]["total_grid_input_energy"] += wh
    await clock.advance(60)
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize("new_counter", [0, 150, 900_000])
@pytest.mark.parametrize("known_before", [False, True])
async def test_totals_without_jump(
    full_hass, clock, monkeypatch, tmp_path, imported, new_counter, known_before
):
    """New or used battery, already in this system before or not; save pending."""
    hass = full_hass
    monkeypatch.setattr(co, "STORAGE_SAVE_DELAY", 0.2)
    entry = await _setup(hass)
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{_system(MACS)}_system_total_grid_import"
    )
    await _grow(hass, clock, 400)
    if known_before:
        counters = entry.runtime_data.coordinator.system_counters
        counters.last["total_grid_input_energy"][NEW] = 10
    assert entry.runtime_data.coordinator._save_pending
    states = []

    @callback
    def record(event):
        if event.data["entity_id"] == entity_id and event.data["new_state"]:
            states.append(event.data["new_state"].state)

    hass.bus.async_listen("state_changed", record)
    imported.update({device["host"]: 2400 for device in THREE["devices"]})
    imported["192.0.2.9"] = new_counter
    FakeClient.answers["192.0.2.9"] = dict(ANSWER)
    await _replace(hass, entry, {"host": "192.0.2.9", "port": 30000})
    await asyncio.sleep(0.3)  # the delayed save of the former client must not come back
    await hass.async_block_till_done(wait_background_tasks=True)
    await _grow(hass, clock, 100)
    values = [float(s) for s in states if s not in ("unknown", "unavailable")]
    assert values == [7.2, 7.3, 7.4, 7.5]  # one step per battery
    await hass.config_entries.async_unload(entry.entry_id)
    stored = json.loads((tmp_path / ".storage" / f"{DOMAIN}.{entry.entry_id}").read_text())["data"]
    batteries = {BUREAU["ble_mac"], NEW, CELLIER["ble_mac"]}
    assert set(stored["devices"]) == batteries
    assert all(set(last) == batteries for last in stored["system"]["last"].values())


# ---- refusals: nothing changed ----------------------------------------------

async def _refused(hass, entry, errors, address=IN_PLACE, battery=1):
    before, data, unique_id = _registries(hass, entry), entry.data, entry.unique_id
    coordinator = entry.runtime_data.coordinator
    result = await _replace(hass, entry, address, battery)
    assert (result["step_id"], result["errors"]) == ("replace_device_form", errors)
    assert _registries(hass, entry) == before
    assert (entry.data, entry.unique_id) == (data, unique_id)
    assert entry.runtime_data.coordinator is coordinator  # not even reloaded
    return result


async def test_form_defaults_to_the_current_address(full_hass):
    entry = await _setup(full_hass)
    result = await _refused(full_hass, entry, {"base": "same_battery"})
    assert result["data_schema"]({}) == IN_PLACE
    assert result["description_placeholders"] == {"device_name": "Salon"}


async def test_unusable_answers_refused(full_hass):
    hass = full_hass
    entry = await _setup(hass)
    other = await setup_entry(hass, _battery(5, "bc2a33600005", None), unique_id="other")
    address = {"host": "192.0.2.9", "port": 30000}
    for answer, errors in (
        ({**ANSWER, "ble_mac": None, "wifi_mac": None}, {"base": "no_mac"}),
        (FakeClient.answers[SALON["host"]], {"base": "same_battery"}),
        (FakeClient.answers[BUREAU["host"]], {"base": "device_already_configured"}),
        (FakeClient.answers[other.data["host"]], {"base": "device_already_configured"}),
    ):
        FakeClient.answers["192.0.2.9"] = answer
        await _refused(hass, entry, errors, address)
    FakeClient.answers["192.0.2.9"] = dict(ANSWER)
    FakeClient.silent_at_start = {"192.0.2.9"}
    await _refused(hass, entry, {"base": "cannot_connect"}, address)
    # New battery at the address of another configured one.
    FakeClient.answers[BUREAU["host"]] = dict(ANSWER)
    await _refused(hass, entry, {"host": "host_already_configured"},
                   {"host": BUREAU["host"], "port": 30000})


@pytest.mark.parametrize("left", ["device", "battery entity", "system entity", "entry"])
async def test_identity_already_registered(full_hass, left):
    hass = full_hass
    entry = await _setup(hass)
    FakeClient.answers[SALON["host"]] = dict(ANSWER)
    new_system = _system([BUREAU["ble_mac"], NEW, CELLIER["ble_mac"]])
    if left == "device":
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, NEW)}
        )
    elif left == "entry":
        await setup_entry(hass, _battery(5, "bc2a33600005", None), unique_id=new_system)
    else:
        unique_id = f"{NEW}_battery_soc" if left == "battery entity" else (
            f"{new_system}_system_total_power"
        )
        er.async_get(hass).async_get_or_create("sensor", DOMAIN, unique_id, config_entry=entry)
    await _refused(hass, entry, {"base": "already_registered"})


async def test_replaced_once_the_former_device_is_deleted(full_hass):
    hass = full_hass
    entry = await _setup(hass)
    devices, entities = dr.async_get(hass), er.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, NEW)}
    )
    entities.async_get_or_create(
        "sensor", DOMAIN, f"{NEW}_battery_soc", config_entry=entry, device_id=device.id
    )
    FakeClient.answers[SALON["host"]] = dict(ANSWER)
    await _refused(hass, entry, {"base": "already_registered"})
    assert await integration.async_remove_config_entry_device(hass, entry, device)
    devices.async_remove_device(device.id)
    await hass.async_block_till_done()
    before = _registries(hass, entry)
    assert (await _replace(hass, entry))["type"] == "create_entry"
    assert _kept(_registries(hass, entry)) == _kept(before)


async def test_failed_unload_changes_no_identity(full_hass, monkeypatch):
    hass = full_hass
    entry = await _setup(hass)
    before, data = _registries(hass, entry), entry.data
    FakeClient.answers[SALON["host"]] = dict(ANSWER)

    async def fails(_hass, _entry):
        return False

    monkeypatch.setattr(integration, "async_unload_entry", fails)
    result = await _replace(hass, entry)
    assert result["errors"] == {"base": "unload_failed"}
    assert (_registries(hass, entry), entry.data) == (before, data)
    monkeypatch.undo()


async def test_new_battery_ignored_in_the_discoveries(full_hass, caplog):
    """One-battery entry: the ignored card has the unique_id the entry takes."""
    hass = full_hass
    entry = await _setup(hass, SALON)
    await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_IGNORE},
        data={"unique_id": NEW, "title": "Venus"},
    )
    FakeClient.answers[SALON["host"]] = dict(ANSWER)
    assert (await _replace(hass, entry, battery=None))["type"] == "create_entry"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.unique_id == NEW and "already in use" not in caplog.text


# ---- entry not loaded, restart ----------------------------------------------

async def test_entry_waiting_for_a_retry(full_hass):
    """No socket at all: replaced all the same, loaded once."""
    hass = full_hass
    entry = await _setup(hass, SALON)
    before = _registries(hass, entry)
    FakeClient.no_socket = {SALON["host"]}
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY
    FakeClient.answers["192.0.2.9"] = dict(ANSWER)
    await _replace(hass, entry, {"host": "192.0.2.9", "port": 30000}, None)
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert _kept(_registries(hass, entry)) == _kept(before)


async def test_restart_after_a_replacement(full_hass, tmp_path):
    """Everything read again from the storage files by another core."""
    hass = full_hass
    entry = await _setup(hass)
    _customise(hass, entry)
    FakeClient.answers[SALON["host"]] = dict(ANSWER)
    await _replace(hass, entry)
    before = _registries(hass, entry)
    await hass.async_stop(force=True)

    restarted = await _core(tmp_path, lambda h: config_entries.ConfigEntries(h, {}))
    try:
        again = restarted.config_entries.async_get_entry(entry.entry_id)
        assert await restarted.config_entries.async_setup(entry.entry_id)
        await restarted.async_block_till_done(wait_background_tasks=True)
        assert (again.data, again.options, again.unique_id) == (
            entry.data, entry.options, entry.unique_id,
        )
        assert _registries(restarted, again) == before
        assert restarted.states.get(f"sensor.soc_{OLD}").state == "26.0"
    finally:
        await restarted.async_stop(force=True)
