"""Switch platform for Grundfos Bluetooth."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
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
    """Set up Grundfos switches."""
    coordinator: GrundfosDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    # Add pump control switch
    async_add_entities(
        [GrundfosPumpSwitch(coordinator, entry), GrundfosMaxRuntimeSwitch(coordinator, entry)]
    )


class GrundfosPumpSwitch(CoordinatorEntity[GrundfosDataUpdateCoordinator], SwitchEntity):
    """Switch to control the pump."""

    def __init__(
        self,
        coordinator: GrundfosDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_name = "Pump enabled"
        self._attr_unique_id = f"{entry.entry_id}_pump_control"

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
        # Entity is available if coordinator has successfully updated and device is connected
        return (
            self.coordinator.last_update_success
            and self.coordinator.device is not None
            and self.coordinator.device.is_connected
        )

    @property
    def is_on(self) -> bool | None:
        """Return true if the pump is enabled (it starts when pressure drops)."""
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("enabled")

    async def _set(self, enabled: bool) -> None:
        device = self.coordinator.device
        if not device or not device.is_connected:
            raise HomeAssistantError("Pump is not connected")
        _LOGGER.info("Setting pump %s", "enabled" if enabled else "disabled")
        if not await device.set_enabled(enabled):
            raise HomeAssistantError("Pump did not acknowledge the command")
        await self.coordinator.async_request_refresh()
        # The status bits can lag the command; read again shortly to confirm.
        self.coordinator.schedule_confirm_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the pump (GENIBus START)."""
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the pump (GENIBus STOP)."""
        await self._set(False)


class GrundfosMaxRuntimeSwitch(GrundfosPumpSwitch):
    """The pump's own overrun protection: stop with an alarm after the limit."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:timer-stop-outline"

    def __init__(
        self,
        coordinator: GrundfosDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_name = "Maximum runtime"
        self._attr_unique_id = f"{entry.entry_id}_max_runtime_enabled"

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data.get("max_runtime_enabled") is not None

    @property
    def is_on(self) -> bool | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("max_runtime_enabled")

    async def _set(self, enabled: bool) -> None:
        device = self.coordinator.device
        if not device or not device.is_connected:
            raise HomeAssistantError("Pump is not connected")
        _LOGGER.info("Setting maximum runtime %s", "on" if enabled else "off")
        if not await device.set_max_runtime(enabled=enabled):
            raise HomeAssistantError("Pump did not accept the maximum runtime change")
        self.coordinator.async_set_updated_data(device.get_data())
        self.coordinator.schedule_confirm_refresh()
