"""Data update coordinator for Marstek Local API."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
import logging
import random
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import MarstekAPIError, MarstekUDPClient
from .compatibility import CompatibilityMatrix
from .const import (
    BATTERY_STATE_CHARGING,
    BATTERY_STATE_DISCHARGING,
    BATTERY_STATE_IDLE,
    COMMAND_TIMEOUT,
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
    METHOD_BATTERY_STATUS,
    METHOD_ES_STATUS,
    MODE_AI,
    MODE_AUTO,
    MODE_COMMAND_WINDOW,
    MODE_MANUAL,
    MODE_PASSIVE,
    STALENESS_MISSED_POLLS,
    STORAGE_SAVE_DELAY,
    STORAGE_VERSION,
    UPDATE_INTERVAL_FAST,
    UPDATE_INTERVAL_MEDIUM,
    UPDATE_INTERVAL_SLOW,
)
from .device_capabilities import device_supports
from .sanitize import (
    ES_COUNTERS,
    PayloadSanitizer,
    SystemCounters,
    available_capacity_wh,
    battery_state,
    derive_battery_power,
)

_LOGGER = logging.getLogger(__name__)

# Staggering: spread the start of each device's polling cycle so multiple
# batteries do not all hammer their respective UDP stacks at the same instant
# (which can starve concurrent channels like CT/EM on the firmware side).
STAGGER_MIN_STEP = 0.5
STAGGER_MAX_STEP = 3.0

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
CATEGORY_TIERS: dict[str, str] = {
    "es": TIER_FAST,
    "battery": TIER_FAST,
    "em": TIER_MEDIUM,
    "pv": TIER_MEDIUM,
    "mode": TIER_MEDIUM,
    "device": TIER_SLOW,
    "wifi": TIER_SLOW,
    "ble": TIER_SLOW,
}
STATIC_CATEGORIES = frozenset({"device", "wifi", "ble", "_diagnostic"})


def device_key(device: Mapping[str, Any]) -> str | None:
    """Return the identifier under which a configured device is stored."""
    return device.get("ble_mac") or device.get("wifi_mac")


@dataclass(frozen=True, kw_only=True)
class BatteryConfig:
    """One battery of a config entry, as configured (entry data).

    ``key``: Bluetooth MAC, else Wi-Fi MAC: prefix of the entity unique_id
    and identifier of the Home Assistant device. ``device_name``: name of
    that device ("Marstek <model>" for a one-battery entry, followed by the
    last 4 MAC digits in a multi-battery entry).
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


