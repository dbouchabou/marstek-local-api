"""Config flow for Marstek Local API integration."""
from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .api import MarstekAPIError, MarstekUDPClient
from .coordinator import device_key
from .const import (
    CONF_DEVICES,
    CONF_PORT,
    DEFAULT_MAX_FAILURES,
    DEFAULT_POLL_EM,
    DEFAULT_POLL_MODE,
    DEFAULT_PORT,
    DEFAULT_REQUEST_DELAY,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .replacement import ReplacementError, async_replace_battery

_LOGGER = logging.getLogger(__name__)

DISCOVER_ALL = "__all__"
MANUAL = "manual"


def _address_schema(host: Any = vol.UNDEFINED, port: int = DEFAULT_PORT) -> vol.Schema:
    """Address form, shared by every step asking for one."""
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=host): cv.string,
            vol.Optional(CONF_PORT, default=port): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=65535)
            ),
        }
    )


def _entry_device(
    host: str, port: int, macs: Mapping[str, Any], model: str | None, firmware: int | None
) -> dict[str, Any]:
    """Configuration of one battery: one-battery entry data, or an item of a list."""
    return {
        CONF_HOST: host,
        CONF_PORT: port,
        "wifi_mac": macs.get("wifi_mac"),
        "ble_mac": macs.get("ble_mac"),
        "device": model,
        "firmware": firmware,
    }


