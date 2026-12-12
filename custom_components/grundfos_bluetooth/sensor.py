"""Sensor platform for Grundfos Bluetooth."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import GrundfosDataUpdateCoordinator
from .genibus import alarm_name

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Grundfos sensors."""
    coordinator: GrundfosDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    # Define sensors based on typical pump data
    sensors = [
        GrundfosStatusSensor(coordinator, entry),
        GrundfosModelSensor(coordinator, entry),
        GrundfosSerialSensor(coordinator, entry),
        GrundfosFirmwareSensor(coordinator, entry),
        *(GrundfosUsageSensor(coordinator, entry, spec) for spec in USAGE_SENSORS),
        GrundfosAlarmSensor(coordinator, entry, "alarm_codes", "Alarm", "mdi:alarm-light"),
        GrundfosAlarmSensor(coordinator, entry, "warning_codes", "Warning", "mdi:alert-outline"),
    ]

    async_add_entities(sensors)


class GrundfosBaseSensor(CoordinatorEntity[GrundfosDataUpdateCoordinator], SensorEntity):
    """Base class for Grundfos sensors."""

    def __init__(
        self,
        coordinator: GrundfosDataUpdateCoordinator,
        entry: ConfigEntry,
        sensor_type: str,
        name: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_name = name
        self._attr_unique_id = f"{entry.entry_id}_{sensor_type}"
        self._sensor_type = sensor_type

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.data.get("name", "Grundfos Pump"),
            manufacturer="Grundfos",
            model=coordinator.data.get("model", "Unknown") if coordinator.data else "Unknown",
            sw_version=coordinator.data.get("firmware") if coordinator.data else None,
        )

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        # Entity is available if coordinator has successfully updated and has data
        # Note: We don't require device.is_connected because coordinator disconnects
        # after each successful update to prevent timeout issues
        return self.coordinator.last_update_success and self.coordinator.data is not None


class GrundfosStatusSensor(GrundfosBaseSensor):
    """Sensor for pump status."""

    def __init__(
        self,
        coordinator: GrundfosDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry, "status", "Pump Status")

    @property
    def native_value(self) -> str | None:
        """Return the state of the sensor."""
        if not self.coordinator.data:
            return None
        # Show Connected if last update was successful
        # Note: coordinator disconnects after each update to prevent timeout issues
        # so we check last_update_success instead of is_connected
        return "Connected" if self.coordinator.last_update_success else "Disconnected"


class GrundfosModelSensor(GrundfosBaseSensor):
    """Sensor for pump model."""

    def __init__(
        self,
        coordinator: GrundfosDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry, "model", "Pump Model")

    @property
    def native_value(self) -> str | None:
        """Return the state of the sensor."""
        return self.coordinator.data.get("model")


class GrundfosSerialSensor(GrundfosBaseSensor):
    """Sensor for pump serial number."""

    def __init__(
        self,
        coordinator: GrundfosDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry, "serial", "Pump Serial Number")

    @property
    def native_value(self) -> str | None:
        """Return the state of the sensor."""
        return self.coordinator.data.get("serial_number")


class GrundfosFirmwareSensor(GrundfosBaseSensor):
    """Sensor for firmware version."""

    def __init__(
        self,
        coordinator: GrundfosDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, entry, "firmware", "Firmware Version")

    @property
    def native_value(self) -> str | None:
        """Return the state of the sensor."""
        return self.coordinator.data.get("firmware")


@dataclass(frozen=True)
class UsageSpec:
    key: str
    name: str
    icon: str
    unit: str | None = None
    device_class: SensorDeviceClass | None = None
    diagnostic: bool = False


# Usage statistics the pump keeps itself (the same figures the Grundfos GO app
# shows). The SCALA1 has no flow sensor and reports no flow, power or speed.
USAGE_SENSORS = (
    UsageSpec("total_starts", "Total starts", "mdi:counter"),
    UsageSpec(
        "total_running_hours",
        "Total running time",
        "mdi:timer-outline",
        UnitOfTime.HOURS,
        SensorDeviceClass.DURATION,
    ),
    UsageSpec("starts_today", "Starts today", "mdi:counter"),
    UsageSpec(
        "running_minutes_today",
        "Running time today",
        "mdi:timer-outline",
        UnitOfTime.MINUTES,
        SensorDeviceClass.DURATION,
    ),
    UsageSpec(
        "powered_on_hours",
        "Powered on time",
        "mdi:power-plug-outline",
        UnitOfTime.HOURS,
        SensorDeviceClass.DURATION,
        diagnostic=True,
    ),
)


class GrundfosUsageSensor(GrundfosBaseSensor):
    """A starts / running time counter read from the pump."""

    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(
        self,
        coordinator: GrundfosDataUpdateCoordinator,
        entry: ConfigEntry,
        spec: UsageSpec,
    ) -> None:
        super().__init__(coordinator, entry, spec.key, spec.name)
        self._spec = spec
        self._attr_icon = spec.icon
        self._attr_native_unit_of_measurement = spec.unit
        self._attr_device_class = spec.device_class
        if spec.diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data.get(self._spec.key) is not None

    @property
    def native_value(self) -> float | int | None:
        return self.coordinator.data.get(self._spec.key)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        data = self.coordinator.data or {}
        if self._spec.key == "starts_today":
            return {"yesterday": data.get("starts_yesterday"), **_pump_day(data)}
        if self._spec.key == "running_minutes_today":
            return {"yesterday": data.get("running_minutes_yesterday"), **_pump_day(data)}
        if self._spec.key == "total_running_hours":
            # All seven lifetime counters, two of them not yet identified.
            return {"raw_counters": data.get("counters_raw")}
        return None


def _pump_day(data: dict[str, Any]) -> dict[str, Any]:
    """The pump's own idea of "today", so a wrong pump clock is visible."""
    start = data.get("pump_day_start")
    if start is None:
        return {}
    return {"pump_date": datetime.fromtimestamp(start, timezone.utc).date().isoformat()}


class GrundfosAlarmSensor(GrundfosBaseSensor):
    """The pump's active alarm (or warning) by name, or "None"."""

    def __init__(
        self,
        coordinator: GrundfosDataUpdateCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator, entry, key.removesuffix("_codes"), name)
        self._key = key
        self._attr_icon = icon

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data.get(self._key) is not None

    @property
    def native_value(self) -> str | None:
        codes = self.coordinator.data.get(self._key)
        if codes is None:
            return None
        return ", ".join(alarm_name(c) for c in codes) if codes else "None"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"codes": self.coordinator.data.get(self._key) or []}