def _clean_mac(mac: str | None) -> str:
    return (mac or "").replace(":", "").lower()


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
    """Publish data without postponing the next scheduled poll.

    DataUpdateCoordinator.async_set_updated_data restarts the refresh timer.
    Mode changes (buttons, services, automations calling them every minute)
    publish cached data; with the stock behaviour the batteries were then
    never polled again.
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
    """Polls the batteries of one config entry and computes the system values.

    One coordinator type whatever the number of batteries: a one-battery
    entry is a list of one. The "Marstek System" device and its aggregate
    entities only exist for multi-battery entries (``has_system_device``).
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
        self._store: Store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{config_entry.entry_id}"
        )

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="Marstek System",
            update_interval=timedelta(seconds=scan_interval),
        )

    async def async_setup(self) -> None:
        """Set up one coordinator per battery and restore saved counters."""
        stored = (await self._store.async_load()) or {}
        self.system_counters.load_state(stored.get("system"))

        for battery in self.batteries:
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
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Failed to connect to device %s: %s", battery.key, err)
                continue

            coordinator = MarstekDataUpdateCoordinator(
                self.hass,
                api,
                battery,
                scan_interval=self.scan_interval,
                config_entry=self.config_entry,
            )
            coordinator.sanitizer.load_state((stored.get("devices") or {}).get(battery.key))
            # The system recomputes its aggregates on each battery publication.
            coordinator.set_publisher(self.async_publish)
            self.device_coordinators[battery.key] = coordinator

        if not self.device_coordinators:
            raise ConfigEntryNotReady(
                "Failed to connect to Marstek device(s) at "
                + ", ".join(battery.host for battery in self.batteries)
            )

    async def async_close(self) -> None:
        """Stop every coordinator and close every socket (entry unload).

        Order matters: stop polling first, then close.
        """
        for coordinator in self.device_coordinators.values():
            try:
                await coordinator.async_shutdown()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Error shutting down device coordinator: %s", err)
            try:
                await coordinator.api.disconnect()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Error disconnecting device API: %s", err)
        try:
            await self.async_shutdown()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Error shutting down system coordinator: %s", err)

    @property
    def scan_interval(self) -> float:
        """Nominal seconds between two poll cycles."""
        return self.update_interval.total_seconds() if self.update_interval else DEFAULT_SCAN_INTERVAL

    @property
    def system_unique_id(self) -> str:
        """Prefix of the system entities' unique_id (sorted battery keys)."""
        return "_".join(sorted(str(key) for key in self.device_coordinators))

    def any_device_supports(self, capability: str | None) -> bool:
        """Return True if at least one battery has the capability."""
        return any(
            device_supports(coordinator.device_model, capability)
            for coordinator in self.device_coordinators.values()
        )

    def _compute_stagger_step(self) -> float:
        """Spread N devices over roughly scan_interval / 5, within bounds."""
        n = max(1, len(self.device_coordinators))
        raw = self.scan_interval / (n * 5)
        return max(STAGGER_MIN_STEP, min(STAGGER_MAX_STEP, raw))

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
        bat_fresh = [c.data.get("battery", {}) for c in coordinators if c.is_category_fresh("battery")]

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
        rated_all = [
            c.sanitizer.last_valid("battery", "rated_capacity") for c in coordinators
        ]
        rated_all = [r for r in rated_all if r]
        aggregates["total_rated_capacity"] = sum(rated_all) if rated_all else None

        weighted = [
            (b.get("soc"), b.get("rated_capacity"), b.get("bat_capacity"))
            for b in bat_fresh
            if b.get("soc") is not None and b.get("rated_capacity")
        ]
        fresh_rated = sum(r for _, r, _ in weighted)
        if fresh_rated > 0:
            aggregates["average_soc"] = sum(soc * r for soc, r, _ in weighted) / fresh_rated
            aggregates["total_available_capacity"] = sum(
                available_capacity_wh(soc, r) for soc, r, _ in weighted
            )
        else:
            aggregates["average_soc"] = None
            aggregates["total_available_capacity"] = None
        remaining = [rem for _, _, rem in weighted if rem is not None]
        aggregates["total_remaining_capacity"] = sum(remaining) if remaining else None
        aggregates["fresh_devices"] = len(es_fresh)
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
        """Publish the current device data without polling the batteries.

        No counter save here: a publication (mode change) does not change
        the counters, and Store.async_delay_save restarts its delay on each
        call, so a command every minute would postpone the save until stop.
        Counters are saved after each poll cycle (_async_update_data).
        """
        self.async_set_updated_data(self._build_data())

    def _schedule_save(self) -> None:
        """Persist counters (debounced) so totals survive restarts."""
        self._store.async_delay_save(
            lambda: {
                "system": self.system_counters.export_state(),
                "devices": {
                    mac: coordinator.sanitizer.export_state()
                    for mac, coordinator in self.device_coordinators.items()
                },
            },
            STORAGE_SAVE_DELAY,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Update data from all batteries with staggered start times."""
        coordinators_items = list(self.device_coordinators.items())
        stagger_step = self._compute_stagger_step()

        async def update_device(
            idx: int,
            mac: str,
            coordinator: MarstekDataUpdateCoordinator,
        ) -> None:
            try:
                offset = idx * stagger_step + random.uniform(0, 0.5)
                if offset > 0:
                    await asyncio.sleep(offset)
                # The battery's own polling path (breaker, no overlap); the
                # publication waits for the end of the cycle (below).
                await coordinator.async_poll()
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Error updating device %s: %s", mac, err)

        await asyncio.gather(
            *(update_device(idx, mac, coord) for idx, (mac, coord) in enumerate(coordinators_items)),
            return_exceptions=True,
        )

        # Each battery's entities, then (by returning) the system's: same
        # moment as before, at the end of the cycle. A silent battery's
        # entities are refreshed too, so their freshness is re-evaluated.
        for coordinator in self.device_coordinators.values():
            coordinator.async_notify()

        self.update_count += 1
        data = self._build_data()
        self._schedule_save()
        return data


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

        No refresh timer of its own (``update_interval`` None): the system
        coordinator polls the batteries; ``scan_interval`` sets the tiers.
        """
        self.api = api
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
        self._last_read_mode: str | None = None
        # Last cache write of each category (display freshness), and last
        # successful read from the battery (polling schedule): an accepted
        # mode command updates the first only.
        self.category_last_updated: dict[str, float] = {}
        self.category_last_read: dict[str, float] = {}
        self._force_full_poll = False
        self._full_poll = False  # the running poll reads every category
        self._poll_lock = asyncio.Lock()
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

        super().__init__(hass, _LOGGER, config_entry=config_entry, name=name)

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

    def _tier_period(self, tier: str) -> float:
        """Effective period of a tier, using the measured cycle length."""
        cycle = max(self.scan_interval, self._actual_interval or 0.0)
        return TIER_MULTIPLIERS[tier] * cycle

    def _category_due(self, category: str, now: float) -> bool:
        """True when the last successful read of a category is too old.

        A failed read leaves the category due, so it is retried at the
        next cycle instead of one full tier period later. Only reads count:
        the local state written after an accepted mode command must not
        postpone ES.GetMode, or a controller commanding every minute would
        hide a battery leaving the commanded mode by itself.
        """
        if self._full_poll or self._force_full_poll:
            return True
        last = self.category_last_read.get(category)
        if last is None:
            return True
        nominal = TIER_MULTIPLIERS[CATEGORY_TIERS[category]] * self.scan_interval
        return now - last >= nominal - self.scan_interval / 2

    def force_full_poll(self) -> None:
        """Every category due: in the running poll and the next one (sync request)."""
        self._force_full_poll = True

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
        last_update = self.category_last_updated.get(category)
        if last_update is None:
            return False
        period = self._tier_period(CATEGORY_TIERS.get(category, TIER_FAST))
        return time.time() - last_update < (STALENESS_MISSED_POLLS + 0.5) * period

    def seconds_since_last_message(self) -> int | None:
        """Seconds since the last successful answer of this battery."""
        if self.last_message_timestamp is None:
            return None
        return int(time.time() - self.last_message_timestamp)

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
        issue_id = f"identity_{_clean_mac(self.device_id)}"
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

        device_id = self.device_id
        if device_id:
            registry = dr.async_get(self.hass)
            device = registry.async_get_device(identifiers={(DOMAIN, device_id)})
            if device:
                registry.async_update_device(
                    device.id, sw_version=str(self.firmware_version), model=self.device_model,
                )

        if not self.config_entry:
            return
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

    def async_notify(self) -> None:
        """Notify this battery's entities of the current cache."""
        self.async_set_updated_data(self.data)

    def _publish(self) -> None:
        """Notify this battery's entities, then the system, without polling."""
        self.async_notify()
        if self._publisher is not None:
            self._publisher()

    async def _fetch(
        self,
        category: str,
        request,
        kwargs: dict[str, Any],
    ) -> bool:
        """Run one request and store its processed result. True on success."""
        try:
            result = await request(**kwargs)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("%s: %s request failed: %s", self.name, category, err)
            return False
        if not result:
            return False
        payload = self._process(category, result)
        if category == "mode":
            self._check_mode_change(payload.get("mode"))
        self._store_category(category, payload)
        return True

    # ---- mode change tracking --------------------------------------------

    def _remember_command(self, config: dict[str, Any]) -> None:
        """Keep the last accepted mode command (see _check_mode_change)."""
        passive = config.get("passive_cfg") or {}
        self._last_command = {
            "mode": config.get("mode"),
            "monotonic": time.monotonic(),
            "timestamp": time.time(),
            "power": passive.get("power"),
            "cd_time": passive.get("cd_time"),
        }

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
        since = None if command is None else round(time.monotonic() - command["monotonic"], 1)
        commanded = command is not None and command["mode"] == mode and since < MODE_COMMAND_WINDOW
        passive_expired = (
            command is not None
            and command["mode"] == MODE_PASSIVE
            and command["cd_time"] is not None
            and since >= command["cd_time"]
        )
        data = self.data or {}
        es = data.get("es") or {}
        soc = es.get("bat_soc")
        if soc is None:
            soc = (data.get("battery") or {}).get("soc")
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
                "soc": soc,
                "ongrid_power": es.get("ongrid_power"),
            },
        )
        if not commanded and not passive_expired:
            _LOGGER.info(
                "Mode change not commanded by Home Assistant: %s %s -> %s "
                "(%s s after last command %s)",
                self.device_id, previous, mode, since,
                command["mode"] if command else None,
            )

    async def _fetch_device_info(self, kwargs: dict[str, Any], log_level: int) -> bool:
        """Read Marstek.GetDevice (identity and version checks). True on success."""
        try:
            device_info = await self.api.get_device_info(**kwargs)
        except Exception as err:  # noqa: BLE001
            _LOGGER.log(log_level, "%s: failed to get device info: %s", self.name, err)
            return False
        if not device_info:
            return False
        self._store_device_info(device_info)
        return True

    async def async_poll_mode(self) -> None:
        """Read the operating mode now (after a mode change) and publish it."""
        if await self._fetch("mode", self.api.get_es_mode, {}):
            self.last_message_timestamp = time.time()
            self._publish()

    def schedule_mode_read_back(self, commanded_mode: str | None) -> None:
        """Read the mode back in the background, without waiting for it.

        Skipped when the battery was last read in the commanded mode: right
        after the command the read-back could only confirm it (no event),
        and ES.GetMode must stay rare (resets reported on Venus V148). A
        Passive command repeated every minute then costs no read; the
        periodic poll, scheduled on real reads, still shows a battery that
        left the mode by itself.
        """
        if commanded_mode is not None and commanded_mode == self._last_read_mode:
            _LOGGER.debug(
                "%s: no read-back, mode %s already read", self.name, commanded_mode,
            )
            return
        self.hass.async_create_task(
            self.async_poll_mode(), f"{self.name} mode read-back"
        )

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
        except MarstekAPIError as err:
            raise HomeAssistantError(
                f"Battery {target} did not answer the change to {mode} mode: {err}"
            ) from err
        except Exception as err:  # noqa: BLE001  socket errors
            raise HomeAssistantError(
                f"Battery {target} could not be reached for the change to {mode} mode: {err}"
            ) from err
        if not accepted:
            raise HomeAssistantError(
                f"Battery {target} refused the change to {mode} mode"
            )

        _LOGGER.info("%s: mode change to %s accepted", self.name, mode)
        self._remember_command(config)
        current = (self.data or {}).get("mode") or {}
        # Local state, not a read: it does not postpone the periodic ES.GetMode.
        self._store_category(
            "mode", {**current, **mode_state_from_config(config)}, read=False,
        )
        self._publish()
        if read_back:
            self.schedule_mode_read_back(mode)

    async def _async_update_data(self) -> dict[str, Any]:
        """Refresh of this coordinator (update_entity): poll, then the system.

        Same path as the system cycle (async_poll); the system recomputes
        its aggregates from the new values. Listeners of this battery are
        notified by DataUpdateCoordinator with the returned data.
        """
        if await self.async_poll() and self._publisher is not None:
            self._publisher()
        return self.data

    async def async_poll(self) -> bool:
        """Poll this battery once: the only way its data is read.

        Skipped (False) while the circuit breaker is open (it lets one probe
        through every probe interval) or while a poll of this battery is
        running: two polls never overlap. Publishes nothing.
        """
        if not self.api.is_available:
            _LOGGER.debug(
                "Skipping update for %s: %d consecutive failures",
                self.device_id, self.api.consecutive_failures,
            )
            return False
        if self._poll_lock.locked():
            _LOGGER.debug("%s: poll already running, not started again", self.name)
            return False
        async with self._poll_lock:
            # A sync requested during this poll applies to what remains of it
            # (_category_due) and to the next one (flag left set).
            self._full_poll, self._force_full_poll = self._force_full_poll, False
            try:
                self.data = await self._poll()
            finally:
                self._full_poll = False
        return True

    async def _poll(self) -> dict[str, Any]:
        """Fetch data from the API with time-based polling tiers.

        Inter-command spacing is handled by MarstekUDPClient's request_delay
        and its lock guarantees one command in flight per battery.
        """
        # Not "self.data is None": a mode change may fill the cache first.
        is_first_update = self.update_count == 0
        try:
            now = time.time()
            if self._last_update_start is not None:
                measured = now - self._last_update_start
                # Ignore out-of-cycle refreshes (buttons, services).
                if measured >= self.scan_interval * 0.8:
                    self._actual_interval = (
                        measured if self._actual_interval is None
                        else 0.8 * self._actual_interval + 0.2 * measured
                    )
            self._last_update_start = now

            successes = 0

            def kwargs() -> dict[str, Any]:
                """Short timeout and single attempt until the battery answers once."""
                if is_first_update and not successes:
                    return {"timeout": min(5, COMMAND_TIMEOUT), "max_attempts": 1}
                return {}

            if is_first_update:
                successes += await self._fetch_device_info(kwargs(), logging.WARNING)

            # Fast tier, every cycle: energy system and battery.
            successes += await self._fetch("es", self.api.get_es_status, kwargs())
            successes += await self._fetch("battery", self.api.get_battery_status, kwargs())

            # Medium tier, each category when due.
            if successes or not is_first_update:
                for category, request, enabled in (
                    # EM.GetStatus can be disabled when CT data comes from
                    # elsewhere (poll_em option).
                    ("em", self.api.get_em_status, self.poll_em),
                    # PV.GetStatus only exists on models with a PV input.
                    ("pv", self.api.get_pv_status, device_supports(self.device_model, "pv")),
                    # ES.GetMode polling may be disabled (resets reported on
                    # Venus V148, jaapp/ha-marstek-local-api#111).
                    ("mode", self.api.get_es_mode, self.poll_mode),
                ):
                    if enabled and self._category_due(category, now):
                        successes += await self._fetch(category, request, kwargs())

            # Slow tier, each category when due; wifi/ble only when used.
            if successes:
                if not is_first_update and self._category_due("device", now):
                    successes += await self._fetch_device_info(kwargs(), logging.DEBUG)
                for category, request in (
                    ("wifi", self.api.get_wifi_status),
                    ("ble", self.api.get_ble_status),
                ):
                    if self.is_category_used(category) and self._category_due(category, now):
                        successes += await self._fetch(category, request, kwargs())

            self.update_count += 1
            if successes:
                self.last_message_timestamp = time.time()
            elif is_first_update:
                _LOGGER.warning(
                    "First update did not receive any data from device; "
                    "continuing setup and retrying in background"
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

        except MarstekAPIError as err:
            if is_first_update:
                raise UpdateFailed(f"Error communicating with API: {err}") from err
            _LOGGER.warning("API error during update, keeping old values: %s", err)
            return self.data if self.data else {}
        except Exception as err:
            if is_first_update:
                raise UpdateFailed(f"Unexpected error: {err}") from err
            _LOGGER.error("Unexpected error during update, keeping old values: %s", err, exc_info=True)
            return self.data if self.data else {}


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
    }
