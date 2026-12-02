"""Sensors for the Sonoff BMT01: probe temperatures, probe status, battery."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import BMT01ConfigEntry
from .client import BMT01Client
from .entity import BMT01Entity
from .protocol import PROBE_COUNT, PROBE_STATUSES, STATUS_OK


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BMT01ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BMT01 sensors."""
    client = entry.runtime_data
    entities: list[SensorEntity] = []
    for index in range(PROBE_COUNT):
        entities.append(BMT01ProbeSensor(client, index))
        entities.append(BMT01ProbeStatusSensor(client, index))
    entities.append(BMT01BatterySensor(client))
    for index in range(PROBE_COUNT):
        entities.append(BMT01OffsetSensor(client, index))
    entities.append(BMT01SessionSensor(client))
    async_add_entities(entities)


class BMT01ProbeSensor(BMT01Entity, SensorEntity):
    """Probe temperature in °C; unavailable unless the probe reports a value."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(self, client: BMT01Client, index: int) -> None:
        """Initialise."""
        super().__init__(client, f"probe_{index + 1}", f"Probe {index + 1}")
        self._index = index

    @property
    def available(self) -> bool:
        """Only while connected and the probe reports a temperature."""
        return self._client.connected and isinstance(
            self._client.probes[self._index], float
        )

    @property
    def native_value(self) -> float | None:
        """Current temperature."""
        value = self._client.probes[self._index]
        return value if isinstance(value, float) else None


class BMT01ProbeStatusSensor(BMT01Entity, SensorEntity):
    """Probe status as the device reports it."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = PROBE_STATUSES

    def __init__(self, client: BMT01Client, index: int) -> None:
        """Initialise."""
        super().__init__(
            client, f"probe_{index + 1}_status", f"Probe {index + 1} status"
        )
        self._index = index

    @property
    def available(self) -> bool:
        """While connected and a reading has arrived."""
        return self._client.connected and self._client.probes[self._index] is not None

    @property
    def native_value(self) -> str | None:
        """ok, not_connected, too_high, too_low or invalid."""
        value = self._client.probes[self._index]
        if isinstance(value, float):
            return STATUS_OK
        return value


class BMT01BatterySensor(BMT01Entity, SensorEntity):
    """Battery level; keeps the last known value while disconnected."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, client: BMT01Client) -> None:
        """Initialise."""
        super().__init__(client, "battery", "Battery")

    @property
    def available(self) -> bool:
        """Once a reading has been received."""
        return self._client.battery is not None

    @property
    def native_value(self) -> int | None:
        """Battery percentage."""
        return self._client.battery


class BMT01OffsetSensor(BMT01Entity, SensorEntity):
    """Verified stored offset, always a Celsius difference."""

    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:tune"
    # No temperature device class: converting an offset must not add 32.

    def __init__(self, client: BMT01Client, index: int) -> None:
        super().__init__(client, f"probe_{index + 1}_offset", f"Probe {index + 1} offset")
        self._index = index

    @property
    def available(self) -> bool:
        return self._client.connected and self._client.calibration_valid

    @property
    def native_value(self) -> int | None:
        offsets = self._client.calibration_offsets
        return offsets[self._index] if offsets is not None else None


class BMT01SessionSensor(BMT01Entity, SensorEntity):
    """Diagnostic connection stage, also useful while disconnected."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [
        "disconnected", "connecting", "authenticating", "syncing",
        "ready", "reauth_required",
    ]

    def __init__(self, client: BMT01Client) -> None:
        super().__init__(client, "session_state", "Connection stage")

    @property
    def native_value(self) -> str:
        return self._client.session_state
