"""Device capability matrix for Marstek Venus models.

Single source of truth for what each model supports, so that only the
entities a battery can really fill are created. Derived from the official
Marstek Device Open API documentation (Rev 2.0 and Rev 3.1.2, chapter 4
"Devices"):

    Venus C/E:      Marstek, WiFi, Bluetooth, Battery, ES, EM (+ SYS FW>=150)
    Venus E mini:   Marstek, WiFi, Bluetooth, Battery, ES, EM
    Venus D/A:      Marstek, WiFi, Bluetooth, Battery, PV, ES, EM (+ SYS FW>=150)

Capabilities:

* ``pv``: photovoltaic input. Gates PV.GetStatus and every solar value of
  ES.GetStatus (``pv_power``, ``total_pv_energy``): a Venus C/E has no PV
  port, those values are always 0.
* ``bat_electrical``: battery voltage, current and error code. None of them
  is part of Bat.GetStatus in the documentation (soc, charg_flag,
  dischrg_flag, bat_temp, bat_capacity, rated_capacity only) and Venus E 3.0
  (FW 148-151) never sends them, so no documented model has it.

Hardware revisions (e.g. "VenusE 3.0") share the capabilities of their base
model, see :func:`compatibility.get_base_model`.
"""
from __future__ import annotations

from typing import Any

from .compatibility import get_base_model

_MODES = ("Auto", "AI", "Manual", "Passive")

# Conservative defaults, also used for unknown models: no PV (assuming PV
# would expose sensors stuck at 0 or unknown forever).
_DEFAULT_CAPABILITIES: dict[str, Any] = {
    "pv": False,
    "bat_electrical": False,
    "es": True,
    "em": True,
    "modes": _MODES,
    "schedule_slots": 10,
    "max_power_w": 2500,  # charge/discharge power limit, watts
}

_CAPABILITIES: dict[str, dict[str, Any]] = {
    "VenusA": {**_DEFAULT_CAPABILITIES, "pv": True, "max_power_w": 1500},
    "VenusC": dict(_DEFAULT_CAPABILITIES),
    "VenusD": {**_DEFAULT_CAPABILITIES, "pv": True, "max_power_w": 2200},
    "VenusE": dict(_DEFAULT_CAPABILITIES),
    "VenusE mini": {**_DEFAULT_CAPABILITIES, "schedule_slots": 6, "max_power_w": 800},
}


def get_capabilities(device_model: str) -> dict[str, Any]:
    """Return the capability dict for a device model (revision stripped)."""
    return _CAPABILITIES.get(get_base_model(device_model or ""), _DEFAULT_CAPABILITIES)


def device_supports(device_model: str, capability: str | None) -> bool:
    """Return True if the device model supports the capability.

    ``None`` means "no capability required" and is always supported.

    Examples:
        >>> device_supports("VenusE 3.0", "pv")
        False
        >>> device_supports("VenusD", "pv")
        True
    """
    if capability is None:
        return True
    return bool(get_capabilities(device_model).get(capability, False))


def supported_modes(device_model: str) -> tuple[str, ...]:
    """Return supported operating modes for this device model."""
    return tuple(get_capabilities(device_model).get("modes", ()))


def schedule_slot_count(device_model: str) -> int:
    """Return the number of manual schedule slots supported by this device."""
    return int(get_capabilities(device_model).get("schedule_slots", 10))


def max_power_w(device_model: str) -> int:
    """Return the charge/discharge power limit of this device, in watts."""
    return int(get_capabilities(device_model)["max_power_w"])
