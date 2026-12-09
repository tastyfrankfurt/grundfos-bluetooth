"""Config flow tests for the one-time pairing step."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.grundfos_bluetooth.const import DOMAIN, PENDING_DEVICES

ADDRESS = "FC:A8:9B:04:B0:75"
FLOW = "custom_components.grundfos_bluetooth.config_flow"


async def _start_pair(hass: HomeAssistant) -> dict:
    # The real bluetooth integration needs adapters and sockets, which CI lacks.
    # The flow only calls the patched helpers below, so mark it as loaded.
    hass.config.components.add("bluetooth")
    with patch(f"{FLOW}.bluetooth.async_discovered_service_info", return_value=[]):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert result["step_id"] == "user"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"address": ADDRESS, "name": "Garden pump"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pair"
    return result


async def test_pair_success(hass: HomeAssistant) -> None:
    result = await _start_pair(hass)
    device = MagicMock(connect=AsyncMock(return_value=True), read_device_info=AsyncMock())
    with (
        patch(f"{FLOW}.bluetooth.async_ble_device_from_address", return_value=MagicMock()),
        patch(f"{FLOW}.GrundfosDevice", return_value=device),
        patch("custom_components.grundfos_bluetooth.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"address": ADDRESS, "name": "Garden pump"}
    device.connect.assert_awaited_once_with(pair=True)
    assert hass.data[DOMAIN][PENDING_DEVICES][ADDRESS] is device


async def test_pair_refused_shows_error(hass: HomeAssistant) -> None:
    result = await _start_pair(hass)
    device = MagicMock(connect=AsyncMock(return_value=False))
    with (
        patch(f"{FLOW}.bluetooth.async_ble_device_from_address", return_value=MagicMock()),
        patch(f"{FLOW}.GrundfosDevice", return_value=device),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "pair_failed"}


async def test_pump_not_visible(hass: HomeAssistant) -> None:
    result = await _start_pair(hass)
    with patch(f"{FLOW}.bluetooth.async_ble_device_from_address", return_value=None):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "not_found"}
