"""Test doubles: a fake MarstekUDPClient that never opens a socket."""
from __future__ import annotations

import asyncio
from typing import Any

from homeassistant import config_entries
from homeassistant.util import dt as dt_util

from custom_components.marstek_local_api import coordinator as co
from custom_components.marstek_local_api import const
from custom_components.marstek_local_api.api import MarstekAPIError, MarstekUDPClient
from custom_components.marstek_local_api.const import DOMAIN

ES = {"bat_soc": 26, "bat_cap": 5120, "pv_power": 0, "ongrid_power": 312, "offgrid_power": 0,
      "total_pv_energy": 0, "total_grid_output_energy": 1000, "total_grid_input_energy": 2000,
      "total_load_energy": 0}
BAT = {"soc": 26, "bat_temp": 24, "bat_capacity": 1331, "rated_capacity": 5120,
       "charg_flag": True, "dischrg_flag": True}

# Names recorded in FakeApi.calls for each read request.
READS = {
    "get_device_info": "device",
    "get_es_status": "es",
    "get_battery_status": "bat",
    "get_em_status": "em",
    "get_es_mode": "mode",
    "get_pv_status": "pv",
    "get_wifi_status": "wifi",
    "get_ble_status": "ble",
}

# JSON-RPC method of each read (statistics recorded like the real client).
METHODS = {
    "device": const.METHOD_GET_DEVICE,
    "es": const.METHOD_ES_STATUS,
    "bat": const.METHOD_BATTERY_STATUS,
    "em": const.METHOD_EM_STATUS,
    "mode": const.METHOD_ES_MODE,
    "pv": const.METHOD_PV_STATUS,
    "wifi": const.METHOD_WIFI_STATUS,
    "ble": const.METHOD_BLE_STATUS,
}


class FakeApi:
    """Async fake of MarstekUDPClient.

    ``values[name]``: answer of a read (None = no answer, Exception = raised).
    ``gates[name]``: an asyncio.Event the read waits for (simulates latency).
    ``set_result``: True/False answer to ES.SetMode, or an exception to raise.

    Circuit breaker like the real client: it opens after
    ``failures_before_unavailable`` reads without answer in a row and lets
    one probe through every ``probe_interval`` seconds (coordinator time,
    simulated by the ``clock`` fixture). ``is_available = False`` forces it open.
    """

    host = "192.168.1.3"
    failures_before_unavailable = 3
    probe_interval = 60.0

    def __init__(self, es=None, bat=None, device=None, mode=None, em=None):
        self.values: dict[str, Any] = {
            # Firmware 148 by default: mode read in the medium tier (lot 1).
            "device": device or {"device": "VenusE 3.0", "ver": 148, "ble_mac": "aa"},
            "es": dict(es if es is not None else ES),
            "bat": dict(bat if bat is not None else BAT),
            "em": em or {"a_power": 100, "total_power": 100},
            "mode": mode or {"mode": "Auto"},
            "pv": {},
            "wifi": {"rssi": -45},
            "ble": {"state": "connect"},
        }
        self.gates: dict[str, asyncio.Event] = {}
        self.calls: list[str] = []
        self.log: list[tuple[float, str]] = []  # same, with the (monotonic) time
        self.set_calls: list[dict] = []
        self.set_result: Any = True
        self._command_stats: dict[str, dict] = {}
        self.consecutive_failures = 0
        self._tripped_at: float | None = None
        self._forced_open = False

    @property
    def breaker_tripped(self) -> bool:
        return self._forced_open or self.consecutive_failures >= self.failures_before_unavailable

    @property
    def is_available(self) -> bool:
        if self._forced_open:
            return False
        if not self.breaker_tripped:
            return True
        return co.time.time() - self._tripped_at >= self.probe_interval

    @is_available.setter
    def is_available(self, available: bool) -> None:
        self._forced_open = not available

    @property
    def breaker_state(self) -> str:
        if not self.breaker_tripped:
            return "closed"
        return "half_open" if self.is_available else "open"

    def silence(self, silent: bool = True) -> None:
        """The battery stops (or resumes) answering anything."""
        for name in ("device", "es", "bat", "em", "mode"):
            if silent:
                self.values[f"_{name}"] = self.values[name]
                self.values[name] = None
            else:
                self.values[name] = self.values.pop(f"_{name}")

    def _answered(self, ok: bool) -> None:
        if ok:
            self.consecutive_failures = 0
            self._tripped_at = None
            return
        self.consecutive_failures += 1
        if self.breaker_tripped:
            self._tripped_at = co.time.time()

    # Statistics: the real client's code.
    _record_command_result = MarstekUDPClient._record_command_result
    _stats = MarstekUDPClient._stats
    get_command_stats = MarstekUDPClient.get_command_stats
    get_all_command_stats = MarstekUDPClient.get_all_command_stats

    # Backwards-compatible attribute access used by older tests.
    @property
    def es(self):
        return self.values["es"]

    @es.setter
    def es(self, value):
        self.values["es"] = value

    @property
    def bat(self):
        return self.values["bat"]

    @bat.setter
    def bat(self, value):
        self.values["bat"] = value

    @property
    def device(self):
        return self.values["device"]

    @device.setter
    def device(self, value):
        self.values["device"] = value

    async def _read(self, name: str):
        self.calls.append(name)
        self.log.append((co.time.monotonic(), name))
        gate = self.gates.get(name)
        if gate is not None:
            await gate.wait()
        value = self.values.get(name)
        self._answered(value is not None and not isinstance(value, Exception))
        if isinstance(value, Exception):
            raise value
        if value is None:
            return None
        device = self.values["device"]
        self._record_command_result(
            METHODS[name], success=True, attempt=1, latency=0.05, timeout=False, error=None,
            # A real answer names its sender, MAC included.
            response={"id": 1, "src": f"{device.get('device')}-{device.get('ble_mac')}",
                      "result": dict(value)},
        )
        return dict(value)

    def __getattr__(self, attr):
        if attr in READS:
            name = READS[attr]

            async def read(**_kwargs):
                return await self._read(name)

            return read
        raise AttributeError(attr)

    async def set_es_mode(self, config: dict) -> bool:
        self.set_calls.append(config)
        if isinstance(self.set_result, Exception):
            raise self.set_result
        if self.set_result is None:
            raise MarstekAPIError("No answer to ES.SetMode after 2 windows")
        if self.set_result:  # the battery applies the accepted mode
            self.values["mode"] = co.mode_state_from_config(config)
        return bool(self.set_result)


