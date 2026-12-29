"""Data update coordinator for Marstek Local API."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .api import (
    MarstekAPIError,
    MarstekClientClosed,
    MarstekResponseError,
    MarstekUDPClient,
)
from .compatibility import CompatibilityMatrix
from .const import (
    BATTERY_STATE_CHARGING,
    BATTERY_STATE_DISCHARGING,
    BATTERY_STATE_IDLE,
    CONF_DEVICES,
    CONF_PORT,
    DEFAULT_MAX_FAILURES,
    DEFAULT_POLL_EM,
    DEFAULT_POLL_MODE,
    DEFAULT_PORT,
    DEFAULT_REQUEST_DELAY,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_MODE_CHANGED,
    FIRST_POLL_TIMEOUT,
    METHOD_BATTERY_STATUS,
    METHOD_ES_STATUS,
    MIN_PERIOD_MEDIUM,
    MIN_PERIOD_SLOW,
    MODE_AI,
    MODE_AUTO,
    MODE_COMMAND_WINDOW,
    MODE_MANUAL,
    MODE_PASSIVE,
    PASSIVE_CHECK_MIN_AGE,
    PASSIVE_CHECK_POWER_W,
    STALENESS_MISSED_POLLS,
    STORAGE_SAVE_DELAY,
    STORAGE_VERSION,
    UPDATE_INTERVAL_FAST,
    UPDATE_INTERVAL_MEDIUM,
    UPDATE_INTERVAL_SLOW,
)
from .device_capabilities import device_supports
from .ha_compat import device_by_identifier
from .sanitize import (
    ES_COUNTERS,
    PayloadSanitizer,
    SystemCounters,
    capacity_share_wh,
    battery_state,
    derive_battery_power,
)

_LOGGER = logging.getLogger(__name__)

# Polling tiers, in multiples of the scan interval. Scheduling is time based,
# so an out-of-cycle refresh (button, service) never shifts the tiers.
TIER_FAST = "fast"
TIER_MEDIUM = "medium"
TIER_SLOW = "slow"
TIER_MULTIPLIERS: dict[str, int] = {
    TIER_FAST: UPDATE_INTERVAL_FAST,
    TIER_MEDIUM: UPDATE_INTERVAL_MEDIUM,
    TIER_SLOW: UPDATE_INTERVAL_SLOW,
}
TIER_MIN_PERIODS: dict[str, int] = {
    TIER_FAST: 0,
    TIER_MEDIUM: MIN_PERIOD_MEDIUM,
    TIER_SLOW: MIN_PERIOD_SLOW,
}
# In priority order: "es" opens every poll, the others follow when due.
CATEGORY_TIERS: dict[str, str] = {
    "es": TIER_FAST,
    # Bat.GetStatus silences some batteries for 40 s (one read out of four on
    # firmware 151, measured on 28/12/2026): as rare as possible.
    "battery": TIER_SLOW,
    "em": TIER_MEDIUM,
    "pv": TIER_MEDIUM,
    "mode": TIER_MEDIUM,
    "device": TIER_SLOW,
    "wifi": TIER_SLOW,
    "ble": TIER_SLOW,
}
STATIC_CATEGORIES = frozenset({"device", "wifi", "ble", "_diagnostic"})
# MarstekUDPClient method reading each category.
CATEGORY_REQUESTS: dict[str, str] = {
    "es": "get_es_status",
    "battery": "get_battery_status",
    "em": "get_em_status",
    "pv": "get_pv_status",
    "mode": "get_es_mode",
    "device": "get_device_info",
    "wifi": "get_wifi_status",
    "ble": "get_ble_status",
}
# Where the state of charge is read, by preference.
SOC_SOURCES: tuple[tuple[str, str], ...] = (("es", "bat_soc"), ("battery", "soc"))


def device_key(device: Mapping[str, Any]) -> str | None:
    """Return the identifier under which a configured device is stored."""
    return device.get("ble_mac") or device.get("wifi_mac")


@dataclass(frozen=True, kw_only=True)
class BatteryConfig:
    """One battery of a config entry, as configured (entry data).

    ``key``: Bluetooth MAC, else Wi-Fi MAC: prefix of the entity unique_id
    and identifier of the Home Assistant device. ``device_name``: name of
    that device: the name given by the user, else "Marstek <model>" (followed
    by the last 4 MAC digits in a multi-battery entry).
    """

    key: str | None
    host: str
    port: int
    model: str | None
    firmware: int | None
    device_name: str

    @classmethod
    def from_entry_device(cls, device: Mapping[str, Any], *, in_list: bool) -> BatteryConfig:
        """Battery of a multi-battery list (``in_list``) or of a one-battery entry."""
        key = device_key(device)
        model = device.get("device")
        name = device.get("name")
        if not name:
            name = f"Marstek {model or 'Device'}"
            if in_list:
                name = f"{name} {(key or '').replace(':', '')[-4:]}"
        return cls(
            key=key,
            host=device[CONF_HOST],
            port=device.get(CONF_PORT, DEFAULT_PORT),
            model=model,
            firmware=device.get("firmware"),
            device_name=name,
        )


def entry_batteries(data: Mapping[str, Any]) -> list[BatteryConfig]:
    """Batteries of a config entry: its list, or the entry itself as a list of one.

    Nothing is migrated: a one-battery entry keeps its data (``host`` at the
    top level) and is only seen as a list here, in memory.
    """
    if CONF_DEVICES in data:
        return [BatteryConfig.from_entry_device(d, in_list=True) for d in data[CONF_DEVICES]]
    return [BatteryConfig.from_entry_device(data, in_list=False)]


def system_unique_id(batteries: Iterable[BatteryConfig]) -> str:
    """Prefix of the system entities' unique_id (sorted configured battery keys)."""
    return "_".join(sorted({str(battery.key) for battery in batteries}))


def system_identifier(batteries: Iterable[BatteryConfig]) -> str:
    """Identifier of the "Marstek System" device."""
    return f"system_{system_unique_id(batteries)}"


def entry_identifiers(data: Mapping[str, Any]) -> set[str | None]:
    """Identifiers of the devices of a config entry: its batteries, its system."""
    batteries = entry_batteries(data)
    identifiers = {battery.key for battery in batteries}
    if CONF_DEVICES in data:
        identifiers.add(system_identifier(batteries))
    return identifiers


