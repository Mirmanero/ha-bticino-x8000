"""Climate platform for BTicino Thermostat."""
from __future__ import annotations

import logging
from typing import Any
import voluptuous as vol

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.components.climate.const import PRESET_NONE
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, CONF_HOST, UnitOfTemperature
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback, async_get_current_platform

from .const import DOMAIN
from .bticino.thermostat import Thermostat
from .bticino.models import ThermostatStatus

_LOGGER = logging.getLogger(__name__)

PRESET_PROTECTION = "protection"
PRESET_BOOST_30 = "boost_30"
PRESET_BOOST_60 = "boost_60"
PRESET_BOOST_90 = "boost_90"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the BTicino Thermostat climate entity."""
    data = hass.data[DOMAIN][entry.entry_id]
    thermostat: Thermostat = data["thermostat"]
    async_add_entities([BticinoClimateEntity(thermostat, entry)], True)
    async_get_current_platform().async_register_entity_service(
        "read_program",
        {vol.Required("program_number"): vol.All(vol.Coerce(int), vol.Range(min=0, max=10))},
        "async_read_program",
        supports_response=SupportsResponse.ONLY,
    )
    async_get_current_platform().async_register_entity_service(
        "read_temperature_presets", {vol.Optional("allow_unverified", default=False): bool},
        "async_read_temperature_presets",
        supports_response=SupportsResponse.ONLY,
    )


class BticinoClimateEntity(ClimateEntity):
    """Climate entity for a BTicino Smarther thermostat."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_translation_key = "bticino_thermostat"
    _attr_should_poll = False
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 0.5
    _attr_min_temp = 7.0
    _attr_max_temp = 40.0
    _attr_preset_modes = [
        PRESET_NONE, PRESET_BOOST_30, PRESET_BOOST_60, PRESET_BOOST_90,
        PRESET_PROTECTION,
    ]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE
    )

    def __init__(self, thermostat: Thermostat, entry: ConfigEntry) -> None:
        """Initialize the climate entity."""
        self._thermostat = thermostat
        self._entry = entry
        self._attr_unique_id = f"bticino_{entry.data[CONF_HOST]}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.data[CONF_HOST])},
            "name": f"BTicino Thermostat ({entry.data[CONF_HOST]})",
            "manufacturer": "BTicino",
            "model": "Smarther Thermostat",
        }

    @property
    def available(self) -> bool:
        """Return True if the thermostat is connected."""
        return self._thermostat.connected

    @property
    def current_temperature(self) -> float | None:
        """Return the current measured temperature."""
        status = self._thermostat.status
        return status.ambient_temperature or status.measured_temperature

    @property
    def current_humidity(self) -> float | None:
        """Return the current measured humidity."""
        return self._thermostat.status.ambient_humidity

    @property
    def target_temperature(self) -> float | None:
        """Return the target temperature."""
        return self._thermostat.status.setpoint

    def _manual_hvac_mode(self) -> HVACMode:
        """HVAC mode that stands for manual control in the current function."""
        if self._thermostat.status.function == "COOLING":
            return HVACMode.COOL
        return HVACMode.HEAT

    @property
    def hvac_modes(self) -> list[HVACMode]:
        """Offer cool instead of heat while the thermostat is set to cooling.

        The function itself is changed with the function select entity.
        """
        return [HVACMode.OFF, HVACMode.AUTO, self._manual_hvac_mode()]

    @property
    def hvac_mode(self) -> HVACMode:
        """Return the current HVAC mode."""
        mode = self._thermostat.status.mode
        if mode is None or mode in ("OFF", "PROTECTION"):
            return HVACMode.OFF
        if mode == "AUTOMATIC":
            return HVACMode.AUTO
        # MANUAL and BOOST → HEAT or COOL (means "actively controlled")
        return self._manual_hvac_mode()

    @property
    def hvac_action(self) -> HVACAction:
        """Return the current HVAC action based on load states."""
        status = self._thermostat.status
        if status.mode is None or status.mode == "OFF":
            return HVACAction.OFF

        # Converte in stringa e maiuscolo per intercettare "ON", "on", "ACTIVE", o "True"
        heating_state = str(status.heating_load_state).upper()
        if heating_state in ("ON", "ACTIVE", "TRUE", "1"):
            return HVACAction.HEATING

        cooling_state = str(status.cooling_load_state).upper()
        if cooling_state in ("ON", "ACTIVE", "TRUE", "1"):
            return HVACAction.COOLING

        return HVACAction.IDLE

    @property
    def preset_mode(self) -> str:
        """Return the current preset mode."""
        status = self._thermostat.status
        if status.mode == "BOOST":
            return {
                30: PRESET_BOOST_30,
                60: PRESET_BOOST_60,
                90: PRESET_BOOST_90,
            }[status.boost_minutes]
        if status.mode == "PROTECTION":
            return PRESET_PROTECTION
        return PRESET_NONE

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the device specific state attributes."""
        status = self._thermostat.status
        return {
            "program_mode": status.mode,  # Espone "AUTOMATIC", "MANUAL", "BOOST", ecc.
            "current_function": status.function,
            "program_number": status.program_number,
            "use_date_and_time_validity": status.use_date_and_time_validity,
            "end_date_and_time_validity": status.end_date_and_time_validity,
        }

    async def _async_set_mode(self, **kwargs: Any) -> None:
        """Surface rejected commands; only device reports update HA state."""
        try:
            accepted = await self._thermostat.set_mode(**kwargs)
        except Exception as err:
            raise HomeAssistantError(str(err)) from err
        if not accepted:
            raise HomeAssistantError("Thermostat did not acknowledge the mode change")

    async def async_read_program(self, program_number: int) -> dict[str, Any]:
        """Return a read-only program snapshot as the action response."""
        try:
            return await self._thermostat.read_program(program_number)
        except Exception as err:
            raise HomeAssistantError(f"Could not read program: {err}") from err

    async def async_read_temperature_presets(self, allow_unverified: bool = False) -> dict[str, Any]:
        """Expose temperature settings without raw configuration or network data."""
        try:
            return await self._thermostat.read_temperature_presets(allow_unverified=allow_unverified)
        except Exception as err:
            raise HomeAssistantError(f"Could not read temperature presets: {err}") from err

    def _current_function(self) -> str:
        """Return the current function from thermostat status."""
        return self._thermostat.status.function or "HEATING"

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set HVAC mode (never changes function)."""
        if hvac_mode == HVACMode.OFF:
            await self._async_set_mode(mode="OFF", function=self._current_function())
        elif hvac_mode == HVACMode.AUTO:
            await self._async_set_mode(
                mode="AUTOMATIC",
                function=self._current_function(),
            )
        elif hvac_mode in (HVACMode.HEAT, HVACMode.COOL):
            await self._async_set_mode(
                mode="MANUAL",
                function=self._current_function(),
                setpoint=self._thermostat.status.setpoint,
            )

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set target temperature."""
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return

        await self._async_set_mode(
            mode="MANUAL",
            function=self._current_function(),
            setpoint=temperature,
        )

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set preset mode."""
        if preset_mode in (PRESET_BOOST_30, PRESET_BOOST_60, PRESET_BOOST_90):
            minutes = {
                PRESET_BOOST_30: 30,
                PRESET_BOOST_60: 60,
                PRESET_BOOST_90: 90,
            }[preset_mode]
            await self._async_set_mode(
                mode="BOOST",
                function=self._current_function(),
                boost_minutes=minutes,
            )
        elif preset_mode == PRESET_PROTECTION:
            await self._async_set_mode(
                mode="PROTECTION", function=self._current_function())
        elif preset_mode == PRESET_NONE:
            await self._async_set_mode(
                mode="AUTOMATIC",
                function=self._current_function(),
            )

    async def async_added_to_hass(self) -> None:
        """Run when entity is added to hass: connect and register callbacks."""
        self._thermostat.on_status_update(self._on_status_update)
        self._thermostat.on_disconnect(self._on_disconnect)
        # _conn is None once the thermostat was disconnected (e.g. the entry
        # is being reloaded while the platform is still adding entities).
        # Registering on None raised AttributeError and left the entry loaded
        # with no climate entity and every other entity unavailable.
        if self._thermostat._conn is not None:
            self._thermostat._conn.on_connect(self._on_connect)
        else:
            _LOGGER.warning("Thermostat not connected, reconnect callback not registered")

        try:
            await self._thermostat.get_status()
            self.async_write_ha_state()
        except Exception:
            _LOGGER.warning("Could not get initial status, waiting for push update")

    @callback
    def _on_status_update(self, status: ThermostatStatus) -> None:
        """Handle push status update from thermostat."""
        self.async_write_ha_state()

    @callback
    def _on_disconnect(self) -> None:
        """Handle thermostat disconnection."""
        _LOGGER.warning("Thermostat disconnected")
        self.async_write_ha_state()

    @callback
    def _on_connect(self) -> None:
        """Handle thermostat reconnection."""
        _LOGGER.info("Thermostat reconnected")
        self.hass.async_create_task(self._async_refresh_after_reconnect())

    async def _async_refresh_after_reconnect(self) -> None:
        """Refresh status after reconnection."""
        try:
            await self._thermostat.get_status()
            self.async_write_ha_state()
        except Exception:
            _LOGGER.warning("Could not refresh status after reconnect")
