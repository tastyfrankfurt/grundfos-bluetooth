"""Config flow for Grundfos Bluetooth integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components import bluetooth
from homeassistant.const import CONF_ADDRESS, CONF_NAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult

from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_NAME,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    PENDING_DEVICES,
)
from .grundfos_device import GrundfosDevice

_LOGGER = logging.getLogger(__name__)

GRUNDFOS_SERVICE_UUID = "0000fe5d-0000-1000-8000-00805f9b34fb"
DISCOVERY_WAIT = 30  # seconds to wait for the pump to advertise during pairing


class GrundfosConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Grundfos Bluetooth."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovered_devices: dict[str, Any] = {}
        self._name: str = DEFAULT_NAME

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Get the options flow for this handler."""
        return OptionsFlowHandler()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            address = user_input[CONF_ADDRESS]

            # Set unique ID to prevent duplicate entries
            await self.async_set_unique_id(address)
            self._abort_if_unique_id_configured()
            self._name = user_input.get(CONF_NAME, DEFAULT_NAME)
            return await self.async_step_pair()

        # Scan for Grundfos devices
        discovered = await self._async_scan_for_devices()

        if not discovered and not user_input:
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema(
                    {
                        vol.Required(CONF_ADDRESS): str,
                        vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
                    }
                ),
                errors=errors,
            )

        # Show discovered devices
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADDRESS): vol.In(
                        {addr: _label(addr, info) for addr, info in discovered.items()}
                    ),
                    vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
                }
            ),
            errors=errors,
        )

    async def async_step_bluetooth(self, discovery_info: Any) -> FlowResult:
        """Handle a pump found by Home Assistant's Bluetooth discovery."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self._name = discovery_info.name or DEFAULT_NAME
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Confirm discovery."""
        if user_input is not None:
            self._name = user_input.get(CONF_NAME, DEFAULT_NAME)
            return await self.async_step_pair()

        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({vol.Optional(CONF_NAME, default=DEFAULT_NAME): str}),
        )

    async def async_step_pair(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Ask the user to press Connect on the pump, then bond and handshake.

        The SCALA1 only accepts a new Bluetooth bond while its Connect button
        LED is flashing. This is a one-time step: once bonded, the integration
        can reconnect at any time.
        """
        errors: dict[str, str] = {}
        address = self.unique_id

        if user_input is not None:
            ble_device = await self._async_wait_for_device(address)
            if ble_device is None:
                errors["base"] = "not_found"
            else:
                device = GrundfosDevice(ble_device)
                try:
                    connected = await device.connect(pair=True)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Unexpected error pairing with %s", address)
                    connected = False
                if not connected:
                    errors["base"] = {
                        "connect": "cannot_connect",
                        "handshake": "handshake_failed",
                    }.get(device.last_error or "", "pair_failed")
                    _LOGGER.warning("Pairing flow failed at step: %s", device.last_error)
                else:
                    try:
                        await device.read_device_info()
                    except Exception as ex:  # noqa: BLE001
                        _LOGGER.warning("Could not read device info: %s", ex)
                    self.hass.data.setdefault(DOMAIN, {}).setdefault(PENDING_DEVICES, {})[
                        address
                    ] = device
                    return self.async_create_entry(
                        title=self._name,
                        data={CONF_ADDRESS: address, CONF_NAME: self._name},
                    )

        return self.async_show_form(
            step_id="pair",
            description_placeholders={"address": address or ""},
            errors=errors,
        )

    async def _async_wait_for_device(self, address: str) -> Any:
        """Return the pump's BLEDevice, waiting a while for it to advertise.

        The pump stops advertising while another device (e.g. the Grundfos GO
        app) is connected, so it may only appear after the user closes the app
        or presses Connect.
        """
        if ble_device := bluetooth.async_ble_device_from_address(
            self.hass, address, connectable=True
        ):
            return ble_device
        _LOGGER.info("Waiting up to %ss for %s to advertise", DISCOVERY_WAIT, address)
        try:
            info = await bluetooth.async_process_advertisements(
                self.hass,
                lambda _info: True,
                {"address": address, "connectable": True},
                bluetooth.BluetoothScanningMode.ACTIVE,
                DISCOVERY_WAIT,
            )
        except TimeoutError:
            return None
        return info.device

    async def _async_scan_for_devices(self) -> dict[str, Any]:
        """List nearby Grundfos pumps, strongest signal first.

        A pump is recognised by the Grundfos GENIBus service (0xFE5D) or by
        its name. If none match, all connectable devices are listed so the
        user can still pick theirs by address.
        """
        pumps: dict[str, Any] = {}
        others: dict[str, Any] = {}
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=True):
            entry = {"name": info.name or "", "rssi": info.rssi}
            if _is_grundfos(info):
                pumps[info.address] = entry
            else:
                others[info.address] = entry
        found = pumps or others
        self._discovered_devices = dict(
            sorted(found.items(), key=lambda kv: kv[1]["rssi"] or -999, reverse=True)
        )
        _LOGGER.debug("Grundfos scan: %d pumps, %d other devices", len(pumps), len(others))
        return self._discovered_devices


def _is_grundfos(info: Any) -> bool:
    uuids = {u.lower() for u in (info.service_uuids or [])}
    if GRUNDFOS_SERVICE_UUID in uuids:
        return True
    name = (info.name or "").lower()
    return any(k in name for k in ("grundfos", "scala"))


def _label(address: str, info: dict[str, Any]) -> str:
    name = info["name"] if info["name"] and info["name"] != address else "Unnamed"
    return f"{name} ({address}, {info['rssi']} dBm)"


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options flow for Grundfos Bluetooth."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_SCAN_INTERVAL,
                        default=self.config_entry.options.get(
                            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=10, max=300)),
                }
            ),
        )