def counters_store(hass: HomeAssistant, entry_id: str) -> Store:
    """File keeping the energy counters of a config entry."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}")


def _clean_mac(mac: str | None) -> str:
    return (mac or "").replace(":", "").lower()


def identity_issue_id(key: str | None) -> str:
    """Repair issue of a battery answering with another MAC."""
    return f"identity_{_clean_mac(key)}"


# ES.SetMode configuration block of each mode.
_MODE_CFG_KEYS: dict[str, str] = {
    MODE_AUTO: "auto_cfg",
    MODE_AI: "ai_cfg",
    MODE_MANUAL: "manual_cfg",
    MODE_PASSIVE: "passive_cfg",
}


def mode_state_from_config(config: dict[str, Any]) -> dict[str, Any]:
    """Cached "mode" state implied by an accepted ES.SetMode configuration."""
    mode = config.get("mode")
    state: dict[str, Any] = {"mode": mode}
    cfg_key = _MODE_CFG_KEYS.get(mode)
    if cfg_key and cfg_key in config:
        state[cfg_key] = dict(config[cfg_key])
    return state



class _KeepPollSchedule:
    """Publish data without touching any refresh schedule or pending request.

    DataUpdateCoordinator.async_set_updated_data restarts the refresh timer
    and cancels a pending refresh request. Mode changes (buttons, services,
    automations calling them every minute) publish cached data: with the
    stock behaviour the batteries were once never polled again. Polls now
    follow each battery's own fixed-rate clock, which publications never
    move; this keeps pending update_entity requests too.
    """

    def async_set_updated_data(self, data: dict[str, Any]) -> None:
        """Store data and notify listeners, keeping the refresh schedule."""
        self.data = data
        self.last_update_success = True
        self.async_update_listeners()


@dataclass(kw_only=True)
class MarstekRuntimeData:
    """What a loaded config entry keeps (``entry.runtime_data``).

    ``skip_reload``: the next entry update was made by the integration
    itself (new firmware version stored), see async_reload_entry.
    """

    coordinator: MarstekSystemCoordinator
    skip_reload: bool = False


type MarstekConfigEntry = ConfigEntry[MarstekRuntimeData]


def loaded_entries(hass: HomeAssistant) -> dict[str, MarstekConfigEntry]:
    """Config entries whose setup is complete, by entry id (used by services)."""
    return hass.data.get(DOMAIN, {})


class MarstekSystemCoordinator(_KeepPollSchedule, DataUpdateCoordinator):
    """The batteries of one config entry, and the system values.

    One coordinator type whatever the number of batteries: a one-battery
    entry is a list of one. The "Marstek System" device and its aggregate
    entities only exist for multi-battery entries (``has_system_device``).
    It polls nothing and has no timer: each battery polls on its own clock
    and the system recomputes its aggregates at each battery publication,
    with the latest fresh values of the others.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
    ) -> None:
        """Initialize the system coordinator."""
        self.batteries = entry_batteries(config_entry.data)
        self.has_system_device = CONF_DEVICES in config_entry.data
        self.device_coordinators: dict[str | None, MarstekDataUpdateCoordinator] = {}
        self.update_count = 0
        options = config_entry.options
        self._request_delay = options.get("request_delay", DEFAULT_REQUEST_DELAY)
        self._max_failures = options.get("max_failures", DEFAULT_MAX_FAILURES)
        self.system_counters = SystemCounters(
            [battery.key for battery in self.batteries if battery.key]
        )
        self._store = counters_store(hass, config_entry.entry_id)
        self._save_pending = False
        self._loaded = False  # counters read: a failed read must not erase them
        self._closed = False  # set by async_close: nothing published or saved after
        self._scan_interval = scan_interval

        super().__init__(hass, _LOGGER, config_entry=config_entry, name="Marstek System")

    async def async_setup(self) -> None:
        """Set up one coordinator per battery and restore saved counters.

        A battery whose socket does not open keeps its coordinator and its
        entities: its next command opens the socket (send_command).
        """
        stored = (await self._store.async_load()) or {}
        self._loaded = True
        self.system_counters.load_state(stored.get("system"))

        connected = False
        for index, battery in enumerate(self.batteries):
            # Each battery gets its own ephemeral UDP socket (see api.py).
            api = MarstekUDPClient(
                self.hass,
                host=battery.host,
                remote_port=battery.port,
                request_delay=self._request_delay,
                failures_before_unavailable=self._max_failures,
            )

            try:
                await api.connect()
                connected = True
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Failed to open the socket of %s: %s", battery.key, err)

            coordinator = MarstekDataUpdateCoordinator(
                self.hass,
                api,
                battery,
                scan_interval=self.scan_interval,
                config_entry=self.config_entry,
            )
            coordinator.sanitizer.load_state((stored.get("devices") or {}).get(battery.key))
            coordinator.restore_battery_status(
                (stored.get("battery_status") or {}).get(battery.key),
                shift=index * self.scan_interval,
            )
            # The system recomputes its aggregates on each battery publication.
            coordinator.set_publisher(self.async_publish)
            self.device_coordinators[battery.key] = coordinator

        if not connected:
            raise ConfigEntryNotReady(
                "Failed to connect to Marstek device(s) at "
                + ", ".join(battery.host for battery in self.batteries)
            )
        # Entities are created at once, before any battery answered.
        self.data = self._build_data()

    @callback
    def async_start(self) -> None:
        """Start every battery's clock; nothing waits for a battery."""
        for coordinator in self.device_coordinators.values():
            coordinator.async_start()

    async def async_sync(self) -> None:
        """Full poll of every battery now, each on its own (request_data_sync)."""
        await asyncio.gather(
            *(coordinator.async_sync() for coordinator in self.device_coordinators.values())
        )

    async def async_close(self) -> None:
        """Stop every coordinator, save the counters, close every socket.

        Order matters: stop polling (clock and running polls) first, then
        write the counters now (a delayed write may be up to a minute late:
        the totals shown after a reload would go back), then close.
        """
        for coordinator in self.device_coordinators.values():
            try:
                await coordinator.async_stop()
                await coordinator.async_shutdown()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Error shutting down device coordinator: %s", err)
            try:
                await coordinator.api.disconnect()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Error disconnecting device API: %s", err)
        self._closed = True
        try:
            if self._loaded:
                await self._store.async_save(self._data_to_save())
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Error saving energy counters: %s", err)
        try:
            await self.async_shutdown()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Error shutting down system coordinator: %s", err)

    @property
    def scan_interval(self) -> float:
        """Nominal seconds between two polls of a battery."""
        return self._scan_interval

    @property
    def is_reachable(self) -> bool:
        """At least one battery reachable (as in the published aggregates)."""
        aggregates = (self.data or {}).get("aggregates") or {}
        return aggregates.get("reachable_devices", 0) > 0

    @property
    def answered_since_start(self) -> bool:
        """At least one battery answered since the entry was loaded."""
        return any(c.answered_since_start for c in self.device_coordinators.values())

    def any_device_supports(self, capability: str | None) -> bool:
        """Return True if at least one battery has the capability."""
        return any(
            device_supports(coordinator.device_model, capability)
            for coordinator in self.device_coordinators.values()
        )

    def _calculate_aggregates(self) -> dict[str, Any]:
        """Calculate aggregate values across all devices.

        Instantaneous values only use devices whose data is fresh, so a
        silent battery is not counted with its last known power. Energy
        counters come from :class:`SystemCounters` and never go backwards.
        """
        coordinators = [c for c in self.device_coordinators.values() if c.data]
        aggregates: dict[str, Any] = {}

        for mac, coordinator in self.device_coordinators.items():
            if coordinator.data and coordinator.is_category_fresh("es"):
                es = coordinator.data.get("es", {})
                for field in ES_COUNTERS:
                    self.system_counters.update(field, mac, es.get(field))
        for field in ES_COUNTERS:
            aggregates[field] = self.system_counters.total(field)
        # Keys historically used by the aggregate sensors.
        aggregates["total_grid_import"] = aggregates.pop("total_grid_input_energy")
        aggregates["total_grid_export"] = aggregates.pop("total_grid_output_energy")

        es_fresh = [c.data.get("es", {}) for c in coordinators if c.is_category_fresh("es")]

        def es_sum(field: str) -> float | None:
            values = [es.get(field) for es in es_fresh if es.get(field) is not None]
            return sum(values) if values else None

        powers = [es.get("bat_power") for es in es_fresh if es.get("bat_power") is not None]
        aggregates["total_battery_power"] = sum(powers) if powers else None
        aggregates["total_power_in"] = sum(max(0, p) for p in powers) if powers else None
        aggregates["total_power_out"] = sum(max(0, -p) for p in powers) if powers else None
        aggregates["combined_state"] = _combined_state([battery_state(p) for p in powers])
        aggregates["total_solar_power"] = es_sum("pv_power")
        aggregates["total_grid_power"] = es_sum("ongrid_power")
        aggregates["total_offgrid_power"] = es_sum("offgrid_power")

        # Rated capacity is static: use every device's last valid value.
        rated_all = [c.rated_capacity for c in coordinators if c.rated_capacity]
        aggregates["total_rated_capacity"] = sum(rated_all) if rated_all else None

        coordinators = [c for c in coordinators if c.is_reachable]
        weighted = [
            (c.soc, c.rated_capacity)
            for c in coordinators
            if c.soc is not None and c.rated_capacity
        ]
        fresh_rated = sum(rated for _, rated in weighted)
        aggregates["average_soc"] = (
            sum(soc * rated for soc, rated in weighted) / fresh_rated if weighted else None
        )
        available = [c.available_capacity for c in coordinators if c.available_capacity is not None]
        aggregates["total_available_capacity"] = sum(available) if available else None
        remaining = [c.remaining_capacity for c in coordinators if c.remaining_capacity is not None]
        aggregates["total_remaining_capacity"] = sum(remaining) if remaining else None
        aggregates["fresh_devices"] = len(es_fresh)
        # System entities are available while one battery is reachable.
        aggregates["reachable_devices"] = sum(
            c.is_reachable for c in self.device_coordinators.values()
        )
        return aggregates

    def _build_data(self) -> dict[str, Any]:
        """Assemble the published payload from the device coordinators."""
        return {
            "devices": {
                mac: coordinator.data
                for mac, coordinator in self.device_coordinators.items()
            },
            "aggregates": self._calculate_aggregates(),
        }

    def async_publish(self) -> None:
        """Recompute and publish the system values (a battery published)."""
        if self._closed:
            return
        self.update_count += 1
        data = self._build_data()
        if self.data is not None and data["aggregates"] == self.data.get("aggregates"):
            # Same system values (e.g. a mode command): no state written.
            # Freshness is part of the aggregates, so a stale battery still
            # changes them at its next clock publication.
            self.data = data
        else:
            self.async_set_updated_data(data)
        self._schedule_save()

    async def _async_update_data(self) -> dict[str, Any]:
        """Refresh of a system entity (update_entity): recompute, poll nothing."""
        return self._build_data()

    def _schedule_save(self) -> None:
        """Persist counters so totals survive restarts.

        At most one write per STORAGE_SAVE_DELAY, never postponed: while a
        save is pending, publications (three batteries, mode changes) do
        not call Store.async_delay_save again, which would restart its delay.
        """
        if self._save_pending or self._closed:
            return
        self._save_pending = True
        self._store.async_delay_save(self._data_to_save, STORAGE_SAVE_DELAY)

    def _data_to_save(self) -> dict[str, Any]:
        self._save_pending = False
        return {
            "system": self.system_counters.export_state(),
            "devices": {
                mac: coordinator.sanitizer.export_state()
                for mac, coordinator in self.device_coordinators.items()
            },
            "battery_status": {
                mac: coordinator.export_battery_status()
                for mac, coordinator in self.device_coordinators.items()
            },
        }


