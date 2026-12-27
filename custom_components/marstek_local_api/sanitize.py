"""Validation of raw Marstek payloads.

Marstek firmwares (seen on Venus E 3.0 FW 148-151) sometimes answer with
corrupted numbers: the true value plus or minus (2**32 - 1) x 10**k, or a
16-bit wrap (65526 instead of -10 W). Energy counters also restart from zero
when a battery is replaced. This module is the single place where every raw
value is checked before it reaches Home Assistant:

* gauges outside their physical range are replaced by the last valid value;
* signed 16-bit powers are decoded (65526 -> -10);
* energy counters must grow at a plausible rate; a decrease or a jump is only
  accepted after ``CONFIRM_READINGS`` consistent readings (counter reset);
* totals for the whole system are accumulated from per-device deltas, so a
  missing or replaced battery never makes a system counter go backwards.

The module has no Home Assistant dependency so it can be unit tested alone.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Iterable

from .const import BATTERY_STATE_CHARGING, BATTERY_STATE_DISCHARGING, BATTERY_STATE_IDLE

_LOGGER = logging.getLogger(__name__)

# Physical bounds (generous: they only have to catch firmware glitches).
POWER_LIMIT_W = 6000.0          # battery-side power (Venus: 2500 W max)
CT_LIMIT_W = 30000.0            # house meter (3 x 10 kW)
TEMP_RANGE_C = (-30.0, 90.0)
RATED_RANGE_WH = (500.0, 60000.0)
CAPACITY_MARGIN = 1.10          # remaining capacity <= rated x margin
VOLTAGE_RANGE_V = (0.0, 1000.0)
CURRENT_RANGE_A = (-500.0, 500.0)
COUNTER_MAX_WH = 1.0e8          # 100 MWh: anything above is a glitch
COUNTER_MAX_RATE_W = 6000.0     # max plausible counter growth rate
COUNTER_MARGIN_WH = 500.0
# Below this share of its last value, an accepted lower counter was reset.
COUNTER_RESET_RATIO = 0.9
CONFIRM_READINGS = 3            # consistent readings to accept a reset/jump
UINT16 = 65536
INT16_MAX = 32767

# Rule kinds
RANGE = "range"
POWER16 = "power16"
CAPACITY = "capacity"
COUNTER = "counter"

FIELD_RULES: dict[str, dict[str, tuple]] = {
    "es": {
        "bat_soc": (RANGE, 0.0, 100.0),
        "bat_cap": (RANGE, 0.0, RATED_RANGE_WH[1]),
        "pv_power": (RANGE, 0.0, POWER_LIMIT_W),
        "ongrid_power": (POWER16, POWER_LIMIT_W),
        "offgrid_power": (POWER16, POWER_LIMIT_W),
        "bat_power": (POWER16, POWER_LIMIT_W),
        "total_pv_energy": (COUNTER,),
        "total_grid_output_energy": (COUNTER,),
        "total_grid_input_energy": (COUNTER,),
        "total_load_energy": (COUNTER,),
    },
    "battery": {
        "soc": (RANGE, 0.0, 100.0),
        "bat_temp": (RANGE, *TEMP_RANGE_C),
        "rated_capacity": (RANGE, *RATED_RANGE_WH),
        "bat_capacity": (CAPACITY,),
        "bat_voltage": (RANGE, *VOLTAGE_RANGE_V),
        "bat_current": (RANGE, *CURRENT_RANGE_A),
    },
    "em": {
        "a_power": (RANGE, -CT_LIMIT_W, CT_LIMIT_W),
        "b_power": (RANGE, -CT_LIMIT_W, CT_LIMIT_W),
        "c_power": (RANGE, -CT_LIMIT_W, CT_LIMIT_W),
        "total_power": (RANGE, -CT_LIMIT_W, CT_LIMIT_W),
    },
    "pv": {
        "pv_power": (RANGE, 0.0, POWER_LIMIT_W),
        "pv_voltage": (RANGE, *VOLTAGE_RANGE_V),
        "pv_current": (RANGE, 0.0, 100.0),
    },
    "mode": {
        "ongrid_power": (POWER16, POWER_LIMIT_W),
        "offgrid_power": (POWER16, POWER_LIMIT_W),
        "bat_soc": (RANGE, 0.0, 100.0),
        "a_power": (RANGE, -CT_LIMIT_W, CT_LIMIT_W),
        "b_power": (RANGE, -CT_LIMIT_W, CT_LIMIT_W),
        "c_power": (RANGE, -CT_LIMIT_W, CT_LIMIT_W),
        "total_power": (RANGE, -CT_LIMIT_W, CT_LIMIT_W),
    },
}

# Energy counters published by ES.GetStatus (summed for the whole system).
ES_COUNTERS: tuple[str, ...] = tuple(
    name for name, rule in FIELD_RULES["es"].items() if rule[0] == COUNTER
)

# Below this absolute power a battery is considered idle.
IDLE_DEADBAND_W = 10.0


def _to_float(value: Any) -> float | None:
    """Return value as float, None if it is not a finite number."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def decode_power16(value: float) -> float:
    """Decode a power that the firmware sent as an unsigned 16-bit integer."""
    if INT16_MAX < value < UINT16 and float(value).is_integer():
        return value - UINT16
    return value


