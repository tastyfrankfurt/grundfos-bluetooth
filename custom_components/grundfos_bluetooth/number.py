"""Number platform for Grundfos Bluetooth: the maximum runtime limit."""

from __future__ import annotations

import logging

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MAX_RUNTIME_MAX_MINUTES, MAX_RUNTIME_MIN_MINUTES
from .coordinator import GrundfosDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Grundfos number entities."""
    coordinator: GrundfosDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([GrundfosMaxRuntimeNumber(coordinator, entry)])


class GrundfosMaxRuntimeNumber(CoordinatorEntity[GrundfosDataUpdateCoordinator], NumberEntity):
    """How long the pump may run continuously before it stops with an alarm."""

    _attr_name = "Maximum runtime limit"
    _attr_icon = "mdi:timer-cog-outline"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_native_min_value = MAX_RUNTIME_MIN_MINUTES
    _attr_native_max_value = MAX_RUNTIME_MAX_MINUTES
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: GrundfosDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_max_runtime_minutes"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    @property
    def available(self) -> bool:
        return (
            self.coordinator.last_update_success
            and self.coordinator.data is not None
            and self.coordinator.data.get("max_runtime_minutes") is not None
            and self.coordinator.device is not None
            and self.coordinator.device.is_connected
        )

    @property
    def native_value(self) -> float | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("max_runtime_minutes")

    async def async_set_native_value(self, value: float) -> None:
        device = self.coordinator.device
        if not device or not device.is_connected:
            raise HomeAssistantError("Pump is not connected")
        _LOGGER.info("Setting maximum runtime limit to %s min", value)
        if not await device.set_max_runtime(minutes=value):
            raise HomeAssistantError("Pump did not accept the maximum runtime limit")
        self.coordinator.async_set_updated_data(device.get_data())
        # Bluetooth replies can lag: read the setting again shortly to confirm.
        self.coordinator.schedule_confirm_refresh()
