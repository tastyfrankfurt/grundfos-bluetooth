"""DataUpdateCoordinator for Grundfos Bluetooth."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import timedelta
from typing import Any

from bleak.backends.device import BLEDevice
from bleak_retry_connector import close_stale_connections_by_address
from homeassistant.components import bluetooth, persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_SCAN_INTERVAL,
    CONFIRM_REFRESH_DELAY,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    KEEP_ALIVE_INTERVAL,
)
from .grundfos_device import GrundfosDevice

_LOGGER = logging.getLogger(__name__)

# After freeing a stale connection, how long to wait for the pump to advertise.
READVERTISE_WAIT = 20


class GrundfosDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Class to manage fetching Grundfos data."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        self.entry = entry
        self.device_address = entry.data[CONF_ADDRESS]
        self.device: GrundfosDevice | None = None
        self._ble_device: BLEDevice | None = None
        self._device_info_read: bool = False  # Track if device info has been read
        self._keep_alive_task: asyncio.Task | None = None
        self._connect_failures = 0
        self._confirm_cancel: CALLBACK_TYPE | None = None

        # Get scan interval from options, fallback to default
        scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Keep the connection alive and return the latest data.

        We stay connected (like the Grundfos GO app) so controls respond
        instantly. If the link drops we reconnect on the next update; the bond
        made during setup means no button press is needed for that.
        """
        if self.entry.disabled_by is not None:
            raise UpdateFailed("Integration is disabled")

        if not self.device or not self.device.is_connected:
            await self._ensure_connection()

        if self.device is None:
            raise UpdateFailed("Pump is not connected")
        if not await self.device.keep_alive():
            # One retry before declaring the link dead.
            if not await self.device.keep_alive():
                await self._mark_lost()
                raise UpdateFailed("Pump stopped answering")

        await self.device.read_pump_status()
        await self.device.read_usage()
        await self.device.read_max_runtime()
        await self.device.read_alarms()
        return self.device.get_data()

    def schedule_confirm_refresh(self) -> None:
        """Re-read the pump a few seconds after a change, to confirm it took."""
        if self._confirm_cancel:
            self._confirm_cancel()

        @callback
        def _refresh(_now) -> None:
            self._confirm_cancel = None
            self.hass.async_create_task(self.async_request_refresh())

        self._confirm_cancel = async_call_later(self.hass, CONFIRM_REFRESH_DELAY, _refresh)

    def adopt_device(self, device: GrundfosDevice) -> None:
        """Take over a device the config flow already connected and handshaked."""
        self.device = device
        self._ble_device = device.ble_device
        self._device_info_read = bool(device.get_data())
        self._start_keep_alive()

    def _start_keep_alive(self) -> None:
        """Send the app's keep-alive every few seconds, as the Grundfos GO app does."""
        if self._keep_alive_task and not self._keep_alive_task.done():
            return
        self._keep_alive_task = self.entry.async_create_background_task(
            self.hass, self._keep_alive_loop(), f"{DOMAIN}_keep_alive_{self.device_address}"
        )

    async def _keep_alive_loop(self) -> None:
        misses = 0
        while self.device and self.device.is_connected:
            await asyncio.sleep(KEEP_ALIVE_INTERVAL)
            try:
                ok = await self.device.keep_alive()
            except RuntimeError:
                ok = False
            misses = 0 if ok else misses + 1
            if misses >= 3:
                _LOGGER.warning("Pump %s missed 3 keep-alives", self.device_address)
                await self._mark_lost()
                self.async_set_update_error(UpdateFailed("Pump stopped answering"))
                return

    async def _mark_lost(self) -> None:
        if self.device:
            with contextlib.suppress(Exception):
                await self.device.disconnect()

    def _ask_for_connect_button(self) -> None:
        persistent_notification.async_create(
            self.hass,
            (
                f"Home Assistant cannot reconnect to {self.entry.title}. Check the pump "
                "is powered and in range. If the pump was reset or its pairings were "
                "cleared, press **Connect** on the pump (blue LED flashing): Home "
                "Assistant will pair again automatically on its next try."
            ),
            title="Grundfos pump: press Connect",
            notification_id=self._notification_id,
        )

    @property
    def _notification_id(self) -> str:
        return f"{DOMAIN}_press_connect_{self.entry.entry_id}"

    async def _ensure_connection(self) -> None:
        """Connect and do the GENIBus handshake."""
        self._ble_device = (
            bluetooth.async_ble_device_from_address(
                self.hass, self.device_address, connectable=True
            )
            or await self._free_stale_connection()
        )
        if not self._ble_device:
            raise UpdateFailed(
                f"Pump {self.device_address} is not visible. Check it is powered and "
                "in range, and that the Grundfos GO app is closed."
            )

        if not self.device:
            self.device = GrundfosDevice(self._ble_device)
        else:
            self.device.ble_device = self._ble_device

        _LOGGER.info("Connecting to pump %s", self.device_address)
        if not await self.device.connect(pair=self._connect_failures >= 2):
            self._connect_failures += 1
            # A link BlueZ still holds (e.g. right after a reload) makes the
            # pump refuse us; free it so the next retry can connect.
            await self._close_stale()
            if self._connect_failures >= 2:
                self._ask_for_connect_button()
            raise UpdateFailed("Pump refused the connection. Press Connect on the pump.")

        self._connect_failures = 0
        persistent_notification.async_dismiss(self.hass, self._notification_id)

        if not self._device_info_read or not self.device.get_data():
            await self.device.read_device_info()
            self._device_info_read = True

        self._start_keep_alive()

    async def _free_stale_connection(self) -> BLEDevice | None:
        """Drop a connection BlueZ kept open from before a restart.

        BlueZ does not disconnect a device when Home Assistant restarts, and
        the pump stops advertising while connected (one connection only), so
        Home Assistant would never see it again. Disconnect it and wait for
        the pump to advertise.
        """
        if not await self._close_stale():
            return None
        try:
            info = await bluetooth.async_process_advertisements(
                self.hass,
                lambda _info: True,
                {"address": self.device_address, "connectable": True},
                bluetooth.BluetoothScanningMode.ACTIVE,
                READVERTISE_WAIT,
            )
        except TimeoutError:
            return None
        _LOGGER.info("Pump %s is advertising again", self.device_address)
        return info.device

    async def _close_stale(self) -> bool:
        """Ask BlueZ to drop any connection to the pump; False if that failed."""
        try:
            await close_stale_connections_by_address(self.device_address)
        except Exception as ex:  # noqa: BLE001
            _LOGGER.debug("Could not check for a stale connection: %s", ex)
            return False
        return True

    async def async_shutdown(self) -> None:
        """Shutdown the coordinator."""
        if self._confirm_cancel:
            self._confirm_cancel()
            self._confirm_cancel = None
        if self._keep_alive_task:
            self._keep_alive_task.cancel()
            self._keep_alive_task = None
        if self.device:
            try:
                await self.device.disconnect()
            except Exception as ex:  # noqa: BLE001
                _LOGGER.warning("Error disconnecting device during shutdown: %s", ex)
            finally:
                self.device = None
        # Make sure BlueZ really let go, or the pump (one connection only)
        # stays invisible until Home Assistant restarts.
        await self._close_stale()
        self._ble_device = None
        await super().async_shutdown()
