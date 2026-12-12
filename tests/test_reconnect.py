"""After a restart, a connection BlueZ kept open is freed so the pump advertises."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.grundfos_bluetooth import coordinator as coord

ADDRESS = "FC:A8:9B:04:B0:75"


def _coordinator(hass):
    entry = MagicMock(data={"address": ADDRESS}, options={}, disabled_by=None, title="Pump")
    return coord.GrundfosDataUpdateCoordinator(hass, entry)


async def test_frees_stale_connection_then_connects(hass) -> None:
    c = _coordinator(hass)
    ble = MagicMock(address=ADDRESS)
    device = MagicMock(
        connect=AsyncMock(return_value=True), get_data=MagicMock(return_value={"a": 1})
    )
    close = AsyncMock()
    with (
        patch.object(coord.bluetooth, "async_ble_device_from_address", return_value=None),
        patch.object(coord, "close_stale_connections_by_address", close),
        patch.object(
            coord.bluetooth,
            "async_process_advertisements",
            AsyncMock(return_value=MagicMock(device=ble)),
        ),
        patch.object(coord, "GrundfosDevice", return_value=device),
        patch.object(c, "_start_keep_alive"),
    ):
        c._device_info_read = True
        await c._ensure_connection()
    close.assert_awaited_once_with(ADDRESS)
    device.connect.assert_awaited_once()


async def test_still_not_visible_raises(hass) -> None:
    c = _coordinator(hass)
    with (
        patch.object(coord.bluetooth, "async_ble_device_from_address", return_value=None),
        patch.object(coord, "close_stale_connections_by_address", AsyncMock()),
        patch.object(
            coord.bluetooth, "async_process_advertisements", AsyncMock(side_effect=TimeoutError)
        ),
        pytest.raises(UpdateFailed),
    ):
        await c._ensure_connection()


async def test_failed_connect_frees_stale_link(hass) -> None:
    c = _coordinator(hass)
    device = MagicMock(connect=AsyncMock(return_value=False))
    close = AsyncMock()
    with (
        patch.object(coord.bluetooth, "async_ble_device_from_address", return_value=MagicMock()),
        patch.object(coord, "close_stale_connections_by_address", close),
        patch.object(coord, "GrundfosDevice", return_value=device),
        pytest.raises(UpdateFailed),
    ):
        await c._ensure_connection()
    close.assert_awaited_once_with(ADDRESS)


async def test_shutdown_frees_stale_link(hass) -> None:
    c = _coordinator(hass)
    c.device = MagicMock(disconnect=AsyncMock())
    close = AsyncMock()
    with patch.object(coord, "close_stale_connections_by_address", close):
        await c.async_shutdown()
    close.assert_awaited_once_with(ADDRESS)