def derive_battery_power(es: dict[str, Any]) -> float | None:
    """Battery power (W, > 0 = charging) when ES.GetStatus omits bat_power.

    Venus E 3.0 firmwares do not send ``bat_power``. The AC power exchanged
    with the house (``ongrid_power`` + ``offgrid_power``, > 0 = battery
    supplying) is the closest measure, inverter losses included.
    """
    ongrid = _to_float(es.get("ongrid_power"))
    if ongrid is None:
        return None
    offgrid = _to_float(es.get("offgrid_power")) or 0.0
    return -(ongrid + offgrid) + 0.0  # no -0.0 at rest


def available_capacity_wh(soc: Any, rated_capacity: Any) -> float | None:
    """Energy a battery can still store (Wh): the empty share of its rated capacity."""
    if soc is None or rated_capacity is None:
        return None
    try:
        return (100 - float(soc)) * float(rated_capacity) / 100
    except (TypeError, ValueError):
        return None


def battery_state(power: float | None) -> str | None:
    """Return charging / discharging / idle for a battery power (W)."""
    if power is None:
        return None
    if power > IDLE_DEADBAND_W:
        return BATTERY_STATE_CHARGING
    if power < -IDLE_DEADBAND_W:
        return BATTERY_STATE_DISCHARGING
    return BATTERY_STATE_IDLE


class PayloadSanitizer:
    """Validate the payloads of one device, keeping the last valid values."""

    def __init__(self, name: str) -> None:
        """Initialize an empty sanitizer for the device called ``name``."""
        self.name = name
        # category -> field -> {"v": value, "t": timestamp}
        self._last: dict[str, dict[str, dict[str, float]]] = {}
        # category -> field -> list of candidate counter values [(v, t)]
        self._pending: dict[str, dict[str, list[tuple[float, float]]]] = {}
        self.rejected: dict[str, int] = {}
        self.resets_accepted: dict[str, int] = {}

    # ---- persistence -----------------------------------------------------

    def export_state(self) -> dict[str, Any]:
        """Return the counters' last valid values for persistence."""
        return {
            category: {
                field: dict(entry)
                for field, entry in fields.items()
                if FIELD_RULES.get(category, {}).get(field, (None,))[0] == COUNTER
            }
            for category, fields in self._last.items()
        }

    def load_state(self, state: dict[str, Any] | None) -> None:
        """Restore the counters' last valid values saved by export_state."""
        for category, fields in (state or {}).items():
            for field, entry in (fields or {}).items():
                value = _to_float((entry or {}).get("v"))
                stamp = _to_float((entry or {}).get("t"))
                if value is not None and stamp is not None:
                    self._last.setdefault(category, {})[field] = {"v": value, "t": stamp}

    def last_valid(self, category: str, field: str) -> float | None:
        """Return the last valid value of a field."""
        entry = self._last.get(category, {}).get(field)
        return None if entry is None else entry["v"]

    # ---- validation -------------------------------------------------------

    def sanitize(
        self,
        category: str,
        payload: dict[str, Any],
        now: float | None = None,
    ) -> dict[str, Any]:
        """Return a copy of payload where every invalid value is replaced.

        An invalid value becomes the last valid value of the field, or is
        removed when none is known (the sensor then shows unknown).
        """
        rules = FIELD_RULES.get(category)
        if not rules or not isinstance(payload, dict):
            return payload
        now = time.time() if now is None else now
        clean = dict(payload)
        for field, rule in rules.items():
            if field not in clean or clean[field] is None:
                continue
            value = self._check(category, field, rule, clean[field], clean, now)
            if value is None:
                self._reject(category, field, clean[field])
                previous = self.last_valid(category, field)
                if previous is None:
                    clean.pop(field)
                else:
                    clean[field] = previous
            else:
                clean[field] = value
        return clean

    def _check(
        self,
        category: str,
        field: str,
        rule: tuple,
        raw: Any,
        payload: dict[str, Any],
        now: float,
    ) -> float | None:
        """Return the validated value, None when it must be rejected."""
        value = _to_float(raw)
        if value is None:
            return None
        kind = rule[0]
        if kind == RANGE:
            ok = rule[1] <= value <= rule[2]
        elif kind == POWER16:
            value = decode_power16(value)
            ok = -rule[1] <= value <= rule[1]
        elif kind == CAPACITY:
            rated = _to_float(payload.get("rated_capacity"))
            if rated is None or not RATED_RANGE_WH[0] <= rated <= RATED_RANGE_WH[1]:
                rated = self.last_valid(category, "rated_capacity")
            limit = rated * CAPACITY_MARGIN if rated else RATED_RANGE_WH[1]
            ok = 0.0 <= value <= limit
        elif kind == COUNTER:
            return self._check_counter(category, field, value, now)
        else:
            ok = True
        if ok:
            self._remember(category, field, value, now)
            return value
        return None

    def _check_counter(
        self, category: str, field: str, value: float, now: float
    ) -> float | None:
        """Validate an energy counter (Wh) against its last valid value."""
        if not 0.0 <= value <= COUNTER_MAX_WH:
            return None
        last = self._last.get(category, {}).get(field)
        pending = self._pending.setdefault(category, {}).setdefault(field, [])
        if last is None or _plausible_step(last["v"], last["t"], value, now):
            pending.clear()
            self._remember(category, field, value, now)
            return value
        # Decrease or jump: keep it as a candidate until confirmed.
        if pending and not _plausible_step(pending[-1][0], pending[-1][1], value, now):
            pending.clear()
        pending.append((value, now))
        if len(pending) < CONFIRM_READINGS:
            return None
        pending.clear()
        self.resets_accepted[field] = self.resets_accepted.get(field, 0) + 1
        _LOGGER.warning(
            "%s: %s accepted as new counter base (%.0f Wh, previously %.0f Wh) "
            "after %d consistent readings",
            self.name, field, value, last["v"], CONFIRM_READINGS,
        )
        self._remember(category, field, value, now)
        return value

    def _remember(self, category: str, field: str, value: float, now: float) -> None:
        self._last.setdefault(category, {})[field] = {"v": value, "t": now}

    def _reject(self, category: str, field: str, raw: Any) -> None:
        key = f"{category}.{field}"
        self.rejected[key] = self.rejected.get(key, 0) + 1
        _LOGGER.debug("%s: rejected %s=%r", self.name, key, raw)


