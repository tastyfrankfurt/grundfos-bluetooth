"""Button platform for Grundfos Bluetooth: reset the pump's alarm."""

from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import GrundfosDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Grundfos buttons."""
    coordinator: GrundfosDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([GrundfosResetAlarmButton(coordinator, entry)])


class GrundfosResetAlarmButton(CoordinatorEntity[GrundfosDataUpdateCoordinator], ButtonEntity):
    """Clear the pump's alarm, like Reset on its panel or in the Grundfos GO app."""

    _attr_name = "Reset alarm"
    _attr_icon = "mdi:alarm-light-off-outline"

    def __init__(
        self,
        coordinator: GrundfosDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_reset_alarm"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    @property
    def available(self) -> bool:
        return (
            self.coordinator.last_update_success
            and self.coordinator.device is not None
            and self.coordinator.device.is_connected
        )

    async def async_press(self) -> None:
        device = self.coordinator.device
        if not device or not device.is_connected:
            raise HomeAssistantError("Pump is not connected")
        result = await device.reset_alarm()
        # The alarm list can lag the reset (and a missing reply may just be
        # slow Bluetooth): read now and again shortly to show the outcome.
        await self.coordinator.async_request_refresh()
        self.coordinator.schedule_confirm_refresh()
        if result is False:
            raise HomeAssistantError("Pump rejected the alarm reset")