class FakeClient(FakeApi):
    """MarstekUDPClient signature, fake behaviour (end-to-end tests).

    ``answers[host]``: Marstek.GetDevice answer of the battery at that host.
    """

    instances: list["FakeClient"] = []
    answers: dict[str, dict] = {}
    gates_at_start: dict[str, str] = {}  # host -> read that never answers
    silent_at_start: set[str] = set()  # hosts that answer nothing
    no_socket: set[str] = set()  # hosts whose socket does not open
    discovered: list[str] = []  # hosts answering a broadcast

    def __init__(self, hass, host=None, remote_port=30000, **_kwargs):
        # No host: discovery client.
        super().__init__(device=dict(FakeClient.answers[host]) if host else None)
        self.host = host
        self.disconnected = False
        if host in FakeClient.gates_at_start:
            self.gates[FakeClient.gates_at_start[host]] = asyncio.Event()
        if host in FakeClient.silent_at_start:
            self.silence()
        FakeClient.instances.append(self)

    async def connect(self):
        if self.host in FakeClient.no_socket:
            raise OSError("network unreachable")

    async def disconnect(self):
        self.disconnected = True

    async def discover_devices(self):
        """Batteries of ``discovered`` (hosts), as the real client returns them."""
        found = [(host, FakeClient.answers[host]) for host in FakeClient.discovered]
        return [
            {"name": a["device"], "ip": host, "mac": a["ble_mac"], "firmware": a["ver"],
             "ble_mac": a["ble_mac"], "wifi_mac": a["wifi_mac"], "wifi_name": "home"}
            for host, a in found
        ]


class FakeClock:
    """Simulated time for the batteries' fixed-rate clocks.

    Replaces async_track_time_interval, async_call_later and the time module
    of the coordinator: ``advance`` moves time and fires every due time on
    the way, like Home Assistant's async_fire_time_changed.
    ``wall_offset``: system clock changes, unseen by the monotonic time.
    """

    def __init__(self) -> None:
        self.now = 1_800_000_000.0
        self.timers: list[dict] = []
        self.now_argument = True
        self.wall_offset = 0.0

    def time(self) -> float:
        return self.now + self.wall_offset

    def monotonic(self) -> float:
        return self.now

    def track(self, hass, action, interval, *, name=None, cancel_on_shutdown=None):
        return self._add(action, interval.total_seconds(), repeat=True, name=name)

    def later(self, hass, delay, job):
        return self._add(job.target, delay, repeat=False, name=None)

    def _add(self, action, delay, *, repeat, name):
        timer = {"action": action, "interval": delay, "next": self.now + delay,
                 "active": True, "repeat": repeat, "name": name}
        self.timers.append(timer)

        def unsub():
            timer["active"] = False

        return unsub

    def active(self) -> list[dict]:
        return [t for t in self.timers if t["active"]]

    async def advance(self, seconds: float) -> None:
        target = self.now + seconds
        while due := [t for t in self.active() if t["next"] <= target]:
            timer = min(due, key=lambda t: t["next"])
            self.now = timer["next"]
            timer["next"] += timer["interval"]
            timer["active"] = timer["repeat"]
            # Home Assistant passes the time; ``now_argument`` False passes None.
            timer["action"](dt_util.utcnow() if self.now_argument else None)
            for _ in range(20):  # let the started polls run until they wait
                await asyncio.sleep(0)
        self.now = target
        for _ in range(20):
            await asyncio.sleep(0)