def _combined_state(states: list[str | None]) -> str | None:
    """Combine per-battery states into one system state."""
    states = [s for s in states if s is not None]
    if not states:
        return None
    charging = states.count(BATTERY_STATE_CHARGING)
    discharging = states.count(BATTERY_STATE_DISCHARGING)
    if charging and discharging:
        return "conflicting"
    if charging:
        return BATTERY_STATE_CHARGING if charging == len(states) else "partly_charging"
    if discharging:
        return BATTERY_STATE_DISCHARGING if discharging == len(states) else "partly_discharging"
    return BATTERY_STATE_IDLE


class MarstekDataUpdateCoordinator(_KeepPollSchedule, DataUpdateCoordinator):
    """Class to manage fetching Marstek data from a single device."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: MarstekUDPClient,
        battery: BatteryConfig,
        scan_interval: float = DEFAULT_SCAN_INTERVAL,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the coordinator.

        Its own fixed-rate clock (async_start) polls the battery every
        ``scan_interval`` seconds, start to start; DataUpdateCoordinator's
        timer (end + interval) is not used (``update_interval`` None).
        """
        self.api = api
        # ES.SetMode answered after it failed: the mode may have changed.
        api.on_late_set_mode = self._on_late_set_mode
        self.battery = battery
        self.firmware_version = battery.firmware or 0
        self.device_model = battery.model or ""
        self._scan_interval = scan_interval
        self.last_message_timestamp: float | None = None
        self.update_count = 0
        self._last_update_start: float | None = None
        self._actual_interval: float | None = None
        self._identity_reported: str | None = None
        name = battery.device_name
        self.sanitizer = PayloadSanitizer(f"{name} {battery.key or ''}".strip())
        self._publisher: Callable[[], None] | None = None
        self._last_command: dict[str, Any] | None = None
        self._mode_unconfirmed = False  # accepted command not yet read back
        self._last_read_mode: str | None = None
        self._mode_read_at = float("-inf")  # monotonic time of that read
        # Last cache write of each category (display freshness), and last
        # successful read from the battery (polling schedule): an accepted
        # mode command updates the first only.
        self.category_last_updated: dict[str, float] = {}
        self.category_last_read: dict[str, float] = {}
        # Last attempt, answered or not (monotonic): order of the reads made
        # between two polls.
        self.category_last_attempt: dict[str, float] = {}
        # Time of a pending sync request: every category not read since then
        # is due (in the running poll and the next one).
        self._force_since: float | None = None
        self._poll_lock = asyncio.Lock()
        self._last_scheduled_start: float | None = None
        self._unsub_clock: CALLBACK_TYPE | None = None
        self._stopped = False  # set by async_stop: no poll, task or publication after
        self._unsub_half: CALLBACK_TYPE | None = None  # half-interval timer
        self._half_read_allowed = False  # by the last poll
        # Contradiction with the command for which the mode was already read.
        self._checked_contradiction: str | None = None
        self._last_contradiction: str | None = None  # at the last ES.GetStatus
        self._battery_wanted = False  # order not followed: are the flags off?
        # Added to the period of "battery": the batteries of an entry are not
        # all silenced at the same time by Bat.GetStatus.
        self._battery_shift = 0.0
        self._clock_started_at: float | None = None
        self._tasks: set[asyncio.Task] = set()
        self._read_back: asyncio.Task | None = None  # last mode read-back
        self._category_users: dict[str, int] = {}

        options = config_entry.options if config_entry is not None else {}
        self.poll_mode = options.get("poll_mode", DEFAULT_POLL_MODE)
        self.poll_em = options.get("poll_em", DEFAULT_POLL_EM)

        _LOGGER.info(
            "Coordinator init for %s (mac=%s): "
            "poll_mode=%s, poll_em=%s, device_model=%r, firmware=%s",
            name, battery.key,
            self.poll_mode, self.poll_em, self.device_model, self.firmware_version,
        )

        self.compatibility = CompatibilityMatrix(
            device_model=self.device_model,
            firmware_version=self.firmware_version,
        )

        # always_update False: publications go through _publish only (a
        # refresh returns the same cache object, so it notifies nothing).
        super().__init__(
            hass, _LOGGER, config_entry=config_entry, name=name, always_update=False,
        )

    # ---- timing ------------------------------------------------------------

    @property
    def scan_interval(self) -> float:
        """Nominal seconds between two polls."""
        return self._scan_interval

    @property
    def actual_interval(self) -> float | None:
        """Measured seconds between two polls (moving average), None at first."""
        return self._actual_interval

    @property
    def last_update_start(self) -> float | None:
        """Time (epoch) the last poll started."""
        return self._last_update_start

    @property
    def poll_period(self) -> float:
        """Period of this battery's polls, for freshness and reachability.

        The clock runs at a fixed rate, so it is scan_interval. The measured
        cadence (actual_interval) is for the diagnostics only: after an
        outage (polls skipped, breaker open) it is inflated for a long time
        and would delay the detection of the next outage.
        """
        return self.scan_interval

    def _category_period(self, category: str) -> float:
        """Nominal seconds between two reads of a category (its tier)."""
        tier = CATEGORY_TIERS.get(category, TIER_FAST)
        return max(TIER_MULTIPLIERS[tier] * self.poll_period, TIER_MIN_PERIODS[tier])

    @staticmethod
    def _horizon(period: float) -> float:
        """Age at which a value is stale: STALENESS_MISSED_POLLS + 0.5 periods."""
        return (STALENESS_MISSED_POLLS + 0.5) * period

    def _recent(self, stamp: float | None, period: float) -> bool:
        """True while ``stamp`` is younger than the staleness horizon of ``period``."""
        if stamp is None:
            return False
        # Older than a clock correction can explain: the system clock was set back.
        return -self.scan_interval < time.time() - stamp < self._horizon(period)

    def _category_due(self, category: str) -> bool:
        """True when a category must be read.

        Every category not read since a pending sync request is due.
        Otherwise a category is due when its last successful read is older
        than its tier period: a failed read leaves it due. "battery" is due
        at every poll while ES.GetStatus gives no state of charge (no other
        source). Only reads count: the local state written after an accepted
        mode command must not postpone ES.GetMode, or a controller commanding
        every minute would hide a battery leaving the commanded mode by
        itself. A read in the future (system clock set back) is due.
        """
        if category == "battery" and self._battery_wanted:
            return True
        if self._force_since is not None and (
            self.category_last_read.get(category, float("-inf")) <= self._force_since
        ):
            return True
        last = self.category_last_read.get(category)
        period = self._category_period(category)
        if category == "battery":
            if ((self.data or {}).get("es") or {}).get("bat_soc") is None:
                period = self.scan_interval
            elif last is None:
                return not self._battery_read_waits()
            else:
                period += self._battery_shift
        if last is None:
            return True
        age = time.time() - last
        return age < 0 or age >= period - self.scan_interval / 2

    def _battery_read_waits(self) -> bool:
        """First "battery" read after a start: out of the burst, one battery at a time."""
        if self._clock_started_at is None:
            return False
        wait = self._battery_shift + self.scan_interval / 4
        return 0 <= time.time() - self._clock_started_at < wait

    def _category_enabled(self, category: str) -> bool:
        """False for a category turned off, not supported or read by no entity."""
        return {
            # CT data may come from elsewhere (poll_em option).
            "em": self.poll_em,
            # PV.GetStatus only exists on models with a PV input.
            "pv": device_supports(self.device_model, "pv"),
            # Resets reported on Venus V148 (jaapp/ha-marstek-local-api#111).
            "mode": self.poll_mode,
            "wifi": self.is_category_used("wifi"),
            "ble": self.is_category_used("ble"),
        }.get(category, True)

    def _due_categories(self) -> Iterator[str]:
        """Categories to read besides "es", evaluated one at a time."""
        for category in CATEGORY_TIERS:
            if category != "es" and self._category_enabled(category) and self._category_due(category):
                yield category

    def _read_priority(self, category: str) -> tuple[bool, float]:
        """Order of the half-interval reads: the smallest is read first.

        "battery" comes first when an order is not followed. So does an
        unknown mode (restart, outage), once per period: a mode never answered
        must not starve the others.
        """
        attempt = self.category_last_attempt.get(category, float("-inf"))
        urgent = (category == "battery" and self._battery_wanted) or (
            category == "mode"
            and not self.is_category_fresh(category)
            and time.monotonic() - attempt >= self._category_period(category)
        )
        return not urgent, attempt

    def _want_battery_flags(self, contradiction: str) -> None:
        """Have "battery" read at mid-interval if an order does not start.

        Still in Passive without power: its charging or discharging may be
        disabled, which only Bat.GetStatus tells. At most once per
        MIN_PERIOD_MEDIUM, the request itself disturbing the battery.
        """
        age = time.monotonic() - self.category_last_attempt.get("battery", float("-inf"))
        if (
            contradiction == "idle"
            and self._last_read_mode == MODE_PASSIVE
            and age >= MIN_PERIOD_MEDIUM
        ):
            self._battery_wanted = self._half_read_allowed = True

    def force_full_poll(self) -> None:
        """Sync request: every category not read since now is due.

        A poll running at that moment reads what it has not read yet; the
        next one reads the rest (es, and what was read before the request),
        so nothing but es is read twice (ES.GetMode stays rare).
        """
        if self._force_since is None:
            self._force_since = time.time()

    # ---- category users --------------------------------------------------

    def register_category_use(self, category: str) -> None:
        """An entity added to Home Assistant reads this category."""
        self._category_users[category] = self._category_users.get(category, 0) + 1

    def unregister_category_use(self, category: str) -> None:
        """An entity reading this category was removed."""
        count = self._category_users.get(category, 0) - 1
        if count > 0:
            self._category_users[category] = count
        else:
            self._category_users.pop(category, None)

    def is_category_used(self, category: str) -> bool:
        """True while at least one entity reads this category."""
        return self._category_users.get(category, 0) > 0

    def is_category_fresh(self, category: str) -> bool:
        """True while a category missed fewer than STALENESS_MISSED_POLLS polls."""
        if category in STATIC_CATEGORIES:
            return True
        return self._recent(
            self.category_last_updated.get(category),
            self._category_period(category),
        )

    @property
    def is_reachable(self) -> bool:
        """Last successful answer younger than STALENESS_MISSED_POLLS + 0.5 polls."""
        return self._recent(self.last_message_timestamp, self.poll_period)

    @property
    def reachable_state(self) -> bool | None:
        """Value of the "Reachable" sensor: None (unknown) at start.

        Unknown until the battery answered once since the clock started, or
        until it is late by the reachability threshold: a restart must not
        show "not reachable" for the few seconds before the first answer.
        """
        if self.answered_since_start:
            return self.is_reachable
        if self._clock_started_at is None or self._recent(self._clock_started_at, self.poll_period):
            return None
        return False

    @property
    def answered_since_start(self) -> bool:
        """The battery answered at least once since the entry was loaded."""
        return self.last_message_timestamp is not None

    def _answered(self) -> None:
        """The battery answered (a read or a command): it is reachable."""
        self.last_message_timestamp = time.time()

    def seconds_since_last_message(self) -> int | None:
        """Seconds since the last successful answer of this battery."""
        if self.last_message_timestamp is None:
            return None
        return int(time.time() - self.last_message_timestamp)

    # ---- state of charge ---------------------------------------------------

    @property
    def soc(self) -> float | None:
        """State of charge (%): first source having it, None unless fresh.

        No fallback on "battery" when "es" is too old: read less often, it
        would give an even older value.
        """
        for category, field in SOC_SOURCES:
            value = ((self.data or {}).get(category) or {}).get(field)
            if value is not None:
                return value if self.is_category_fresh(category) else None
        return None

    @property
    def rated_capacity(self) -> float | None:
        """Rated capacity (Wh): static, so its last valid value."""
        return self.sanitizer.last_valid("battery", "rated_capacity")

    @property
    def available_capacity(self) -> float | None:
        """Energy the battery can still store (Wh)."""
        return None if self.soc is None else capacity_share_wh(100 - self.soc, self.rated_capacity)

    @property
    def remaining_capacity(self) -> float | None:
        """Energy left in the battery (Wh), as fresh as the state of charge.

        Computed: Bat.GetStatus gives it, but is read once per hour. Within
        81 Wh of its value over three days on three batteries.
        """
        return capacity_share_wh(self.soc, self.rated_capacity)

    # ---- device identity -------------------------------------------------

    @property
    def device_id(self) -> str | None:
        """MAC identifying this battery (entity unique_id prefix, device identifier)."""
        return self.battery.key

    def _check_identity(self, device_info: dict) -> None:
        """Raise a repair issue if the battery at this IP is another one."""
        if not self.device_id:
            return
        answered = device_key(device_info)
        if not answered:
            return
        issue_id = identity_issue_id(self.device_id)
        if _clean_mac(answered) == _clean_mac(self.device_id):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            self._identity_reported = None
            return
        if self._identity_reported == answered:
            return  # already reported: log and repair issue once
        self._identity_reported = answered
        _LOGGER.warning(
            "Battery at %s answers with MAC %s instead of the configured %s "
            "(replaced battery or IP address reassigned)",
            self.api.host, answered, self.device_id,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="identity_mismatch",
            translation_placeholders={
                "host": str(self.api.host),
                "configured": str(self.device_id),
                "answered": str(answered),
            },
        )

    def _update_device_version(self, device_info: dict) -> None:
        """Track firmware/model changes without reloading the integration."""
        new_firmware = device_info.get("ver")
        new_model = device_info.get("device")
        firmware_changed = new_firmware is not None and new_firmware != self.firmware_version
        model_changed = new_model is not None and new_model != self.device_model
        if not (firmware_changed or model_changed):
            return

        _LOGGER.info(
            "%s: firmware %s -> %s, model %s -> %s",
            self.name, self.firmware_version, new_firmware, self.device_model, new_model,
        )
        if firmware_changed:
            self.firmware_version = new_firmware
        if model_changed:
            self.device_model = new_model
        self.compatibility = CompatibilityMatrix(
            device_model=self.device_model,
            firmware_version=self.firmware_version,
        )
        self._update_registry_version()
        if self.config_entry:
            self._store_version()

    def _update_registry_version(self) -> None:
        """Show the current firmware and model on the Home Assistant device."""
        if not self.device_id:
            return
        registry = dr.async_get(self.hass)
        device = device_by_identifier(
            registry, self.device_id, self.config_entry.entry_id if self.config_entry else None,
        )
        if device:
            registry.async_update_device(
                device.id, sw_version=str(self.firmware_version), model=self.device_model,
            )

    def _store_version(self) -> None:
        """Keep the current firmware and model in the config entry, without a reload."""
        new_data = dict(self.config_entry.data)
        if CONF_DEVICES in new_data:
            devices = []
            for device in new_data[CONF_DEVICES]:
                if device_key(device) == self.device_id:
                    device = {**device, "firmware": self.firmware_version, "device": self.device_model}
                devices.append(device)
            new_data[CONF_DEVICES] = devices
        else:
            new_data["firmware"] = self.firmware_version
            new_data["device"] = self.device_model
        # Storing the new version must not reload the entry (that made every
        # Marstek entity unavailable); see async_reload_entry in __init__.py.
        # Only a loaded entry has an update listener to consume the flag.
        loaded = self.config_entry.entry_id in loaded_entries(self.hass)
        runtime_data: MarstekRuntimeData | None = (
            self.config_entry.runtime_data if loaded else None
        )
        if runtime_data is not None:
            runtime_data.skip_reload = True
        updated = self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
        if not updated and runtime_data is not None:
            # Nothing changed, so no update listener will consume the flag:
            # left set, it would swallow the next real reload.
            runtime_data.skip_reload = False

    def _store_device_info(self, device_info: dict) -> None:
        self._store_category("device", device_info)
        self._check_identity(device_info)
        self._update_device_version(device_info)

    # ---- battery status kept across restarts ------------------------------

    def export_battery_status(self) -> dict[str, Any] | None:
        """Last Bat.GetStatus values and the time they were read."""
        read_at = self.category_last_read.get("battery")
        if read_at is None:
            return None
        return {"read_at": read_at, "values": self.data["battery"]}

    def restore_battery_status(self, saved: dict[str, Any] | None, *, shift: float) -> None:
        """Restore values saved by export_battery_status, with their age.

        A restart then costs no Bat.GetStatus, which silences some batteries.
        ``shift``: seconds between this battery's reads and the first one's.
        """
        self._battery_shift = shift
        read_at, values = (saved or {}).get("read_at"), (saved or {}).get("values")
        if not isinstance(read_at, (int, float)) or not isinstance(values, dict):
            return
        if not 0 <= time.time() - read_at < self._horizon(self._category_period("battery")):
            return  # too old, or read in the future (system clock set back)
        self._store_category("battery", self.sanitizer.sanitize("battery", values, read_at))
        self.category_last_updated["battery"] = self.category_last_read["battery"] = read_at

    # ---- payload processing ----------------------------------------------

    def _scale(self, payload: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
        for field in fields:
            if field in payload:
                payload[field] = self.compatibility.scale_value(payload[field], field)
        return payload

    def _process(self, category: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Scale, validate and complete a payload of one category."""
        payload = dict(payload)
        if category == "es":
            self._scale(payload, ("bat_power",) + ES_COUNTERS)
        elif category == "battery":
            self._scale(payload, ("bat_temp", "bat_capacity", "bat_voltage", "bat_current"))
        payload = self.sanitizer.sanitize(category, payload)
        if category == "es" and payload.get("bat_power") is None:
            payload["bat_power"] = derive_battery_power(payload)
            payload["bat_power_derived"] = payload["bat_power"] is not None
        return payload

    # ---- cache and publication ---------------------------------------------

    def _store_category(self, category: str, payload: Any, *, read: bool = True) -> None:
        """Write one category to the cache, now.

        The only writer of ``self.data``: no copy of the cache is ever kept
        across a network wait, so concurrent writers (poll, mode change,
        read-back) never overwrite each other with older values.
        ``read``: the payload was read from the battery (polling schedule).
        """
        if self.data is None:
            self.data = {}
        self.data[category] = payload
        now = time.time()
        self.category_last_updated[category] = now
        if read:
            self.category_last_read[category] = now

    def set_publisher(self, publisher: Callable[[], None] | None) -> None:
        """Also notify another coordinator on each publication (the system)."""
        self._publisher = publisher

    def _publish(self) -> None:
        """Notify this battery's entities, then the system, without polling."""
        if self._stopped:
            return  # entry unloaded: nothing published any more
        self.async_set_updated_data(self.data)
        if self._publisher is not None:
            self._publisher()

    async def _fetch(self, category: str, timeout: float | None = None) -> bool | None:
        """Read one category and store its processed result.

        True: stored. False: answered without usable data (JSON-RPC error).
        None: no answer.
        """
        self.category_last_attempt[category] = time.monotonic()
        if category == "battery":
            self._battery_wanted = False  # one attempt per order not followed
        try:
            result = await getattr(self.api, CATEGORY_REQUESTS[category])(timeout=timeout)
        except MarstekResponseError as err:
            _LOGGER.debug("%s: %s request refused: %s", self.name, category, err)
            self._answered()
            return False
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("%s: %s request failed: %s", self.name, category, err)
            return None
        if result is None:
            return None
        self._answered()
        if not result:
            return False
        try:
            self._store_read(category, result)
        except Exception:  # noqa: BLE001  unexpected content
            _LOGGER.exception("%s: unusable %s answer, keeping old values", self.name, category)
            return False
        return True

    def _store_read(self, category: str, result: dict[str, Any]) -> None:
        """Process and store the answer of one category."""
        if category == "device":
            self._store_device_info(result)
            return
        payload = self._process(category, result)
        if category == "mode":
            self._check_mode_change(payload.get("mode"))
            self._mode_unconfirmed = False
            self._mode_read_at = time.monotonic()
        self._store_category(category, payload)

    async def _async_read_and_publish(self, category: str) -> None:
        """Read one category outside a poll; published if the battery answered."""
        if await self._fetch(category) is not None:
            self._publish()

    # ---- mode change tracking --------------------------------------------

    def _remember_command(self, config: dict[str, Any]) -> None:
        """Keep the last accepted mode command (see _check_mode_change)."""
        passive = config.get("passive_cfg") or {}
        now = time.monotonic()
        previous = self._last_command
        repeated = previous is not None and (
            (previous["mode"], previous["power"]) == (config.get("mode"), passive.get("power"))
        )
        self._last_command = {
            "mode": config.get("mode"),
            "monotonic": now,
            # The same order repeated every minute keeps the date of the first.
            "since": previous["since"] if repeated else now,
            "power": passive.get("power"),
            "cd_time": passive.get("cd_time"),
        }

    def _command_age(self) -> float | None:
        """Seconds since the last accepted mode command, None without one."""
        if self._last_command is None:
            return None
        return time.monotonic() - self._last_command["monotonic"]

    def _passive_expired(self) -> bool:
        """The last command is a Passive one whose duration is over."""
        command = self._last_command
        return (
            command is not None
            and command["mode"] == MODE_PASSIVE
            and command["cd_time"] is not None
            and self._command_age() >= command["cd_time"]
        )

    def _command_contradiction(self) -> str | None:
        """How the battery contradicts the last command (Passive), None if it does not.

        "expired": its duration is over and the mode was not read since.
        "active": power although 0 W is commanded. "idle" / "reversed": no
        power, or power the other way (grid power > 0: discharging, like the
        command). None once the mode read shows that it left Passive.
        """
        command = self._last_command
        if command is None or command["mode"] != MODE_PASSIVE:
            return None
        if not self._mode_unconfirmed and self._last_read_mode != MODE_PASSIVE:
            return None
        if self._passive_expired() and (
            self._mode_read_at < command["monotonic"] + command["cd_time"]
        ):
            return "expired"
        commanded, measured = command["power"], self.data["es"].get("ongrid_power")
        if commanded is None or measured is None:
            return None
        if time.monotonic() - command["since"] <= PASSIVE_CHECK_MIN_AGE:
            return None
        if commanded == 0:
            return "active" if abs(measured) > PASSIVE_CHECK_POWER_W else None
        followed = measured if commanded > 0 else -measured
        if followed < -PASSIVE_CHECK_POWER_W:
            return "reversed"
        # Half the command below 100 W: a battery following 30 W is not idle.
        return "idle" if followed < min(PASSIVE_CHECK_POWER_W, abs(commanded) / 2) else None

    def _check_mode_change(self, mode: str | None) -> None:
        """Fire EVENT_MODE_CHANGED when a read mode differs from the last one.

        Tells apart changes commanded by Home Assistant, the end of a
        passive period, and changes made elsewhere (app, firmware).
        """
        if mode is None:
            return
        previous, self._last_read_mode = self._last_read_mode, mode
        if previous is None or previous == mode:
            return
        command = self._last_command
        since = None if command is None else round(self._command_age(), 1)
        # Commanded: the mode of the last accepted command, seen within the
        # window, or at the first read since that command (polls abandoned
        # or a read-back skipped may push that read past the window) as long
        # as that read is not later than the mode's staleness horizon.
        commanded = command is not None and command["mode"] == mode and (
            since < MODE_COMMAND_WINDOW
            or (
                self._mode_unconfirmed
                and since < self._horizon(self._category_period("mode"))
            )
        )
        passive_expired = self._passive_expired()
        self.hass.bus.async_fire(
            EVENT_MODE_CHANGED,
            {
                "device_mac": self.device_id,
                "host": self.api.host,
                "from_mode": previous,
                "to_mode": mode,
                "commanded": commanded,
                "last_command_mode": command["mode"] if command else None,
                "seconds_since_command": since,
                "passive_expired": passive_expired,
                "soc": self.soc,
                "ongrid_power": ((self.data or {}).get("es") or {}).get("ongrid_power"),
            },
        )
        if not commanded and not passive_expired:
            _LOGGER.info(
                "Mode change not commanded by Home Assistant: %s %s -> %s "
                "(%s s after last command %s)",
                self.device_id, previous, mode, since,
                command["mode"] if command else None,
            )

    async def async_poll_mode(self) -> None:
        """Read the operating mode now (after a mode change) and publish it."""
        await self._async_read_and_publish("mode")

    def schedule_mode_read_back(self, commanded_mode: str | None) -> None:
        """Read the mode back in the background, without waiting for it.

        Skipped when the battery was last read in the commanded mode: right
        after the command the read-back could only confirm it (no event),
        and ES.GetMode must stay rare (resets reported on Venus V148). A
        Passive command repeated every minute then costs no read; a battery
        leaving the mode by itself is still seen by the periodic read and by
        the power check of each poll (_command_contradiction). Never with the
        poll_mode option off: the mode is then never read.
        """
        if not self.poll_mode:
            return
        if commanded_mode is not None and commanded_mode == self._last_read_mode:
            _LOGGER.debug(
                "%s: no read-back, mode %s already read", self.name, commanded_mode,
            )
            return
        self._read_mode_back()

    def _read_mode_back(self) -> None:
        """One read-back at a time: the pending one also shows what came since.

        A battery waking up may answer many failed orders at once: one read
        each would delay the next order for minutes.
        """
        if self._read_back is None or self._read_back.done():
            self._read_back = self._async_spawn(self.async_poll_mode(), "mode read-back")

    def _refused(self, target: Any, mode: str | None, detail: str = "") -> None:
        """The battery answered but refused the mode: reachable, then raise."""
        self._answered()
        self._publish()
        raise HomeAssistantError(f"Battery {target} refused the change to {mode} mode{detail}")

    async def async_set_mode(self, config: dict[str, Any], read_back: bool = True) -> None:
        """Change the operating mode: the single path for buttons and services.

        The API already retries ES.SetMode; nothing is retried here. Raises
        HomeAssistantError with distinct messages for a refusal and for a
        missing answer.
        """
        mode = config.get("mode")
        target = self.device_id or self.api.host
        try:
            accepted = await self.api.set_es_mode(config)
        except MarstekResponseError as err:  # an answer: a refusal
            self._refused(target, mode, f": {err}")
        except MarstekClientClosed as err:
            raise HomeAssistantError(
                f"{self.name}: the Marstek integration is reloading or stopping, "
                f"change to {mode} mode not sent or not confirmed"
            ) from err
        except MarstekAPIError as err:
            raise HomeAssistantError(
                f"Battery {target} did not answer the change to {mode} mode: {err}"
            ) from err
        except Exception as err:  # noqa: BLE001  socket errors
            raise HomeAssistantError(
                f"Battery {target} could not be reached for the change to {mode} mode: {err}"
            ) from err
        if not accepted:
            self._refused(target, mode)
        # An answer (accepted or refused) shows the battery reachable at once.
        self._answered()

        _LOGGER.info("%s: mode change to %s accepted", self.name, mode)
        self._remember_command(config)
        self._mode_unconfirmed = True  # until the next read of the mode
        current = (self.data or {}).get("mode") or {}
        # Local state, not a read: it does not postpone the periodic ES.GetMode.
        self._store_category(
            "mode", {**current, **mode_state_from_config(config)}, read=False,
        )
        self._publish()
        if read_back:
            self.schedule_mode_read_back(mode)

    # ---- own clock -------------------------------------------------------

    @callback
    def _on_late_set_mode(self, config: dict[str, Any], applied: bool) -> None:
        """ES.SetMode answered after it failed: the battery is reachable.

        Applied: remembered as the last command (the mode read next is
        commanded), then the mode is read back (not once stopped, nor with
        poll_mode off). Refused: nothing more.
        """
        self._answered()
        if applied:
            self._remember_command(config)
            self._mode_unconfirmed = True
        self._publish()
        if not applied or not self.poll_mode:
            return
        self._read_mode_back()

    @callback
    def async_start(self) -> None:
        """Poll now, then every scan_interval seconds measured start to start.

        The first poll runs in the background: setup never waits for a
        battery, and a silent battery keeps being polled (circuit breaker).
        """
        self._clock_started_at = time.time()
        self._unsub_clock = async_track_time_interval(
            self.hass,
            self._async_on_clock,
            timedelta(seconds=self.scan_interval),
            name=f"{self.name} poll",
            cancel_on_shutdown=True,
        )
        self._async_on_clock(None)

    @callback
    def _async_on_clock(self, _now: Any) -> None:
        """Due time of the clock (or its start): poll, then one read half-way.

        async_poll skips the due time if a poll still runs.
        """
        self._half_read_allowed = False  # until this poll gets an answer
        self._cancel_half_timer()
        self._unsub_half = async_call_later(
            self.hass,
            self.scan_interval / 2,
            HassJob(self._async_on_half_interval, cancel_on_shutdown=True),
        )
        self._async_spawn(self._async_poll_and_publish(scheduled=True), "poll")

    @callback
    def _async_on_half_interval(self, _now: Any) -> None:
        """Half-way between two due times of the clock."""
        self._unsub_half = None
        self._async_spawn(self._async_half_read(), "half-interval read")

    @callback
    def _cancel_half_timer(self) -> None:
        if self._unsub_half is not None:
            self._unsub_half()
            self._unsub_half = None

    async def _async_half_read(self) -> None:
        """Read at most one due category: the one attempted the longest ago.

        By attempt, not by success: a category that always fails must not
        starve the others. Nothing is sent when the last poll got no answer
        or read the mode instead, nor during a poll or a battery outage.
        """
        if (
            not self._half_read_allowed
            or self.api.breaker_tripped
            or self._poll_lock.locked()
        ):
            return
        async with self._poll_lock:
            category = min(self._due_categories(), key=self._read_priority, default=None)
            if category is not None:
                await self._async_read_and_publish(category)

    def _async_spawn(self, coro: Any, what: str) -> asyncio.Task | None:
        """Background task of this battery (poll, sync, read-back).

        The only way this battery starts work in the background: async_stop
        cancels every such task, and none starts once stopped.
        """
        if self._stopped:
            coro.close()
            return None
        task = self.hass.async_create_background_task(coro, f"{self.name} {what}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def async_stop(self) -> None:
        """Stop the clock and its timer, cancel running polls (entry unload)."""
        self._stopped = True
        if self._unsub_clock is not None:
            self._unsub_clock()
            self._unsub_clock = None
        self._cancel_half_timer()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def async_sync(self) -> None:
        """Full poll now (request_data_sync), after a running one; clock unchanged."""
        self.force_full_poll()
        task = self._async_spawn(self._async_poll_and_publish(wait=True), "sync")
        if task is None:
            return
        try:
            await task
        except asyncio.CancelledError:
            if not self._stopped:
                raise  # the caller itself was cancelled

    async def _async_poll_and_publish(self, *, scheduled: bool = False, wait: bool = False) -> None:
        """Poll, then publish: this battery's entities, then the system.

        The only "poll then publish" path (clock, sync, update_entity).
        Published when the battery took its turn, even with the breaker
        open (nothing read, freshness evaluated again); not when the poll
        did not run (another one running, entry unloaded).
        """
        if await self.async_poll(scheduled=scheduled, wait=wait) is not None:
            self._publish()

    async def _async_update_data(self) -> dict[str, Any]:
        """Refresh of this coordinator (update_entity): poll, then publish.

        DataUpdateCoordinator notifies nothing more (always_update False and
        the same cache object): a refresh skipped because a poll is running
        publishes nothing.
        """
        await self._async_poll_and_publish()
        return self.data

    async def async_poll(self, *, scheduled: bool = False, wait: bool = False) -> bool | None:
        """Poll this battery once (see _read_categories).

        True: polled. False: circuit breaker open, nothing read (it lets one
        probe through every probe interval). None: not run, because another
        poll of this battery is running (two polls never overlap; with
        ``wait`` this one runs after it) or the entry is unloaded.
        ``scheduled``: due time of the clock. Publishes nothing.
        """
        if not self.api.is_available:
            _LOGGER.debug(
                "Skipping update for %s: %d consecutive failures",
                self.device_id, self.api.consecutive_failures,
            )
            return False
        if self._poll_lock.locked() and not wait:
            _LOGGER.debug(
                "%s: poll already running, due time or refresh skipped", self.name,
            )
            return None
        async with self._poll_lock:
            if self._stopped:  # waited for the lock while the entry unloaded
                return None
            self.data = await self._poll(scheduled)
        return True

    async def _poll(self, scheduled: bool) -> dict[str, Any]:
        """Read what this poll must read, then update the diagnostics.

        Inter-command spacing is handled by MarstekUDPClient's request_delay
        and its lock guarantees one command in flight per battery.
        """
        now = time.time()
        if scheduled:
            # Real cadence, start to start of the clock's polls (a
            # skipped due time shows); other polls (sync) do not count.
            if self._last_scheduled_start is not None:
                measured = now - self._last_scheduled_start
                self._actual_interval = (
                    measured if self._actual_interval is None
                    else 0.8 * self._actual_interval + 0.2 * measured
                )
            self._last_scheduled_start = now
        self._last_update_start = now

        # Not "self.data is None": a mode change may fill the cache first.
        first = self.update_count == 0
        sync_request = self._force_since
        await self._read_categories(first, scheduled)
        if self._force_since == sync_request:
            self._force_since = None  # request made before this poll: served
        self.update_count += 1
        if first and not self.answered_since_start:
            _LOGGER.warning(
                "%s: no answer to the first poll, retrying in background", self.name,
            )

        diagnostic_data = {
            "target_interval": self.scan_interval,
            "actual_interval": self._actual_interval,
            "rejected_values": dict(self.sanitizer.rejected),
            "counter_resets_accepted": dict(self.sanitizer.resets_accepted),
        }
        diagnostic_data.update(_command_diagnostics("es", self.api.get_command_stats(METHOD_ES_STATUS)))
        diagnostic_data.update(_command_diagnostics("bat", self.api.get_command_stats(METHOD_BATTERY_STATUS)))
        self._store_category("_diagnostic", diagnostic_data, read=False)
        return self.data

    async def _read_categories(self, first: bool, scheduled: bool) -> None:
        """Requests of one poll, abandoned at the first one left unanswered.

        Clock polls read "es" only, the battery freezing after a burst of
        requests: the rest is read one by one between two polls
        (_async_half_read). The first poll and the requested ones (sync,
        update_entity) read every due category in a burst.
        """
        self._half_read_allowed = False
        # One short window until the battery answers once.
        timeout = FIRST_POLL_TIMEOUT if first and not self.answered_since_start else None
        # Identity first: the scaling of the values depends on it.
        if first and await self._fetch("device", timeout) is None:
            return
        es_read = await self._fetch("es")
        if es_read is None:
            return
        mode_read = await self._check_command(es_read)
        if mode_read is None:
            return
        if scheduled and not first and self._force_since is None:
            return
        for category in self._due_categories():
            if (category == "device" and first) or (category == "mode" and mode_read):
                continue  # just read
            if await self._fetch(category) is None:
                return

    async def _check_command(self, es_read: bool) -> bool | None:
        """Read the mode if the power just read contradicts the last command.

        True: read or refused. False: no need. None: no answer.
        """
        contradiction = self._command_contradiction() if es_read and self.poll_mode else None
        known = contradiction == self._checked_contradiction
        # "idle" may last (full battery told to charge): one read, then the
        # periodic one. The others mean a battery out of control: read at
        # every poll until it is seen out of Passive.
        contradicted = contradiction is not None and not (known and contradiction == "idle")
        # That read replaces the half-interval one the first time only: a
        # lasting contradiction must not starve the other categories.
        self._half_read_allowed = not contradicted or contradiction == self._last_contradiction
        self._last_contradiction = contradiction
        if not contradicted:
            if contradiction is None and es_read:
                self._checked_contradiction = None
            return False
        mode_read = await self._fetch("mode")
        if mode_read:
            self._checked_contradiction = contradiction
            self._want_battery_flags(contradiction)
        return None if mode_read is None else True


def _command_diagnostics(prefix: str, stats: dict[str, Any] | None) -> dict[str, Any]:
    """Transform command stats into diagnostic fields."""
    if not stats:
        return {}
    total_attempts = stats.get("total_attempts", 0)
    total_success = stats.get("total_success", 0)
    last_success = stats.get("last_success")
    return {
        f"{prefix}_last_latency": stats.get("last_latency"),
        f"{prefix}_last_attempt": stats.get("last_attempt"),
        f"{prefix}_last_success": None if last_success is None else int(bool(last_success)),
        f"{prefix}_timeout_total": stats.get("total_timeouts", 0),
        f"{prefix}_success_total": total_success,
        f"{prefix}_request_total": total_attempts,
        f"{prefix}_success_rate": (total_success / total_attempts) * 100 if total_attempts else None,
        f"{prefix}_last_error": stats.get("last_error"),
        f"{prefix}_resend_total": stats.get("total_resends", 0),
        f"{prefix}_duplicate_total": stats.get("duplicate_responses", 0),
        f"{prefix}_late_total": stats.get("late_responses", 0),
    }
