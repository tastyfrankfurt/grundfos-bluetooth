"""The Grundfos Bluetooth integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .const import DOMAIN, PENDING_DEVICES
from .coordinator import GrundfosDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR, Platform.SWITCH]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Grundfos Bluetooth from a config entry."""
    _LOGGER.debug("Setting up Grundfos Bluetooth integration")

    coordinator = GrundfosDataUpdateCoordinator(hass, entry)

    # The config flow leaves its live, handshaked connection here so we don't
    # have to make the user press the pump's Connect button a second time.
    pending = hass.data.get(DOMAIN, {}).get(PENDING_DEVICES, {})
    if (device := pending.pop(entry.data[CONF_ADDRESS], None)) and device.is_connected:
        coordinator.adopt_device(device)

    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as err:
        raise ConfigEntryNotReady(f"Unable to connect to device: {err}") from err

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Register reload listener
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    # Disconnect cleanly when Home Assistant stops. BlueZ otherwise keeps the
    # link open, and the pump (one connection only) stops advertising.
    async def _disconnect_on_stop(_event: Event) -> None:
        if coordinator.device:
            await coordinator.device.disconnect()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _disconnect_on_stop)
    )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        coordinator: GrundfosDataUpdateCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_shutdown()

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle removal of an entry."""
    _LOGGER.debug("Removing Grundfos Bluetooth integration entry")

    # Clean up any remaining data for this entry
    if DOMAIN in hass.data and entry.entry_id in hass.data[DOMAIN]:
        coordinator: GrundfosDataUpdateCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_shutdown()


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry."""
    _LOGGER.debug("Reloading Grundfos Bluetooth integration entry")

    # Unload the entry first
    if not await async_unload_entry(hass, entry):
        _LOGGER.error("Failed to unload entry during reload")
        return

    # Setup the entry again
    await async_setup_entry(hass, entry)
