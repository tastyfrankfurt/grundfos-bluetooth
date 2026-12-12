"""Binary sensors for Grundfos Bluetooth: motor running and water demand."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import GrundfosDataUpdateCoordinator

# (data key, name, device class, icon)
BINARY_SENSORS = (
    ("running", "Motor running", BinarySensorDeviceClass.RUNNING, "mdi:pump"),
    ("demand", "Water demand", None, "mdi:water-alert"),
    ("alarm_codes", "Alarm active", BinarySensorDeviceClass.PROBLEM, "mdi:alarm-light"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Grundfos binary sensors."""
    coordinator: GrundfosDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(GrundfosBinarySensor(coordinator, entry, *spec) for spec in BINARY_SENSORS)


class GrundfosBinarySensor(CoordinatorEntity[GrundfosDataUpdateCoordinator], BinarySensorEntity):
    """A status bit from the pump's status object."""

    def __init__(
        self,
        coordinator: GrundfosDataUpdateCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        device_class: BinarySensorDeviceClass | None,
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_name = name
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_class = device_class
        self._attr_icon = icon
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    @property
    def is_on(self) -> bool | None:
        if not self.coordinator.data:
            return None
        value = self.coordinator.data.get(self._key)
        if isinstance(value, list):  # alarm codes: on while any is active
            return bool(value)
        return value