def _entry_devices(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Configured batteries of an entry, a one-battery entry being a list of one."""
    return [dict(device) for device in data.get(CONF_DEVICES, [data])]


def _entry_data(entry: ConfigEntry, devices: list[dict[str, Any]]) -> dict[str, Any]:
    """Data of an entry holding these batteries, in the form it already has."""
    return {**entry.data, CONF_DEVICES: devices} if CONF_DEVICES in entry.data else devices[0]


def _save_devices(hass: HomeAssistant, entry: ConfigEntry, devices: list[dict[str, Any]]) -> None:
    """Store the batteries of an entry; its listener reloads it."""
    hass.config_entries.async_update_entry(entry, data=_entry_data(entry, devices))


def _entry_unique_id(devices: list[dict[str, Any]]) -> str | None:
    """unique_id of an entry holding these batteries."""
    return "_".join(sorted({d["ble_mac"] for d in devices if d.get("ble_mac")})) or None


def _macs(device: Mapping[str, Any]) -> set[str]:
    """Known MAC addresses (Bluetooth, Wi-Fi) of a battery."""
    return {format_mac(device[key]) for key in ("ble_mac", "wifi_mac") if device.get(key)}


def _find_battery(hass: HomeAssistant, battery: Mapping[str, Any]) -> tuple[ConfigEntry, int] | None:
    """Entry and index of an already configured battery, whatever the entry.

    By MAC, else by address: a replaced battery still configured under its
    former MAC is not offered as a new one.
    """
    configured = [
        (entry, index, device)
        for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=False)
        for index, device in enumerate(_entry_devices(entry.data))
    ]
    macs = _macs(battery)
    by_mac = [(entry, index) for entry, index, device in configured if macs & _macs(device)]
    by_host = [
        (entry, index)
        for entry, index, device in configured
        if device[CONF_HOST] == battery[CONF_HOST]
    ]
    return next(iter(by_mac + by_host), None)


def _move_battery(
    devices: list[dict[str, Any]], index: int, answered: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Battery ``index`` at the address where it answered.

    A battery configured at that address takes the former one: the router
    swapped them, and two batteries never share an address.
    """
    former = {key: devices[index][key] for key in (CONF_HOST, CONF_PORT) if key in devices[index]}
    moved = {CONF_HOST: answered[CONF_HOST], CONF_PORT: answered[CONF_PORT]}
    if answered["firmware"]:
        moved["firmware"] = answered["firmware"]
    return [
        {**device, **moved} if position == index
        else {**device, **former} if device[CONF_HOST] == answered[CONF_HOST]
        else device
        for position, device in enumerate(devices)
    ]


def _device_label(device: dict[str, Any]) -> str:
    """Name given by the user, else model of a configured battery."""
    return device.get("name") or device.get("device") or "Device"


async def discover_batteries(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Broadcast discovery with a temporary client (own ephemeral socket).

    It does not disturb the batteries' clients (other sockets). Closed once,
    whatever happens; an error gives an empty list (manual entry offered).
    """
    api = MarstekUDPClient(hass, remote_port=DEFAULT_PORT)
    try:
        await api.connect()
        devices = await api.discover_devices()
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.error("Discovery failed: %s", err, exc_info=True)
        return []
    finally:
        try:
            await api.disconnect()
        except Exception:  # pylint: disable=broad-except
            pass
    _LOGGER.info("Discovered %d device(s): %s", len(devices), devices)
    return devices


async def _discover_new_batteries(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """Discovered batteries not configured yet, by MAC."""
    found = {
        device["mac"]: _entry_device(
            device["ip"], DEFAULT_PORT, device, device["name"], device.get("firmware")
        )
        for device in await discover_batteries(hass)
    }
    return {mac: battery for mac, battery in found.items() if _find_battery(hass, battery) is None}


def _battery_choice(batteries: Mapping[str, Mapping[str, Any]], **first: str) -> vol.Schema:
    """Choice of a discovered battery or of the manual entry."""
    labels = {mac: f"{b['device']} ({b[CONF_HOST]})" for mac, b in batteries.items()}
    return vol.Schema(
        {vol.Required("device"): vol.In({**first, **labels, MANUAL: "Manual IP entry"})}
    )


async def validate_input(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, Any]:
    """Battery answering at an address (temporary ephemeral socket)."""
    host = data[CONF_HOST].strip()
    if not host:  # a client without host would broadcast
        raise CannotConnect("Empty host")
    api = MarstekUDPClient(hass, host, remote_port=data[CONF_PORT])
    try:
        await api.connect()
        info = await api.get_device_info()
    except MarstekAPIError as err:
        _LOGGER.error("Error connecting to Marstek device: %s", err)
        raise CannotConnect from err
    finally:
        await api.disconnect()
    if not info:
        raise CannotConnect("Failed to get device information")
    return _entry_device(host, data[CONF_PORT], info, info.get("device"), info.get("ver"))


async def _async_read_battery(
    hass: HomeAssistant, address: Mapping[str, Any], errors: dict[str, str]
) -> dict[str, Any] | None:
    """validate_input, or None with the error of the form filled."""
    try:
        return await validate_input(hass, address)
    except CannotConnect:
        errors["base"] = "cannot_connect"
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception("Unexpected error reading the battery at %s", address[CONF_HOST])
        errors["base"] = "unknown"
    return None


def _battery_title(battery: Mapping[str, Any]) -> str:
    """Entry title of a battery found by its address."""
    return f"{battery['device'] or 'Marstek Device'} ({device_key(battery) or 'Unknown'})"


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Marstek Local API."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovered: dict[str, dict[str, Any]] = {}
        self._dhcp_battery: dict[str, Any] = {}

    async def _async_create(self, title: str, data: dict[str, Any]) -> ConfigFlowResult:
        """Create the entry unless one of its batteries is already configured."""
        batteries = _entry_devices(data)
        if any(_find_battery(self.hass, battery) for battery in batteries):
            raise AbortFlow("already_configured")
        # A pending DHCP card of the same battery must not block the user.
        await self.async_set_unique_id(_entry_unique_id(batteries), raise_on_progress=False)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=title, data=data)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        return await self.async_step_discovery()

    async def async_step_discovery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choice among the discovered batteries that are not configured yet."""
        if user_input is None:
            self._discovered = await _discover_new_batteries(self.hass)
            if not self._discovered:
                return await self.async_step_manual()
            count = len(self._discovered)
            first = {DISCOVER_ALL: f"All devices ({count} batteries)"} if count > 1 else {}
            return self.async_show_form(
                step_id="discovery", data_schema=_battery_choice(self._discovered, **first)
            )

        selected = user_input["device"]
        if selected == MANUAL:
            return await self.async_step_manual()
        if selected == DISCOVER_ALL:
            return await self._async_create(
                f"Marstek System ({len(self._discovered)} batteries)",
                {CONF_DEVICES: list(self._discovered.values())},
            )
        battery = self._discovered[selected]
        return await self._async_create(f"{battery['device']} ({battery[CONF_HOST]})", battery)

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual IP entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            battery = await _async_read_battery(self.hass, user_input, errors)
            if battery is not None:
                return await self._async_create(_battery_title(battery), battery)
        return self.async_show_form(step_id="manual", data_schema=_address_schema(), errors=errors)

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """A battery got an address: follow a configured one, offer a new one."""
        host = discovery_info.ip
        lease = {CONF_HOST: host, "wifi_mac": discovery_info.macaddress}
        if known := _find_battery(self.hass, lease):
            entry, index = known
            device = _entry_devices(entry.data)[index]
            if device[CONF_HOST] == host and _macs(lease) & _macs(device):
                # Nothing to learn: no request added to the ones of its clock.
                return self.async_abort(reason="already_configured")

        errors: dict[str, str] = {}
        address = {CONF_HOST: host, CONF_PORT: DEFAULT_PORT}
        battery = await _async_read_battery(self.hass, address, errors)
        if battery is None:
            return self.async_abort(reason=errors["base"])
        if known := _find_battery(self.hass, battery):
            entry, index = known
            devices = _entry_devices(entry.data)
            if devices[index][CONF_HOST] != host:
                _save_devices(self.hass, entry, _move_battery(devices, index, battery))
            return self.async_abort(reason="already_configured")

        await self.async_set_unique_id(battery["ble_mac"])
        self._abort_if_unique_id_configured()  # ignored by the user
        self._dhcp_battery = battery
        self.context["title_placeholders"] = {"name": _battery_title(battery)}
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm discovery."""
        if user_input is not None:
            return await self._async_create(_battery_title(self._dhcp_battery), self._dhcp_battery)

        return self.async_show_form(
            step_id="discovery_confirm",
            description_placeholders=self.context.get("title_placeholders"),
        )

    @staticmethod
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Get the options flow for this handler."""
        return OptionsFlow()


class OptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for Marstek Local API."""

    def __init__(self) -> None:
        """Initialise the options flow."""
        self._discovered: dict[str, dict[str, Any]] = {}
        self._edited = 0  # index of the battery edited or replaced

    @property
    def _devices(self) -> list[dict[str, Any]]:
        """Configured batteries, as they are now."""
        return _entry_devices(self.config_entry.data)

    def _device_field(self) -> dict[vol.Marker, Any]:
        """Choice of a battery: its index and its label."""
        return {
            vol.Required("device", default=0): vol.In(
                {
                    index: f"{_device_label(device)} "
                           f"({device[CONF_HOST]}:{device.get(CONF_PORT, DEFAULT_PORT)})"
                    for index, device in enumerate(self._devices)
                }
            )
        }

    def _choose_battery(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult | None:
        """First step of an action on one battery, None once it is chosen.

        Skipped when the entry has only one battery. A separate step, because
        a form does not refresh its defaults when another battery is selected.
        """
        if user_input is None and CONF_DEVICES in self.config_entry.data:
            return self.async_show_form(
                step_id=step_id, data_schema=vol.Schema(self._device_field())
            )
        self._edited = user_input["device"] if user_input else 0
        return None

    def _show_address_form(self, step_id: str, errors: dict[str, str]) -> ConfigFlowResult:
        """Second step: address, the current one of the chosen battery by default."""
        device = self._devices[self._edited]
        return self.async_show_form(
            step_id=step_id,
            data_schema=_address_schema(device[CONF_HOST], device.get(CONF_PORT, DEFAULT_PORT)),
            errors=errors,
            description_placeholders={"device_name": _device_label(device)},
        )

    def _finish(self, **options: Any) -> ConfigFlowResult:
        """Close the flow: these options change, the others are kept."""
        return self.async_create_entry(title="", data={**self.config_entry.options, **options})

    def _finish_devices(self, devices: list[dict[str, Any]]) -> ConfigFlowResult:
        """Store the batteries and close the flow."""
        _save_devices(self.hass, self.config_entry, devices)
        return self._finish()

    def _add_battery(
        self, battery: dict[str, Any], errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Add a battery, or None with the error of the form filled."""
        if _find_battery(self.hass, battery) is not None:
            errors["base"] = "device_already_configured"
            return None
        return self._finish_devices([*self._devices, battery])

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Menu of the available actions (one step each)."""
        actions = [
            "scan_interval", "request_delay", "max_failures", "poll_settings",
            "edit_device_ip", "replace_device",
        ]
        if CONF_DEVICES in self.config_entry.data:
            actions += ["rename_device", "remove_device", "add_device"]
        return self.async_show_menu(step_id="init", menu_options=actions)

    async def async_step_scan_interval(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Adjust polling interval."""
        if user_input is not None:
            return self._finish(**user_input)

        return self.async_show_form(
            step_id="scan_interval",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "scan_interval",
                        default=self.config_entry.options.get(
                            "scan_interval", DEFAULT_SCAN_INTERVAL
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=15, max=900)),
                }
            ),
        )

    async def async_step_request_delay(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Adjust the minimum delay between consecutive API commands.

        Higher values reduce UDP burst pressure on the battery firmware, which
        can help on units whose CT/EM channel is starved by API traffic. The
        change takes effect on the next coordinator reload (automatic on save).
        """
        if user_input is not None:
            return self._finish(**user_input)

        return self.async_show_form(
            step_id="request_delay",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "request_delay",
                        default=self.config_entry.options.get(
                            "request_delay", DEFAULT_REQUEST_DELAY
                        ),
                    ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=10.0)),
                }
            ),
        )

    async def async_step_max_failures(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Adjust how many consecutive failures trip the circuit breaker.

        When a battery's command fails N times in a row, the client is
        marked unavailable and the coordinator skips its polling cycles
        until a future successful command. This prevents amplifying a
        firmware problem by continuing to hammer an unresponsive battery.
        0 = breaker disabled (legacy behavior).
        """
        if user_input is not None:
            return self._finish(**user_input)

        return self.async_show_form(
            step_id="max_failures",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "max_failures",
                        default=self.config_entry.options.get(
                            "max_failures", DEFAULT_MAX_FAILURES
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=20)),
                }
            ),
        )

    async def async_step_poll_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Toggle which API calls are polled in the medium tier.

        Two independent toggles:

        * ``poll_mode`` (default on) — controls ES.GetMode polling. Disable
          it if you observe device resets correlated with mode polling
          (reported notably on Venus V148 firmware,
          jaapp/ha-marstek-local-api#111). When off, the operating_mode
          sensor stops refreshing.
        * ``poll_em`` (default on) — controls EM.GetStatus polling. Disable
          it if you feed CT data to the battery from a separate Shelly Pro
          3EM (real or virtual via the marstek_virtual_shelly add-on); in
          that case asking the battery to relay its EM data is redundant
          and adds UDP pressure for no gain. When off, the
          ``ct_phase_*_power`` and ``ct_total_power`` sensors stop
          refreshing.

        The other reads (ES.GetStatus at every poll, Bat.GetStatus every
        hour at most) are unchanged.
        """
        if user_input is not None:
            return self._finish(**user_input)

        return self.async_show_form(
            step_id="poll_settings",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "poll_mode",
                        default=self.config_entry.options.get(
                            "poll_mode", DEFAULT_POLL_MODE
                        ),
                    ): bool,
                    vol.Optional(
                        "poll_em",
                        default=self.config_entry.options.get(
                            "poll_em", DEFAULT_POLL_EM
                        ),
                    ): bool,
                }
            ),
        )

    async def async_step_edit_device_ip(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit IP, step 1: which battery."""
        return self._choose_battery(
            "edit_device_ip", user_input
        ) or await self.async_step_edit_device_ip_form()

    async def async_step_edit_device_ip_form(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit IP, step 2: new address, saved if the right battery answers there."""
        errors: dict[str, str] = {}
        devices = self._devices
        target = devices[self._edited]
        host, port = target[CONF_HOST], target.get(CONF_PORT, DEFAULT_PORT)

        if user_input is not None:
            if (user_input[CONF_HOST].strip(), user_input[CONF_PORT]) == (host, port):
                return self._finish()
            answered = await _async_read_battery(self.hass, user_input, errors)
            if answered is not None:
                expected, received = _macs(target), _macs(answered)
                recognised = bool(expected & received)
                if not recognised and any(
                    device[CONF_HOST] == answered[CONF_HOST]
                    for index, device in enumerate(devices)
                    if index != self._edited
                ):
                    errors[CONF_HOST] = "host_already_configured"
                elif not recognised and expected and received:
                    _LOGGER.warning(
                        "Edit IP refused for %s: responded with MAC %s, expected %s. "
                        "Use \"Replace a battery\" for a new battery.",
                        answered[CONF_HOST], device_key(answered), device_key(target),
                    )
                    errors["base"] = "mac_mismatch"
                else:
                    return self._finish_devices(_move_battery(devices, self._edited, answered))

        return self._show_address_form("edit_device_ip_form", errors)

    async def async_step_replace_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Replace a battery, step 1: which one."""
        return self._choose_battery(
            "replace_device", user_input
        ) or await self.async_step_replace_device_form()

    async def async_step_replace_device_form(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Replace a battery, step 2: address where the new one answers."""
        errors: dict[str, str] = {}
        if user_input is not None:
            battery = await _async_read_battery(self.hass, user_input, errors)
            if battery is not None and await self._async_replace(battery, errors):
                return self._finish()
        return self._show_address_form("replace_device_form", errors)

    async def _async_replace(self, battery: dict[str, Any], errors: dict[str, str]) -> bool:
        """Put a new battery in place of the chosen one, or fill the error of the form."""
        entry, devices = self.config_entry, self._devices
        former = devices[self._edited]
        known = _find_battery(self.hass, battery)
        if device_key(battery) is None:
            errors["base"] = "no_mac"
        elif _macs(battery) & _macs(former):
            errors["base"] = "same_battery"
        elif known not in (None, (entry, self._edited)):
            other = _entry_devices(known[0].data)[known[1]]
            if _macs(battery) & _macs(other):
                errors["base"] = "device_already_configured"
            else:
                errors[CONF_HOST] = "host_already_configured"
        else:
            devices[self._edited] = {**former, **battery}  # keeps the name
            try:
                await async_replace_battery(
                    self.hass, entry, _entry_data(entry, devices), _entry_unique_id(devices)
                )
            except ReplacementError as err:
                _LOGGER.warning("Battery %s not replaced: %s", device_key(former), err)
                errors["base"] = err.key
        return not errors

    async def async_step_rename_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Rename a battery ("device" stays the model: capabilities and scaling need it)."""
        errors: dict[str, str] = {}
        devices = self._devices
        if user_input is not None:
            device, name = devices[user_input["device"]], user_input["name"].strip()
            if name == _device_label(device):
                return self._finish()
            if name:
                device["name"] = name
                return self._finish_devices(devices)
            errors["name"] = "invalid_name"

        return self.async_show_form(
            step_id="rename_device",
            data_schema=vol.Schema(
                {
                    **self._device_field(),
                    vol.Required("name", default=_device_label(devices[0])): cv.string,
                }
            ),
            errors=errors,
        )

    async def async_step_remove_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Remove a battery, never the last one."""
        errors: dict[str, str] = {}
        devices = self._devices
        if len(devices) == 1:
            errors["base"] = "cannot_remove_last_device"
        elif user_input is not None:
            del devices[user_input["device"]]
            return self._finish_devices(devices)

        return self.async_show_form(
            step_id="remove_device", data_schema=vol.Schema(self._device_field()), errors=errors
        )

    async def async_step_add_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a discovered battery."""
        errors: dict[str, str] = {}
        if user_input is None:
            self._discovered = await _discover_new_batteries(self.hass)
        elif user_input["device"] == MANUAL:
            return await self.async_step_add_device_manual()
        elif result := self._add_battery(self._discovered[user_input["device"]], errors):
            return result
        return self.async_show_form(
            step_id="add_device", data_schema=_battery_choice(self._discovered), errors=errors
        )

    async def async_step_add_device_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a battery by its address."""
        errors: dict[str, str] = {}
        if user_input is not None:
            battery = await _async_read_battery(self.hass, user_input, errors)
            if battery is not None and (result := self._add_battery(battery, errors)):
                return result
        return self.async_show_form(
            step_id="add_device_manual", data_schema=_address_schema(), errors=errors
        )


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""