def _plausible_step(previous: float, previous_t: float, value: float, now: float) -> bool:
    """True if a counter may go from previous to value in the elapsed time."""
    if value < previous:
        return False
    hours = max(0.0, now - previous_t) / 3600.0
    return value - previous <= COUNTER_MAX_RATE_W * hours + COUNTER_MARGIN_WH


class SystemCounters:
    """Monotonic system energy totals built from per-device counter deltas.

    A device that stops answering adds nothing; a device whose counter was
    accepted as reset contributes its new value (energy since the reset);
    one that went back a little only gives the new base.
    The total is unknown until every expected device has reported once
    since start, or ``grace`` seconds have elapsed: a persisted total may be
    older than the last one shown (abrupt stop), and showing it before the
    devices' growth is added would make it go back.
    """

    def __init__(self, expected: Iterable[str], grace: float = 1800.0) -> None:
        """Initialize totals for the given device identifiers."""
        self.expected = set(expected)
        self.grace = grace
        self._started = time.time()
        self.totals: dict[str, float] = {}
        self.last: dict[str, dict[str, float]] = {}
        self.seen: set[str] = set()  # devices that reported since start

    def export_state(self) -> dict[str, Any]:
        """Return the totals and per-device last values."""
        return {"totals": dict(self.totals), "last": {f: dict(m) for f, m in self.last.items()}}

    def load_state(self, state: dict[str, Any] | None) -> None:
        """Restore a state saved by export_state."""
        state = state or {}
        for field, total in (state.get("totals") or {}).items():
            number = _to_float(total)
            if number is not None:
                self.totals[field] = number
        for field, per_device in (state.get("last") or {}).items():
            for device, value in (per_device or {}).items():
                number = _to_float(value)
                if number is not None:
                    self.last.setdefault(field, {})[device] = number

    def update(self, field: str, device: str, value: float | None) -> None:
        """Add the growth of one device counter to the system total."""
        if value is None:
            return
        self.seen.add(device)
        per_device = self.last.setdefault(field, {})
        previous = per_device.get(device)
        if previous is None:
            if field in self.totals:
                # Device new to an existing total: start from its value.
                per_device[device] = value
                return
            per_device[device] = value
            if self._initialisation_done(field):
                self.totals[field] = sum(per_device.values())
            return
        per_device[device] = value
        if field not in self.totals:
            if self._initialisation_done(field):
                self.totals[field] = sum(per_device.values())
            return
        if value < previous * COUNTER_RESET_RATIO:
            self.totals[field] += value  # restarted from zero
        else:  # a slightly lower counter (battery restarted) adds nothing
            self.totals[field] += max(0.0, value - previous)

    def total(self, field: str) -> float | None:
        """Return the system total of a counter, None while unknown."""
        if not (self.expected <= self.seen or self._grace_over()):
            return None
        return self.totals.get(field)

    def _grace_over(self) -> bool:
        return time.time() - self._started >= self.grace

    def _initialisation_done(self, field: str) -> bool:
        reported = set(self.last.get(field, {}))
        if self.expected <= reported:
            return True
        return bool(reported) and self._grace_over()
