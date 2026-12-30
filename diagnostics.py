"""Diagnostics for BTicino Thermostat.

Home Assistant offers the result as "Download diagnostics" on the device and
integration pages. It shows everything the thermostat reports, including the
fields this integration does not use yet, without any secret.
"""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN

REDACTED = "**REDACTED**"
# A field whose name contains one of these is never written out.
_PRIVATE = ("pin", "psw", "pass", "token", "secret", "ssid", "user",
            "latitude", "longitude")
# Fields of device_state that the integration already reads.
_STATE_FIELDS_IN_USE = frozenset({
    "mode", "function", "setpoint", "measured_temperature",
    "ambient_temperature_value", "ambient_relative_humidity_value",
    "program_number", "temperature_format",
    "heating_thermoregulation_load_state", "cooling_thermoregulation_load_state",
    "timestamp", "ip", "use_date_and_time_validity", "init_date_and_time_validity",
    "end_date_and_time_validity", "is_device_date_and_time_valid", "boostTime",
})


def _redact(data: dict[str, Any]) -> dict[str, Any]:
    return {
        key: REDACTED if any(word in str(key).lower() for word in _PRIVATE) else value
        for key, value in data.items()
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return what the thermostat of this entry reports."""
    thermostat = hass.data[DOMAIN][entry.entry_id]["thermostat"]
    state = dict(thermostat.status.raw_params)
    try:
        configuration: Any = await thermostat.read_configuration_field_names()
    except Exception as err:  # noqa: BLE001 - diagnostics must still be produced
        # Only the kind of error: its text could quote the configuration.
        configuration = f"not available ({type(err).__name__})"
    return {
        "entry": {
            "title": entry.title,
            "unique_id": entry.unique_id,
            "data": _redact(dict(entry.data)),
        },
        "connected": thermostat.connected,
        "device_state": _redact(state),
        "device_state_fields_not_used": sorted(set(state) - _STATE_FIELDS_IN_USE),
        "unused_events": dict(thermostat.unused_events),
        "configuration_field_names": configuration,
    }