class VirtualTime:
    """Simulated time for MarstekUDPClient (api._now, _sleep, _wait).

    A wait ends at once when the awaited answer arrives within a few loop
    turns (answers are delivered with call_soon), else it lasts its timeout.
    Only valid for serialized waits (one client, one command at a time):
    concurrent waits would each advance the same clock.
    """

    START = 1000.0  # not 0: a time 0 must not look like "never"

    def __init__(self) -> None:
        self.now = self.START

    def time(self) -> float:
        return self.now

    def elapsed(self) -> float:
        return self.now - self.START

    async def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)
        for _ in range(10):  # datagrams due during the pause are delivered
            await asyncio.sleep(0)

    async def wait(self, event: asyncio.Event, timeout: float) -> bool:
        for _ in range(10):
            if event.is_set():
                return True
            await asyncio.sleep(0)
        self.now += max(0.0, timeout)
        return event.is_set()


class FakeEntry:
    """Config entry double: what the coordinators read and register."""

    def __init__(self, entry_id="e1", data=None, options=None):
        self.entry_id = entry_id
        self.title = "Marstek"
        self.data = data if data is not None else {}
        self.options = options or {}
        self.pref_disable_polling = False

    def async_on_unload(self, _func):
        return None


def make(hass, api, mac="aa", model="VenusE 3.0", entry=None, firmware=148):
    """Battery coordinator on a fake API (120 s cycle like in production)."""
    battery = co.BatteryConfig(
        key=mac, host=api.host, port=30000, model=model, firmware=firmware,
        device_name=f"Marstek {model}",
    )
    return co.MarstekDataUpdateCoordinator(hass, api, battery, 120, entry)


def make_system(hass, *batteries, entry_id="e1"):
    """System coordinator of a multi-battery entry holding these batteries."""
    entry = FakeEntry(entry_id, {"devices": [
        {"host": b.api.host, "port": 30000, "ble_mac": b.device_id,
         "device": b.device_model, "firmware": b.firmware_version}
        for b in batteries
    ]})
    system = co.MarstekSystemCoordinator(hass, entry, 120)
    for battery in batteries:
        battery.set_publisher(system.async_publish)
        system.device_coordinators[battery.device_id] = battery
    return system


def age(c, seconds, *categories):
    """Pretend the given categories (default: all) were read seconds earlier."""
    for stamps in (c.category_last_updated, c.category_last_read):
        for category in categories or list(stamps):
            if category in stamps:
                stamps[category] -= seconds


async def run(c):
    """One poll of a battery then its publication (update_entity path)."""
    return await c._async_update_data()


def device_id_of(hass, identifier: str) -> str:
    """Id of the Home Assistant device (DOMAIN, identifier), 2026.2 and 2026.12 alike."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.marstek_local_api.ha_compat import device_by_identifier

    for entry in hass.config_entries.async_entries(DOMAIN):
        device = device_by_identifier(dr.async_get(hass), identifier, entry.entry_id)
        if device is not None:
            return device.id
    raise KeyError(identifier)


async def setup_entry(
    hass, data, options=None, unique_id="marstek-test",
    state=config_entries.ConfigEntryState.LOADED, wait=True,
):
    """Add and set up a Marstek config entry; batteries answer as configured.

    ``wait``: also wait for the batteries' first polls (background tasks).
    """
    for device in data.get("devices", [data]):
        FakeClient.answers[device["host"]] = {
            "device": device["device"],
            "ver": device["firmware"],
            "ble_mac": device.get("ble_mac"),
            "wifi_mac": device.get("wifi_mac"),
        }
    entry = config_entries.ConfigEntry(
        version=1, minor_version=1, domain=DOMAIN, title="Marstek",
        data=data, options=options or {"scan_interval": 120}, source="user",
        unique_id=unique_id, discovery_keys={}, subentries_data=None,
    )
    await hass.config_entries.async_add(entry)
    # First polls run in the background.
    await hass.async_block_till_done(wait_background_tasks=wait)
    assert entry.state is state
    return entry
