"""Sensor platform for BTicino Thermostat."""
from __future__ import annotations

import asyncio
import logging

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, PERCENTAGE, EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_NAME, DOMAIN
from .identity import stable_id
from .bticino.thermostat import Thermostat
from .bticino.models import ThermostatStatus

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BTicino Thermostat sensor entities."""
    data = hass.data[DOMAIN][entry.entry_id]
    thermostat: Thermostat = data["thermostat"]

    entities: list[SensorEntity] = [
        BticinoTemperatureSensor(thermostat, entry),
        BticinoHumiditySensor(thermostat, entry),
        BticinoSetpointSensor(thermostat, entry),
        BticinoAddressSensor(entry),
    ]
    bands = RegulationBands(thermostat)
    entities.extend(
        BticinoRegulationBandSensor(thermostat, entry, bands, function)
        for function in ("heating", "cooling"))
    if entry.data.get(CONF_NAME):
        entities.append(BticinoNameSensor(entry))
    async_add_entities(entities)


class BticinoSensorBase(SensorEntity):
    """Base class for BTicino thermostat sensors."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, thermostat: Thermostat, entry: ConfigEntry) -> None:
        self._thermostat = thermostat
        self._entry = entry
        self._attr_device_info = {
            "identifiers": {(DOMAIN, stable_id(entry))},
        }

    async def async_added_to_hass(self) -> None:
        """Register for push updates."""
        self._thermostat.on_status_update(self._on_status_update)

    @callback
    def _on_status_update(self, status: ThermostatStatus) -> None:
        """Handle push status update."""
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self._thermostat.connected


class BticinoTemperatureSensor(BticinoSensorBase):
    """Ambient temperature sensor."""

    _attr_translation_key = "temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(self, thermostat: Thermostat, entry: ConfigEntry) -> None:
        super().__init__(thermostat, entry)
        self._attr_unique_id = f"bticino_{stable_id(entry)}_temperature"

    @property
    def native_value(self) -> float | None:
        status = self._thermostat.status
        return status.ambient_temperature or status.measured_temperature


class BticinoHumiditySensor(BticinoSensorBase):
    """Ambient humidity sensor."""

    _attr_translation_key = "humidity"
    _attr_device_class = SensorDeviceClass.HUMIDITY
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(self, thermostat: Thermostat, entry: ConfigEntry) -> None:
        super().__init__(thermostat, entry)
        self._attr_unique_id = f"bticino_{stable_id(entry)}_humidity"

    @property
    def native_value(self) -> float | None:
        return self._thermostat.status.ambient_humidity


class BticinoSetpointSensor(BticinoSensorBase):
    """Setpoint temperature sensor."""

    _attr_translation_key = "setpoint"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(self, thermostat: Thermostat, entry: ConfigEntry) -> None:
        super().__init__(thermostat, entry)
        self._attr_unique_id = f"bticino_{stable_id(entry)}_setpoint"

    @property
    def native_value(self) -> float | None:
        return self._thermostat.status.setpoint


class BticinoEntryInfoSensor(SensorEntity):
    """Diagnostic sensor showing a fixed fact about how the thermostat was set up.

    It tells which thermostat a device is: the value comes from the config
    entry, so it is shown even while the thermostat is unreachable. The entry
    is reloaded when it is reconfigured, which refreshes the value.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, key: str, value: str) -> None:
        self._attr_translation_key = key
        self._attr_unique_id = f"bticino_{stable_id(entry)}_{key}"
        self._attr_native_value = value
        self._attr_device_info = {
            "identifiers": {(DOMAIN, stable_id(entry))},
        }


class BticinoAddressSensor(BticinoEntryInfoSensor):
    """Local address the integration is configured to reach the thermostat at."""

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "ip_address", entry.data[CONF_HOST])


class BticinoNameSensor(BticinoEntryInfoSensor):
    """Name the thermostat has in the BTicino app (cloud setup only)."""

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "bticino_name", entry.data[CONF_NAME])


class RegulationBands:
    """The regulation bands of one thermostat, read once for both sensors."""

    def __init__(self, thermostat: Thermostat) -> None:
        self._thermostat = thermostat
        self._lock = asyncio.Lock()
        self.values: dict = {}

    async def async_load(self) -> None:
        """Read the bands unless they are known; a failed read is retried later."""
        async with self._lock:
            if self.values or not self._thermostat.connected:
                return
            try:
                self.values = await self._thermostat.read_regulation_bands()
            except Exception as err:  # noqa: BLE001 - optional information
                _LOGGER.debug("Regulation bands not read (%s)", type(err).__name__)


class BticinoRegulationBandSensor(BticinoSensorBase):
    """Regulation band (hysteresis) set on the thermostat for one function.

    Read only: it is part of the thermostat's configuration and is read when
    the integration starts, so a change made on the thermostat or in the app
    shows after the integration is reloaded.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, thermostat: Thermostat, entry: ConfigEntry,
                 bands: RegulationBands, function: str) -> None:
        super().__init__(thermostat, entry)
        self._bands = bands
        self._function = function
        self._attr_translation_key = f"{function}_regulation_band"
        self._attr_unique_id = f"bticino_{stable_id(entry)}_{function}_regulation_band"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.hass.async_create_task(self._async_refresh())

    async def _async_refresh(self) -> None:
        await self._bands.async_load()
        self.async_write_ha_state()

    @callback
    def _on_status_update(self, status: ThermostatStatus) -> None:
        if not self._bands.values:  # not read yet, e.g. it was offline at start
            self.hass.async_create_task(self._async_refresh())
        self.async_write_ha_state()

    @property
    def native_value(self) -> float | None:
        return self._bands.values.get(self._function)

    @property
    def native_unit_of_measurement(self) -> str:
        if self._bands.values.get("temperature_format") == "FAHRENHEIT":
            return UnitOfTemperature.FAHRENHEIT
        return UnitOfTemperature.CELSIUS

