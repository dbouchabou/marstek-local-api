"""Config flow for Marstek Local API integration."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components import dhcp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .api import MarstekAPIError, MarstekUDPClient
from .const import (
    CONF_PORT,
    DATA_COORDINATOR,
    DEFAULT_MAX_FAILURES,
    DEFAULT_POLL_EM,
    DEFAULT_POLL_MODE,
    DEFAULT_PORT,
    DEFAULT_REQUEST_DELAY,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_HOST): str,
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): int,
    }
)


async def validate_input(hass: HomeAssistant, data: dict[str, Any], use_ephemeral_port: bool = False) -> dict[str, Any]:
    """Validate the user input allows us to connect."""
    target_port = data.get(CONF_PORT, DEFAULT_PORT)
    # With per-entry sockets, every client uses an ephemeral local port.
    # The ``use_ephemeral_port`` argument is kept for backward compat with
    # callers but is now a no-op (everything is ephemeral by design).
    api = MarstekUDPClient(hass, data.get(CONF_HOST), remote_port=target_port)

    try:
        await api.connect()

        device_info = await api.get_device_info()

        if not device_info:
            raise CannotConnect("Failed to get device information")

        return {
            "title": f"{device_info.get('device', 'Marstek Device')} ({device_info.get('ble_mac', device_info.get('wifi_mac', 'Unknown'))})",
            "device": device_info.get("device"),
            "firmware": device_info.get("ver"),
            "wifi_mac": device_info.get("wifi_mac"),
            "ble_mac": device_info.get("ble_mac"),
        }

    except MarstekAPIError as err:
        _LOGGER.error("Error connecting to Marstek device: %s", err)
        raise CannotConnect from err
    finally:
        await api.disconnect()


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Marstek Local API."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovered_devices: list[dict] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        return await self.async_step_discovery()

    async def async_step_discovery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle discovery of devices.

        With per-entry sockets, discovery uses its own temporary ephemeral
        socket. No need to pause active clients first — they listen on
        different ports and don't see our broadcast traffic.
        """
        errors = {}

        if user_input is None:
            api = MarstekUDPClient(self.hass, remote_port=DEFAULT_PORT)
            try:
                await api.connect()
                self._discovered_devices = await api.discover_devices()
                _LOGGER.info(
                    "Discovered %d device(s): %s",
                    len(self._discovered_devices), self._discovered_devices,
                )
            except Exception as err:
                _LOGGER.error("Discovery failed: %s", err, exc_info=True)
                try:
                    await api.disconnect()
                except Exception:  # pylint: disable=broad-except
                    pass
                return await self.async_step_manual()
            finally:
                try:
                    await api.disconnect()
                except Exception:  # pylint: disable=broad-except
                    pass

            if not self._discovered_devices:
                return await self.async_step_manual()

            devices_list = {}

            if len(self._discovered_devices) > 1:
                devices_list["__all__"] = f"All devices ({len(self._discovered_devices)} batteries)"

            for device in self._discovered_devices:
                mac = device["mac"]
                devices_list[mac] = f"{device['name']} ({device['ip']})"
                _LOGGER.debug("Adding device to list: %s (%s) MAC: %s", device['name'], device['ip'], mac)

            _LOGGER.info("Built device list with %d device(s)", len(devices_list))

            devices_list["manual"] = "Manual IP entry"

            return self.async_show_form(
                step_id="discovery",
                data_schema=vol.Schema(
                    {
                        vol.Required("device"): vol.In(devices_list),
                    }
                ),
                errors=errors,
            )

        selected = user_input["device"]

        if selected == "manual":
            return await self.async_step_manual()

        if selected == "__all__":
            all_ble_macs = sorted(
                {d["ble_mac"] for d in self._discovered_devices if d.get("ble_mac")}
            )
            unique_id = "_".join(all_ble_macs)

            if not unique_id:
                _LOGGER.debug("No BLE MACs found during multi-device selection; skipping duplicate guard")
            else:
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()

            return self.async_create_entry(
                title=f"Marstek System ({len(self._discovered_devices)} batteries)",
                data={
                    "devices": [
                        {
                            CONF_HOST: d["ip"],
                            CONF_PORT: DEFAULT_PORT,
                            "wifi_mac": d.get("wifi_mac"),
                            "ble_mac": d.get("ble_mac"),
                            "device": d["name"],
                            "firmware": d["firmware"],
                        }
                        for d in self._discovered_devices
                    ],
                },
            )

        device = next((d for d in self._discovered_devices if d["mac"] == selected), None)

        if not device:
            errors["base"] = "device_not_found"
            return self.async_show_form(step_id="discovery", errors=errors)

        unique_id = device.get("ble_mac")
        if not unique_id:
            _LOGGER.debug("Device %s missing BLE MAC; continuing without duplicate guard", device.get("ip"))
        else:
            await self.async_set_unique_id(unique_id)
            self._abort_if_unique_id_configured()

        return self.async_create_entry(
            title=f"{device['name']} ({device['ip']})",
            data={
                CONF_HOST: device["ip"],
                CONF_PORT: DEFAULT_PORT,
                "wifi_mac": device.get("wifi_mac"),
                "ble_mac": device.get("ble_mac"),
                "device": device["name"],
                "firmware": device["firmware"],
            },
        )

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle manual IP entry."""
        errors = {}

        if user_input is not None:
            try:
                info = await validate_input(self.hass, user_input)

                unique_id = info.get("ble_mac")
                if not unique_id:
                    _LOGGER.debug("Manual setup for host %s missing BLE MAC; skipping duplicate guard", user_input.get(CONF_HOST))
                else:
                    await self.async_set_unique_id(unique_id)
                    self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=info["title"],
                    data={
                        CONF_HOST: user_input[CONF_HOST],
                        CONF_PORT: user_input[CONF_PORT],
                        "wifi_mac": info["wifi_mac"],
                        "ble_mac": info["ble_mac"],
                        "device": info["device"],
                        "firmware": info["firmware"],
                    },
                )

            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="manual",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_dhcp(
        self, discovery_info: dhcp.DhcpServiceInfo
    ) -> FlowResult:
        """Handle DHCP discovery."""
        host = discovery_info.ip
        mac = discovery_info.macaddress

        try:
            info = await validate_input(
                self.hass,
                {CONF_HOST: host, CONF_PORT: DEFAULT_PORT},
                use_ephemeral_port=True
            )

            unique_id = info.get("ble_mac")
            if not unique_id:
                _LOGGER.debug("DHCP discovery for host %s missing BLE MAC; skipping duplicate guard", host)
            else:
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured(updates={CONF_HOST: host})

            self.context["title_placeholders"] = {"name": info["title"]}
            self.context["device_info"] = {
                CONF_HOST: host,
                CONF_PORT: DEFAULT_PORT,
                "wifi_mac": info["wifi_mac"],
                "ble_mac": info["ble_mac"],
                "device": info["device"],
                "firmware": info["firmware"],
            }

            return await self.async_step_discovery_confirm()

        except CannotConnect:
            return self.async_abort(reason="cannot_connect")
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected exception during DHCP discovery")
            return self.async_abort(reason="unknown")

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm discovery."""
        if user_input is not None:
            device_info = self.context["device_info"]
            return self.async_create_entry(
                title=self.context["title_placeholders"]["name"],
                data=device_info,
            )

        return self.async_show_form(
            step_id="discovery_confirm",
            description_placeholders=self.context.get("title_placeholders"),
        )

    @staticmethod
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Get the options flow for this handler."""
        return OptionsFlow(config_entry)


class OptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for Marstek Local API."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialise the options flow.

        Note: do NOT assign self.config_entry here. In HA 2024.12+ the base
        class exposes it as a read-only property; assigning raises AttributeError
        and breaks the Configure button (500 Internal Server Error).
        """
        self._devices: list[dict[str, Any]] = list(config_entry.data.get("devices", []))
        self._discovered_devices: list[dict[str, Any]] = []
        # Index of the device being edited in the two-step Edit-IP flow.
        # None means single-device entry (the form edits config_entry.data
        # directly). Set by async_step_edit_device_ip, consumed by
        # async_step_edit_device_ip_form.
        self._edit_device_index: int | None = None

    def _options_preserving(self, **overrides: Any) -> dict[str, Any]:
        """Return a fresh options dict that preserves existing values.

        async_create_entry(title="", data=<X>) writes <X> to entry.options
        wholesale. Passing {} silently wipes scan_interval, request_delay, etc.
        Use this helper everywhere we close an action with no option change.
        """
        merged = dict(self.config_entry.options)
        merged.update(overrides)
        return merged

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Entry-point for options flow; present available actions."""
        actions: dict[str, str] = {
            "scan_interval": "Adjust update interval",
            "request_delay": "Adjust per-device request delay",
            "max_failures": "Adjust failure threshold (circuit breaker)",
            "poll_settings": "Adjust which API calls to poll",
        }

        if self._devices or self.config_entry.data.get(CONF_HOST):
            actions["edit_device_ip"] = "Edit device IP / port"

        if self._devices:
            actions.update(
                {
                    "rename_device": "Rename a device",
                    "remove_device": "Remove a device",
                    "add_device": "Add a device",
                }
            )

        if user_input is not None:
            action = user_input["action"]
            if action == "scan_interval":
                return await self.async_step_scan_interval()
            if action == "request_delay":
                return await self.async_step_request_delay()
            if action == "max_failures":
                return await self.async_step_max_failures()
            if action == "poll_settings":
                return await self.async_step_poll_settings()
            if action == "edit_device_ip":
                # Always reset the selector so a previous edit doesn't
                # leak its target into a new edit session.
                self._edit_device_index = None
                return await self.async_step_edit_device_ip()
            if action == "rename_device":
                return await self.async_step_rename_device()
            if action == "remove_device":
                return await self.async_step_remove_device()
            if action == "add_device":
                return await self.async_step_add_device()

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({vol.Required("action"): vol.In(actions)}),
        )

    async def async_step_scan_interval(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Adjust polling interval."""
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data=self._options_preserving(scan_interval=user_input["scan_interval"]),
            )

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
    ) -> FlowResult:
        """Adjust the minimum delay between consecutive API commands.

        Higher values reduce UDP burst pressure on the battery firmware, which
        can help on units whose CT/EM channel is starved by API traffic. The
        change takes effect on the next coordinator reload (automatic on save).
        """
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data=self._options_preserving(request_delay=user_input["request_delay"]),
            )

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
    ) -> FlowResult:
        """Adjust how many consecutive failures trip the circuit breaker.

        When a battery's command fails N times in a row, the client is
        marked unavailable and the coordinator skips its polling cycles
        until a future successful command. This prevents amplifying a
        firmware problem by continuing to hammer an unresponsive battery.
        0 = breaker disabled (legacy behavior).
        """
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data=self._options_preserving(max_failures=user_input["max_failures"]),
            )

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
    ) -> FlowResult:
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

        Both toggles only affect the medium polling tier; high-priority
        polls (ES.GetStatus, Bat.GetStatus) are unchanged.
        """
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data=self._options_preserving(
                    poll_mode=user_input["poll_mode"],
                    poll_em=user_input["poll_em"],
                ),
            )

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
    ) -> FlowResult:
        """Step 1 of Edit IP: pick which device to edit.

        The HA config-flow UI is not reactive on the client side: defaults
        are baked into the rendered form. If host/port live on the same
        form as the device selector, switching the selector does NOT
        refresh the host/port fields — they remain stuck on the first
        device's values, making editing the 2nd/3rd device impossible
        without manually retyping the IP.

        Solution: split into two steps. Step 1 (this one) only selects the
        device; step 2 (``edit_device_ip_form``) renders host/port with
        defaults sourced from the *selected* device.

        For single-device entries, there is nothing to pick — we skip
        directly to step 2 with ``_edit_device_index = None``.
        """
        is_multi = bool(self._devices)

        if not is_multi:
            self._edit_device_index = None
            return await self.async_step_edit_device_ip_form()

        if user_input is not None:
            try:
                idx = int(user_input["device"])
            except (TypeError, ValueError):
                idx = -1
            if idx < 0 or idx >= len(self._devices):
                return self.async_abort(reason="device_not_found")
            self._edit_device_index = idx
            return await self.async_step_edit_device_ip_form()

        device_options = {
            idx: f"{d.get('device', f'Device {idx + 1}')} "
                 f"({d.get(CONF_HOST, d.get('host'))}:{d.get(CONF_PORT, d.get('port', DEFAULT_PORT))})"
            for idx, d in enumerate(self._devices)
        }

        return self.async_show_form(
            step_id="edit_device_ip",
            data_schema=vol.Schema(
                {vol.Required("device", default=0): vol.In(device_options)}
            ),
        )

    async def async_step_edit_device_ip_form(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2 of Edit IP: edit host/port for the device chosen in step 1.

        ``_edit_device_index`` is set by the previous step (or None for a
        single-device entry). Defaults for host/port reflect the actually
        selected device, fixing the UX bug where the form was stuck on
        the first device's values.
        """
        errors: dict[str, str] = {}
        is_multi = self._edit_device_index is not None

        if is_multi:
            target_index = self._edit_device_index
            if target_index is None or target_index >= len(self._devices):
                return self.async_abort(reason="device_not_found")
            target = self._devices[target_index]
        else:
            target_index = None
            target = dict(self.config_entry.data)

        if user_input is not None:
            new_host = user_input[CONF_HOST].strip()
            new_port = user_input.get(CONF_PORT, DEFAULT_PORT)

            current_host = target.get(CONF_HOST, target.get("host"))
            current_port = target.get(CONF_PORT, target.get("port", DEFAULT_PORT))

            # No-op (same host and port)
            if current_host == new_host and current_port == new_port:
                return self.async_create_entry(title="", data=self._options_preserving())

            # Host clash inside the same multi-device entry
            if is_multi:
                for idx, d in enumerate(self._devices):
                    other_host = d.get(CONF_HOST, d.get("host"))
                    if idx != target_index and other_host == new_host:
                        errors[CONF_HOST] = "host_already_configured"
                        break

            # Validate connectivity and confirm MAC match
            if not errors:
                try:
                    info = await validate_input(
                        self.hass, {CONF_HOST: new_host, CONF_PORT: new_port}
                    )
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.exception("Unexpected error validating new IP")
                    errors["base"] = "unknown"
                else:
                    current_mac = target.get("ble_mac") or target.get("wifi_mac")
                    new_mac = info.get("ble_mac") or info.get("wifi_mac")
                    if current_mac and new_mac and current_mac != new_mac:
                        _LOGGER.warning(
                            "Edit IP refused for %s: responded with MAC %s, "
                            "expected %s. Use Remove + Add for a different device.",
                            new_host, new_mac, current_mac,
                        )
                        errors["base"] = "mac_mismatch"
                    else:
                        # Commit the data change. async_update_entry will fire
                        # the registered update listener, which itself calls
                        # async_reload — we DO NOT call async_reload ourselves
                        # to avoid a double/triple-reload that previously made
                        # this action take 30-45s.
                        if is_multi:
                            updated_devices = list(self._devices)
                            updated = dict(updated_devices[target_index])
                            updated[CONF_HOST] = new_host
                            updated[CONF_PORT] = new_port
                            if info.get("firmware"):
                                updated["firmware"] = info["firmware"]
                            updated_devices[target_index] = updated
                            new_data = {**self.config_entry.data, "devices": updated_devices}
                        else:
                            new_data = {
                                **self.config_entry.data,
                                CONF_HOST: new_host,
                                CONF_PORT: new_port,
                            }
                            if info.get("firmware"):
                                new_data["firmware"] = info["firmware"]

                        self.hass.config_entries.async_update_entry(
                            self.config_entry, data=new_data
                        )
                        if is_multi:
                            self._devices = new_data["devices"]

                        return self.async_create_entry(
                            title="", data=self._options_preserving()
                        )

        default_host = target.get(CONF_HOST, target.get("host", ""))
        default_port = target.get(CONF_PORT, target.get("port", DEFAULT_PORT))
        device_name = target.get("device", "device")

        return self.async_show_form(
            step_id="edit_device_ip_form",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=default_host): cv.string,
                    vol.Optional(CONF_PORT, default=default_port): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=65535)
                    ),
                }
            ),
            errors=errors,
            description_placeholders={"device_name": device_name},
        )

    async def async_step_rename_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Rename an existing device in a multi-device configuration."""
        if not self._devices:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}

        device_options = {
            idx: f"{device.get('device', f'Device {idx + 1}')} ({device.get(CONF_HOST, device.get('host'))}:{device.get(CONF_PORT, device.get('port', DEFAULT_PORT))})"
            for idx, device in enumerate(self._devices)
        }

        if user_input is not None:
            device_index = user_input["device"]
            new_name: str = user_input["name"].strip()

            if not new_name:
                errors["name"] = "invalid_name"
            elif device_index >= len(self._devices):
                errors["base"] = "device_not_found"
            else:
                current_device = self._devices[device_index]
                if current_device.get("device") == new_name:
                    return self.async_create_entry(title="", data=self._options_preserving())

                updated_devices = list(self._devices)
                updated_device = dict(updated_devices[device_index])
                updated_device["device"] = new_name
                updated_devices[device_index] = updated_device

                new_data = {**self.config_entry.data, "devices": updated_devices}
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    data=new_data,
                )
                self._devices = updated_devices
                return self.async_create_entry(title="", data=self._options_preserving())

        default_index = 0
        default_name = (
            self._devices[default_index].get("device", f"Device {default_index + 1}")
            if self._devices
            else ""
        )

        return self.async_show_form(
            step_id="rename_device",
            data_schema=vol.Schema(
                {
                    vol.Required("device", default=default_index): vol.In(device_options),
                    vol.Required("name", default=default_name): cv.string,
                }
            ),
            errors=errors,
        )

    async def async_step_remove_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Remove a device from a multi-device configuration."""
        if not self._devices:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}

        if len(self._devices) <= 1:
            errors["base"] = "cannot_remove_last_device"

        device_options = {
            idx: f"{device.get('device', f'Device {idx + 1}')} ({device.get(CONF_HOST, device.get('host'))}:{device.get(CONF_PORT, device.get('port', DEFAULT_PORT))})"
            for idx, device in enumerate(self._devices)
        }

        if user_input is not None:
            if errors:
                return self.async_show_form(
                    step_id="remove_device",
                    data_schema=vol.Schema(
                        {
                            vol.Required("device"): vol.In(device_options),
                        }
                    ),
                    errors=errors,
                )

            device_index = user_input["device"]
            if device_index >= len(self._devices):
                errors["base"] = "device_not_found"
            else:
                updated_devices = [
                    device
                    for idx, device in enumerate(self._devices)
                    if idx != device_index
                ]
                if not updated_devices:
                    errors["base"] = "cannot_remove_last_device"
                else:
                    new_data = {**self.config_entry.data, "devices": updated_devices}
                    self.hass.config_entries.async_update_entry(
                        self.config_entry,
                        data=new_data,
                    )
                    self._devices = updated_devices
                    return self.async_create_entry(title="", data=self._options_preserving())

        return self.async_show_form(
            step_id="remove_device",
            data_schema=vol.Schema(
                {
                    vol.Required("device"): vol.In(device_options),
                }
            ),
            errors=errors,
        )

    async def async_step_add_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Discover and add a new device to the configuration."""
        if not self._devices:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}

        if user_input is None:
            await self._async_discover_devices()

        existing_macs = {
            device.get("ble_mac") or device.get("wifi_mac")
            for device in self._devices
            if device.get("ble_mac") or device.get("wifi_mac")
        }
        discovered_options: dict[str, str] = {}

        for device in self._discovered_devices:
            mac = device.get("ble_mac") or device.get("wifi_mac") or device.get("mac")
            if mac and mac in existing_macs:
                continue
            discovered_options[device["mac"]] = f"{device['name']} ({device['ip']})"

        discovered_options["manual"] = "Manual IP entry"

        if user_input is not None:
            selection = user_input["device"]

            if selection == "manual":
                return await self.async_step_add_device_manual()

            device = next(
                (item for item in self._discovered_devices if item["mac"] == selection),
                None,
            )
            if not device:
                errors["base"] = "device_not_found"
            else:
                if (
                    device.get("ble_mac") in existing_macs
                    or device.get("wifi_mac") in existing_macs
                ):
                    errors["base"] = "device_already_configured"
                else:
                    updated_devices = list(self._devices)
                    updated_devices.append(
                        {
                            CONF_HOST: device["ip"],
                            CONF_PORT: DEFAULT_PORT,
                            "wifi_mac": device.get("wifi_mac"),
                            "ble_mac": device.get("ble_mac"),
                            "device": device["name"],
                            "firmware": device["firmware"],
                        }
                    )
                    new_data = {**self.config_entry.data, "devices": updated_devices}
                    self.hass.config_entries.async_update_entry(
                        self.config_entry,
                        data=new_data,
                    )
                    self._devices = updated_devices
                    return self.async_create_entry(title="", data=self._options_preserving())

        return self.async_show_form(
            step_id="add_device",
            data_schema=vol.Schema(
                {
                    vol.Required("device"): vol.In(discovered_options),
                }
            ),
            errors=errors,
        )

    async def async_step_add_device_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Add a device via manual IP entry."""
        if not self._devices:
            return self.async_abort(reason="unknown")

        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                info = await validate_input(self.hass, user_input)

                mac = info.get("ble_mac") or info.get("wifi_mac")
                if any(
                    mac and mac == (device.get("ble_mac") or device.get("wifi_mac"))
                    for device in self._devices
                ):
                    errors["base"] = "device_already_configured"
                else:
                    updated_devices = list(self._devices)
                    updated_devices.append(
                        {
                            CONF_HOST: user_input[CONF_HOST],
                            CONF_PORT: user_input.get(CONF_PORT, DEFAULT_PORT),
                            "wifi_mac": info.get("wifi_mac"),
                            "ble_mac": info.get("ble_mac"),
                            "device": info.get("device"),
                            "firmware": info.get("firmware"),
                        }
                    )
                    new_data = {**self.config_entry.data, "devices": updated_devices}
                    self.hass.config_entries.async_update_entry(
                        self.config_entry,
                        data=new_data,
                    )
                    self._devices = updated_devices
                    return self.async_create_entry(title="", data=self._options_preserving())

            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception during manual device addition")
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="add_device_manual",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST): cv.string,
                    vol.Optional(CONF_PORT, default=DEFAULT_PORT): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=65535)
                    ),
                }
            ),
            errors=errors,
        )

    async def _async_discover_devices(self) -> None:
        """Discover devices using a temporary ephemeral-socket client.

        With per-entry sockets, this temp client uses its own ephemeral port
        and doesn't collide with active polling clients. No pause/resume.
        """
        self._discovered_devices = []
        api = MarstekUDPClient(self.hass, remote_port=DEFAULT_PORT)
        try:
            await api.connect()
            self._discovered_devices = await api.discover_devices()
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.error("Discovery failed during options flow: %s", err, exc_info=True)
        finally:
            try:
                await api.disconnect()
            except Exception:  # pylint: disable=broad-except
                pass


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""