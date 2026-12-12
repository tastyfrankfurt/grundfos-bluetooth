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


def _pairing_advert():
    return MagicMock(device=MagicMock(address=ADDRESS))


async def test_pair_success(hass: HomeAssistant) -> None:
    result = await _start_pair(hass)
    device = MagicMock(connect=AsyncMock(return_value=True), read_device_info=AsyncMock())
    with (
        patch(
            f"{FLOW}.bluetooth.async_process_advertisements",
            AsyncMock(return_value=_pairing_advert()),
        ),
        patch(f"{FLOW}.GrundfosDevice", return_value=device),
        patch("custom_components.grundfos_bluetooth.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"address": ADDRESS, "name": "Garden pump"}
    device.connect.assert_awaited_once_with(pair=True)
    assert hass.data[DOMAIN][PENDING_DEVICES][ADDRESS] is device


async def test_waits_for_pairing_flag_in_advert(hass: HomeAssistant) -> None:
    result = await _start_pair(hass)
    device = MagicMock(connect=AsyncMock(return_value=True), read_device_info=AsyncMock())
    wait = AsyncMock(return_value=_pairing_advert())
    with (
        patch(f"{FLOW}.bluetooth.async_process_advertisements", wait),
        patch(f"{FLOW}.GrundfosDevice", return_value=device),
        patch("custom_components.grundfos_bluetooth.async_setup_entry", return_value=True),
    ):
        await hass.config_entries.flow.async_configure(result["flow_id"], {})
    matcher = wait.await_args.args[1]
    uuid = "0000fe5d-0000-1000-8000-00805f9b34fb"
    idle = MagicMock(service_data={uuid: bytes.fromhex("0301003901001100b075")})
    pairing = MagicMock(service_data={uuid: bytes.fromhex("0301003901001110b075")})
    assert matcher(idle) is False
    assert matcher(pairing) is True


async def test_pair_refused_shows_error(hass: HomeAssistant) -> None:
    result = await _start_pair(hass)
    device = MagicMock(connect=AsyncMock(return_value=False), last_error="handshake")
    with (
        patch(
            f"{FLOW}.bluetooth.async_process_advertisements",
            AsyncMock(return_value=_pairing_advert()),
        ),
        patch(f"{FLOW}.GrundfosDevice", return_value=device),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "handshake_failed"}


async def test_already_bonded_connects_without_pairing_mode(hass: HomeAssistant) -> None:
    result = await _start_pair(hass)
    device = MagicMock(connect=AsyncMock(return_value=True), read_device_info=AsyncMock())
    with (
        patch(f"{FLOW}.bluetooth.async_process_advertisements", side_effect=TimeoutError),
        patch(f"{FLOW}.bluetooth.async_ble_device_from_address", return_value=MagicMock()),
        patch(f"{FLOW}.GrundfosDevice", return_value=device),
        patch("custom_components.grundfos_bluetooth.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    device.connect.assert_awaited_once_with(pair=False)


async def test_no_pairing_mode_and_not_bonded(hass: HomeAssistant) -> None:
    result = await _start_pair(hass)
    device = MagicMock(connect=AsyncMock(return_value=False), last_error="pair")
    with (
        patch(f"{FLOW}.bluetooth.async_process_advertisements", side_effect=TimeoutError),
        patch(f"{FLOW}.bluetooth.async_ble_device_from_address", return_value=MagicMock()),
        patch(f"{FLOW}.GrundfosDevice", return_value=device),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "no_pairing_mode"}


async def test_pump_not_visible(hass: HomeAssistant) -> None:
    result = await _start_pair(hass)
    with (
        patch(f"{FLOW}.bluetooth.async_ble_device_from_address", return_value=None),
        patch(
            f"{FLOW}.bluetooth.async_process_advertisements",
            side_effect=TimeoutError,
        ) as wait,
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "not_found"}
    assert wait.await_count == 2  # pairing-mode wait, then plain discovery wait


async def test_list_shows_only_pumps_with_labels(hass: HomeAssistant) -> None:
    hass.config.components.add("bluetooth")
    pump = MagicMock(
        address=ADDRESS,
        rssi=-60,
        service_uuids=["0000fe5d-0000-1000-8000-00805f9b34fb"],
    )
    pump.name = ADDRESS  # pumps may advertise no real name
    other = MagicMock(address="11:22:33:44:55:66", rssi=-40, service_uuids=[])
    other.name = "Phone"
    with patch(f"{FLOW}.bluetooth.async_discovered_service_info", return_value=[other, pump]):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
    options = result["data_schema"].schema
    address_field = next(k for k in options if k == "address")
    choices = options[address_field].container
    assert choices == {ADDRESS: f"Unnamed ({ADDRESS}, -60 dBm)"}
