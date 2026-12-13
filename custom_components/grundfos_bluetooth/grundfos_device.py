"""Grundfos Bluetooth device client."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from bleak import BleakClient, BleakError
from bleak.backends.device import BLEDevice
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    establish_connection,
)

from . import genibus

# Bluetooth replies from the pump can be slow: give a SET longer to be ACKed,
# and when the ACK is lost read the value back after these delays (seconds).
SET_TIMEOUT = 5.0
READ_BACK_DELAYS = (2.0, 5.0)

_LOGGER = logging.getLogger(__name__)

GENI_CHAR_UUID = "859cffd1-036e-432a-aa28-1a0085b87ba9"
GRUNDFOS_SERVICE_UUID = "0000fe5d-0000-1000-8000-00805f9b34fb"

# The pump's 0xFE5D advert service data looks like 03 01 00 39 01 00 11 XX b0 75.
# XX has bit 0x10 set only while the pump accepts a new bond: for under about
# 10 seconds after Connect is pressed on its panel. Outside that window the
# pump refuses pairing (AuthenticationFailed) or hangs up on unbonded links.
PAIRING_STATE_INDEX = 7
PAIRING_FLAG = 0x10


def in_pairing_mode(service_data: dict[str, bytes] | None) -> bool | None:
    """Return True while the advert says the pump accepts a new bond.

    Returns None when the advert has no Grundfos service data to judge by.
    """
    data = (service_data or {}).get(GRUNDFOS_SERVICE_UUID)
    if data is None or len(data) <= PAIRING_STATE_INDEX:
        return None
    return bool(data[PAIRING_STATE_INDEX] & PAIRING_FLAG)


# After a first-time Pair() the bond is normally already in place; this only
# covers BlueZ reporting it a little late. On reconnects the pump re-encrypts
# with the stored key straight away.
BOND_WAIT = 10
RECONNECT_BOND_WAIT = 5


class GrundfosDevice:
    """Represents a Grundfos Bluetooth device."""

    def __init__(self, ble_device: BLEDevice) -> None:
        """Initialize the device."""
        self.ble_device = ble_device
        self.client: BleakClient | None = None
        self._notification_callbacks: list[Callable[[bytes], None]] = []
        self._data: dict[str, Any] = {}
        self._lock = asyncio.Lock()
        self._response_queue: asyncio.Queue = asyncio.Queue()
        self._notification_count = 0
        self._assembler = genibus.FrameAssembler()
        # Bumped on every connect. A BleakClient that was never disconnected
        # (e.g. after a failed connect or a dropped write) keeps its BlueZ
        # watcher and still delivers notifications, so each stale client
        # would feed every packet into the assembler again. Only the handler
        # made for the current connection may feed it.
        self._generation = 0
        self._stale_warned = False
        self._dropped_clients: list[BleakClient] = []
        self.pump_address: int | None = None
        # Which step of connect() failed last: connect, pair, notify, handshake
        self.last_error: str | None = None

        # Grundfos custom service UUIDs (reversed from btsnoop)
        self.service_uuid_1 = "9d41001835d6f4adad60e7bd8dc491c0"
        self.service_uuid_2 = "9d41001935d6f4adad60e7bd8dc491c0"

        # Main communication characteristics (may be separate for notify/write)
        self.notify_char_uuid = None  # Characteristic UUID for notifications
        self.write_char_uuid = None  # Characteristic UUID for writing commands
        self._notify_char = None  # Actual characteristic object for notifications
        self._write_char = None  # Actual characteristic object for writing

    async def connect(self, pair: bool = False) -> bool:
        """Connect to the device.

        ``pair=True`` connects with BlueZ's Pair() (like ``bluetoothctl pair``)
        when there is no bond yet. Call it only while the pump's advert shows
        it is in pairing mode (see ``in_pairing_mode``); that window lasts
        under about 10 seconds. Once bonded, later connections need no button
        press (BlueZ re-encrypts the link with the stored key).
        """
        self.last_error = "connect"
        # Drop any earlier client first so it cannot keep delivering
        # notifications next to the new one.
        await self._release_client()
        self._generation += 1
        self._stale_warned = False
        self._assembler.reset()
        handler = self._make_notification_handler(self._generation)
        try:
            _LOGGER.info(
                "Attempting to connect to %s (name: %s)",
                self.ble_device.address,
                self.ble_device.name,
            )
            self.client = await establish_connection(
                BleakClientWithServiceCache,
                self.ble_device,
                self.ble_device.address,
                disconnected_callback=self._disconnected_callback,
                # Fewer attempts when pairing: the pump's window is short.
                max_attempts=2 if pair else 3,
                pair=pair,
                use_services_cache=False,  # Disable cache to avoid stale characteristic issues
                ble_device_callback=lambda: self.ble_device,
            )

            _LOGGER.info("Successfully established connection to %s", self.ble_device.address)

            # Services are automatically loaded by BleakClientWithServiceCache
            # and accessible via self.client.services property
            _LOGGER.debug("GATT services are available via client.services property")

            # Any GATT write before the link is encrypted makes the pump hang
            # up, so make sure BlueZ reports the bond first. With pair=True
            # Pair() has normally done this already.
            self.last_error = "pair"
            bonded = await self._wait_for_bond(BOND_WAIT if pair else RECONNECT_BOND_WAIT)
            if bonded is False:
                _LOGGER.error(
                    "Pump %s did not bond within %ss. Press Connect on the pump so "
                    "the blue LED flashes, then try again",
                    self.ble_device.address,
                    BOND_WAIT if pair else RECONNECT_BOND_WAIT,
                )
                await self.disconnect()
                return False

            # Small delay to let services stabilize
            await asyncio.sleep(0.1)

            # Discover characteristics
            await self._discover_characteristics()

            self.last_error = "notify"
            # Start listening for notifications
            if self._notify_char:
                try:
                    # Store local reference to client to avoid race condition
                    client = self.client
                    if not client or not client.is_connected:
                        _LOGGER.error("Client disconnected before starting notifications")
                        return False

                    # Verify the characteristic is still valid in current services
                    char_found = False
                    for service in client.services:
                        for char in service.characteristics:
                            if char.uuid == self._notify_char.uuid:
                                char_found = True
                                _LOGGER.debug(
                                    "Verified characteristic %s exists in service %s",
                                    char.uuid,
                                    service.uuid,
                                )
                                break
                        if char_found:
                            break

                    if not char_found:
                        _LOGGER.error(
                            "Characteristic %s not found in current services! "
                            "Available characteristics: %s",
                            self._notify_char.uuid,
                            [char.uuid for s in client.services for char in s.characteristics],
                        )
                        raise BleakError(
                            f"Characteristic {self._notify_char.uuid} not found in services"
                        )

                    _LOGGER.debug("Starting notifications on %s", self._notify_char.uuid)
                    await client.start_notify(self._notify_char, handler)
                    _LOGGER.info("✅ Started notifications on %s", self._notify_char.uuid)

                    # The app enables notifications on every characteristic of
                    # the Grundfos service, one at a time. Mirror that.
                    for service in client.services:
                        if self._notify_char not in service.characteristics:
                            continue
                        for char in service.characteristics:
                            if char is self._notify_char or "notify" not in char.properties:
                                continue
                            try:
                                await client.start_notify(char, self._ignore_notification)
                                _LOGGER.debug("Also enabled notifications on %s", char.uuid)
                            except BleakError as ex:
                                _LOGGER.debug("Could not enable %s: %s", char.uuid, ex)

                except BleakError as ex:
                    _LOGGER.error(
                        "Failed to start notifications on %s: %s",
                        self._notify_char.uuid if self._notify_char else "None",
                        ex,
                    )
                    raise
            else:
                _LOGGER.warning("No notify characteristic found - notifications disabled")
                return False

            # GENIBus connect request, needed after every connect.
            self.last_error = "handshake"
            if not await self.handshake():
                await self.disconnect()
                return False
            self.last_error = None

            _LOGGER.info("Connection to %s fully established and ready", self.ble_device.address)
            return True
        except (BleakError, asyncio.TimeoutError) as ex:
            _LOGGER.error(
                "Failed to connect to device %s: %s", self.ble_device.address, ex, exc_info=True
            )
            await self._release_client()
            return False

    async def _release_client(self) -> None:
        """Disconnect and forget the current BleakClient, if any.

        Disconnecting is what removes bleak's BlueZ watcher for the client;
        just dropping the reference leaves it delivering notifications.
        """
        clients = [*self._dropped_clients, self.client]
        self._dropped_clients = []
        self.client = None
        self._generation += 1  # Silence the old handler straight away
        for client in clients:
            if client is None:
                continue
            try:
                await client.disconnect()
            except Exception as ex:  # noqa: BLE001 - best effort cleanup
                _LOGGER.debug("Error releasing old BLE client: %s", ex)

    def _ignore_notification(self, sender, data: bytearray) -> None:
        _LOGGER.debug("Notification on secondary characteristic %s: %s", sender, bytes(data).hex())

    def _bluez_device_path(self) -> str | None:
        """D-Bus path of the device when the local BlueZ backend is in use."""
        backend = getattr(self.client, "_backend", None)
        return getattr(backend, "_device_path", None) or getattr(self.client, "_device_path", None)

    async def _wait_for_bond(self, timeout: float) -> bool | None:
        """Wait until BlueZ reports the link as paired.

        Returns True when bonded, False on timeout, and None when the bond
        state can't be read (e.g. not the BlueZ backend), after a short pause.
        """
        path = self._bluez_device_path()
        if path is None:
            _LOGGER.debug("Bond state not readable on this backend; waiting %ss", 2)
            await asyncio.sleep(2)
            return None
        try:
            from bleak.backends.bluezdbus.manager import get_global_bluez_manager

            manager = await get_global_bluez_manager()
        except Exception as ex:  # noqa: BLE001
            _LOGGER.debug("BlueZ manager unavailable (%s); waiting 2s", ex)
            await asyncio.sleep(2)
            return None

        if manager.is_paired(path):
            _LOGGER.debug("%s already bonded", self.ble_device.address)
            # Give BlueZ a moment to re-encrypt with the stored key.
            await asyncio.sleep(0.5)
            return True

        _LOGGER.info(
            "Waiting up to %ss for %s to request pairing", timeout, self.ble_device.address
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if not self.client or not self.client.is_connected:
                _LOGGER.warning("Pump dropped the connection while waiting to bond")
                return False
            if manager.is_paired(path):
                _LOGGER.info("Bonded with %s", self.ble_device.address)
                await asyncio.sleep(0.5)
                return True
            await asyncio.sleep(0.25)
        return False

    def _disconnected_callback(self, client: BleakClient) -> None:
        """Handle disconnection."""
        _LOGGER.warning("Device %s disconnected", self.ble_device.address)
        self.client = None

    async def _discover_characteristics(self) -> None:
        """Discover device characteristics."""
        if not self.client or not self.client.is_connected:
            _LOGGER.error("Cannot discover characteristics - client not connected")
            return

        # Store local reference to avoid race condition with disconnect callback
        client = self.client
        if not client:
            _LOGGER.error("Client became None during characteristic discovery")
            return

        _LOGGER.info("Discovering characteristics for device %s", self.ble_device.address)

        notify_candidates = []
        write_candidates = []
        combined_candidates = []

        # Scan all services and characteristics
        for service in client.services:
            _LOGGER.info("Service: %s (UUID: %s)", service.description, service.uuid)

            for char in service.characteristics:
                props_str = ", ".join(char.properties)
                _LOGGER.info(
                    "  Characteristic: %s (UUID: %s) - Properties: [%s]",
                    char.description,
                    char.uuid,
                    props_str,
                )

                # Check for combined notify+write characteristic (ideal)
                if "notify" in char.properties and "write" in char.properties:
                    combined_candidates.append(char)
                    _LOGGER.info("    → Found COMBINED notify+write characteristic")

                # Track notify-capable characteristics
                if "notify" in char.properties:
                    notify_candidates.append(char)
                    _LOGGER.debug("    → Can receive notifications")

                # Track write-capable characteristics (write or write-without-response)
                if "write" in char.properties or "write-without-response" in char.properties:
                    write_candidates.append(char)
                    _LOGGER.debug("    → Can write commands")

        # Prefer vendor (non Bluetooth SIG) characteristics: the GENIBus channel
        # is a custom write+notify characteristic (handle 0x0016 in captures).
        def _is_vendor(char) -> bool:
            return not char.uuid.lower().endswith("-0000-1000-8000-00805f9b34fb")

        # Known GENIBus characteristic (service 0xFE5D, handle 0x0016) first.
        combined_candidates.sort(
            key=lambda c: (c.uuid.lower() != GENI_CHAR_UUID, not _is_vendor(c))
        )

        # Prioritize combined characteristic, then separate characteristics
        if combined_candidates:
            # Use the same characteristic for both notify and write
            self._notify_char = combined_candidates[0]
            self._write_char = combined_candidates[0]
            self.notify_char_uuid = combined_candidates[0].uuid
            self.write_char_uuid = combined_candidates[0].uuid
            _LOGGER.info(
                "Using combined characteristic for notify+write: %s",
                combined_candidates[0].uuid,
            )
        else:
            # Use separate characteristics
            if notify_candidates:
                self._notify_char = notify_candidates[0]
                self.notify_char_uuid = notify_candidates[0].uuid
                _LOGGER.info("Using notify characteristic: %s", self.notify_char_uuid)
            else:
                _LOGGER.warning("No notify characteristic found!")

            if write_candidates:
                self._write_char = write_candidates[0]
                self.write_char_uuid = write_candidates[0].uuid
                _LOGGER.info("Using write characteristic: %s", self.write_char_uuid)
            else:
                _LOGGER.warning("No write characteristic found!")

        # Summary
        if self.notify_char_uuid and self.write_char_uuid:
            _LOGGER.info("Characteristic discovery successful")
        else:
            _LOGGER.error(
                "Characteristic discovery incomplete - notify: %s, write: %s",
                self.notify_char_uuid,
                self.write_char_uuid,
            )

    def _make_notification_handler(self, generation: int) -> Callable[[Any, bytearray], None]:
        """Notification handler that only works while ``generation`` is current."""

        def handler(sender, data: bytearray) -> None:
            if generation != self._generation:
                if not self._stale_warned:
                    self._stale_warned = True
                    _LOGGER.warning(
                        "Ignoring notifications from an old Bluetooth connection to %s",
                        self.ble_device.address,
                    )
                return
            self._notification_handler(sender, data)

        return handler

    def _notification_handler(self, sender, data: bytearray) -> None:
        """Handle notifications from the device.

        Notifications are joined into whole GENIBus frames, CRC-checked and
        put on the response queue as ``genibus.Frame`` objects.
        """
        self._notification_count += 1
        _LOGGER.debug(
            "Notification #%d from %s (%d bytes): %s",
            self._notification_count,
            sender,
            len(data),
            bytes(data).hex(),
        )

        frames = self._assembler.feed(bytes(data))
        for junk in self._assembler.discarded:
            _LOGGER.debug("Skipped bytes that are not part of a good frame: %s", junk.hex())
        for raw in frames:
            try:
                frame = genibus.parse_frame(raw)
            except ValueError as ex:  # The assembler already checked the CRC
                _LOGGER.warning("Dropping bad GENIBus frame %s: %s", raw.hex(), ex)
                continue

            _LOGGER.debug("GENIBus frame from 0x%02x: %s", frame.src, frame.apdus)
            try:
                self._response_queue.put_nowait(frame)
            except asyncio.QueueFull:
                _LOGGER.warning("Response queue is full, dropping frame")

            for callback in self._notification_callbacks:
                try:
                    callback(raw)
                except Exception:  # noqa: BLE001 - never let a callback kill BLE
                    _LOGGER.exception("Notification callback failed")

    async def request(self, command: bytes, timeout: float = 2.0) -> genibus.Frame | None:
        """Send a GENIBus request and return the matching reply frame."""
        return await self.send_command(command, wait_for_response=True, timeout=timeout)

    async def handshake(self) -> bool:
        """Send the GENIBus connect request and learn the pump's address.

        This is the step the Grundfos GO app performs right after enabling
        notifications. Without it the pump ignores (or drops) other commands.
        """
        self._assembler.reset()
        reply = await self.request(genibus.connect_request(), timeout=3.0)
        if reply is None or not reply.is_reply:
            _LOGGER.error(
                "Pump %s did not answer the GENIBus connect request. If it was "
                "never paired with this Home Assistant, re-add the integration "
                "and press Connect on the pump when asked",
                self.ble_device.address,
            )
            return False

        self.pump_address = reply.src
        unit = reply.apdus[0].data if reply.apdus else b""
        self._data["unit_info"] = unit.hex()
        _LOGGER.info(
            "GENIBus handshake OK with %s: pump address 0x%02x, unit info %s",
            self.ble_device.address,
            self.pump_address,
            unit.hex(),
        )
        return True

    async def keep_alive(self) -> bool:
        """Send the app's periodic INFO request; return True if the pump answered."""
        if self.pump_address is None:
            return False
        reply = await self.request(genibus.keep_alive(self.pump_address))
        return reply is not None

    async def read_genibus_strings(self) -> dict[str, str]:
        """Read model, serial and firmware strings over GENIBus (class 7)."""
        if self.pump_address is None:
            raise RuntimeError("Handshake has not been done")
        result: dict[str, str] = {}
        for ascii_id, key in genibus.ASCII_IDS.items():
            reply = await self.request(genibus.read_ascii(self.pump_address, ascii_id))
            if reply is None or not reply.apdus:
                _LOGGER.debug("No reply for ASCII id 0x%02x (%s)", ascii_id, key)
                continue
            apdu = reply.apdus[0]
            if apdu.klass != genibus.CLASS_ASCII or apdu.op != 0:
                _LOGGER.debug("Unexpected reply for %s: %s", key, apdu)
                continue
            value = genibus.decode_ascii(apdu.data)
            if value:
                result[key] = value
            await asyncio.sleep(0.05)
        self._data.update(result)
        _LOGGER.info("Read over GENIBus: %s", result)
        return result

    async def send_command(
        self, command: bytes, wait_for_response: bool = False, timeout: float = 2.0
    ) -> genibus.Frame | None:
        """Send a command to the device.

        Args:
            command: The command bytes to send
            wait_for_response: If True, wait for and return a notification response
            timeout: How long to wait for a response in seconds

        Returns:
            The response bytes if wait_for_response=True, otherwise None
        """
        # Store local reference to avoid race condition with disconnect callback
        client = self.client

        # Check client connection
        if not client:
            _LOGGER.error("Cannot send command: BLE client not initialized")
            raise RuntimeError("BLE client not initialized")

        if not client.is_connected:
            _LOGGER.error("Cannot send command: Device not connected to BLE")
            raise RuntimeError("Device not connected to BLE")

        # Check if write characteristic was discovered
        if not self._write_char:
            _LOGGER.error("Cannot send command: Write characteristic not found")
            raise RuntimeError(
                "Write characteristic not found - characteristic discovery may have failed"
            )

        async with self._lock:
            try:
                # Clear response queue before sending
                if wait_for_response:
                    while not self._response_queue.empty():
                        try:
                            self._response_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break

                _LOGGER.debug("📤 Sending command to %s: %s", self._write_char.uuid, command.hex())
                # Use the characteristic object directly
                await client.write_gatt_char(self._write_char, command, response=False)
                _LOGGER.debug("✅ Command sent successfully")

                # Wait for response if requested. Only accept a reply that
                # answers this request's class: a late reply to an earlier
                # request (e.g. a keep-alive) must not be taken as the answer.
                if wait_for_response:
                    want = genibus.request_class(command)
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + timeout
                    while True:
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            _LOGGER.warning(
                                "⏱️ Timeout waiting for response to command %s", command.hex()
                            )
                            return None
                        try:
                            response = await asyncio.wait_for(
                                self._response_queue.get(), timeout=remaining
                            )
                        except asyncio.TimeoutError:
                            continue
                        if want is None or any(a.klass == want for a in response.apdus):
                            _LOGGER.debug("✅ Got response: %s", response)
                            return response
                        _LOGGER.debug("Skipping unrelated reply %s", response)

                return None

            except BleakError as ex:
                _LOGGER.error("Failed to send command via BLE: %s", ex, exc_info=True)
                # Mark as disconnected. Keep the client so the next connect()
                # can disconnect it; otherwise its notifications keep coming.
                self._dropped_clients.append(client)
                self.client = None
                raise RuntimeError(f"BLE write failed: {ex}") from ex

    async def read_device_info(self) -> dict[str, Any]:
        """Read device information (model, serial, firmware)."""
        _LOGGER.info("📖 Reading device info from %s", self.ble_device.address)

        try:
            # Read standard Device Information Service characteristics
            # These are safe to read and won't cause disconnection
            device_info_chars = {
                "00002a29-0000-1000-8000-00805f9b34fb": "manufacturer",
                "00002a24-0000-1000-8000-00805f9b34fb": "model",
                "00002a26-0000-1000-8000-00805f9b34fb": "firmware",
                "00002a27-0000-1000-8000-00805f9b34fb": "hardware_version",
                "00002a28-0000-1000-8000-00805f9b34fb": "software_version",
                "00002a00-0000-1000-8000-00805f9b34fb": "device_name",  # Standard Device Name
            }

            if self.pump_address is not None:
                try:
                    await self.read_genibus_strings()
                except Exception as ex:  # noqa: BLE001
                    _LOGGER.warning("GENIBus string read failed: %s", ex)

            _LOGGER.info("Reading standard Device Information Service characteristics")

            # Store local reference to avoid race condition with disconnect callback
            client = self.client
            if not client or not client.is_connected:
                _LOGGER.warning("Client disconnected before reading device info")
                return self._data

            for char_uuid, data_key in device_info_chars.items():
                try:
                    # Find the characteristic in services
                    char_found = False
                    for service in client.services:
                        for char in service.characteristics:
                            if char.uuid == char_uuid:
                                char_found = True
                                _LOGGER.debug("Reading %s characteristic: %s", data_key, char_uuid)

                                # Read the characteristic value
                                value = await client.read_gatt_char(char)

                                # Decode as UTF-8 string (standard for device info characteristics)
                                decoded_value = value.decode("utf-8", errors="ignore").strip()

                                if decoded_value:
                                    self._data[data_key] = decoded_value
                                    _LOGGER.info("✅ Read %s: '%s'", data_key, decoded_value)
                                else:
                                    _LOGGER.debug("Empty value for %s", data_key)

                                break
                        if char_found:
                            break

                    if not char_found:
                        _LOGGER.debug("Characteristic %s not found (optional)", char_uuid)

                except Exception as ex:
                    _LOGGER.warning("Error reading %s: %s", data_key, ex)
                    # Continue with other characteristics even if one fails
                    continue

            # Fall back to hardware_version as serial_number if GENIBus gave none
            if "hardware_version" in self._data and "serial_number" not in self._data:
                self._data["serial_number"] = self._data["hardware_version"]
                _LOGGER.info(
                    "Using hardware_version as serial_number: '%s'", self._data["serial_number"]
                )

            _LOGGER.info("Device info read complete (GATT characteristics). Data: %s", self._data)
            return self._data

        except Exception as ex:
            _LOGGER.error("Failed to read device info: %s", ex, exc_info=True)
            raise RuntimeError(f"Failed to read device info: {ex}") from ex

    async def read_pump_status(self) -> dict[str, Any]:
        """Read enabled / demand / motor running status over GENIBus."""
        if self.pump_address is None:
            return self._data
        reply = await self.request(genibus.status_request(self.pump_address))
        status = genibus.parse_status(reply) if reply else None
        if status is None:
            _LOGGER.warning("No usable status reply from the pump: %s", reply)
            return self._data
        _LOGGER.debug("Pump status S1/S2: %s -> %s", status.raw, status)
        self._data.update(
            enabled=status.enabled,
            demand=status.demand,
            running=status.running,
            running_down=status.running_down,
            status_raw=status.raw,
        )
        return self._data

    async def read_usage(self) -> dict[str, Any]:
        """Read starts and running time (lifetime and today) over GENIBus."""
        if self.pump_address is None:
            return self._data
        reply = await self.request(
            genibus.data_object_request(self.pump_address, genibus.COUNTERS_OBJECT)
        )
        counters = genibus.parse_counters(reply) if reply else None
        if counters is None:
            _LOGGER.debug("No usable counters reply from the pump: %s", reply)
        else:
            self._data.update(
                total_starts=counters.total_starts,
                total_running_hours=round(counters.total_running_seconds / 3600, 2),
                powered_on_hours=round(counters.powered_on_seconds / 3600, 1),
                counters_raw=counters.raw,
            )
        reply = await self.request(
            genibus.data_object_request(self.pump_address, genibus.DAILY_OBJECT)
        )
        daily = genibus.parse_daily(reply) if reply else None
        if daily is None:
            _LOGGER.debug("No usable daily history reply from the pump: %s", reply)
        else:
            self._data.update(
                starts_today=daily.starts_today,
                running_minutes_today=round(daily.running_seconds_today / 60, 1),
                starts_yesterday=daily.starts_yesterday,
                running_minutes_yesterday=(
                    None
                    if daily.running_seconds_yesterday is None
                    else round(daily.running_seconds_yesterday / 60, 1)
                ),
                pump_day_start=daily.day_start,
            )
        return self._data

    async def read_max_runtime(self) -> dict[str, Any]:
        """Read the pump's maximum runtime protection setting."""
        if self.pump_address is None:
            return self._data
        reply = await self.request(
            genibus.data_object_request(self.pump_address, genibus.MAX_RUNTIME_OBJECT)
        )
        setting = genibus.parse_max_runtime(reply) if reply else None
        if setting is None:
            _LOGGER.debug("No usable maximum runtime reply from the pump: %s", reply)
            return self._data
        self._data.update(
            max_runtime_enabled=setting.enabled,
            max_runtime_minutes=round(setting.seconds / 60, 1),
        )
        return self._data

    async def set_max_runtime(
        self, enabled: bool | None = None, minutes: float | None = None
    ) -> bool:
        """Change the maximum runtime setting; unchanged parts keep the pump's value.

        Bluetooth answers can be slow, so an ACK is taken as success and the
        stored value is updated straight away (callers re-read it later to
        confirm). If the ACK is lost, the value is read back after a delay to
        see whether the change took anyway.
        """
        if self.pump_address is None:
            raise RuntimeError("Handshake has not been done")
        if enabled is None or minutes is None:
            await self.read_max_runtime()
            if "max_runtime_minutes" not in self._data:
                return False
        if enabled is None:
            enabled = self._data["max_runtime_enabled"]
        if minutes is None:
            minutes = self._data["max_runtime_minutes"]
        seconds = round(minutes * 60)
        reply = await self.request(
            genibus.set_max_runtime(self.pump_address, enabled, seconds), timeout=SET_TIMEOUT
        )
        if reply is not None and genibus.is_data_object_ack(reply):
            self._data.update(
                max_runtime_enabled=enabled, max_runtime_minutes=round(seconds / 60, 1)
            )
            return True
        _LOGGER.warning("No ACK for the maximum runtime change (%s); checking the pump", reply)
        for delay in READ_BACK_DELAYS:
            await asyncio.sleep(delay)
            await self.read_max_runtime()
            if (
                self._data.get("max_runtime_enabled") == enabled
                and round(self._data.get("max_runtime_minutes", -1) * 60) == seconds
            ):
                return True
        return False

    async def read_alarms(self) -> dict[str, Any]:
        """Read the active alarm and warning codes."""
        if self.pump_address is None:
            return self._data
        for key, obj in (
            ("alarm_codes", genibus.ALARMS_OBJECT),
            ("warning_codes", genibus.WARNINGS_OBJECT),
        ):
            reply = await self.request(genibus.data_object_request(self.pump_address, obj))
            codes = genibus.parse_alarm_codes(reply) if reply else None
            if codes is None:
                _LOGGER.debug("No usable %s reply from the pump: %s", key, reply)
                continue
            self._data[key] = codes
        return self._data

    async def reset_alarm(self) -> bool | None:
        """Send the GENIBus alarm reset.

        True if ACKed, False if the pump rejected it, None if no reply came
        in time (Bluetooth can be slow; re-read the alarms to see if it took).
        """
        if self.pump_address is None:
            raise RuntimeError("Handshake has not been done")
        reply = await self.request(
            genibus.command(self.pump_address, genibus.CMD_RESET_ALARM), timeout=SET_TIMEOUT
        )
        if reply is None:
            _LOGGER.warning("No reply to the alarm reset")
            return None
        if genibus.is_ack(reply, genibus.CLASS_COMMAND):
            return True
        _LOGGER.warning("Pump rejected the alarm reset: %s", reply)
        return False

    async def set_enabled(self, enabled: bool) -> bool:
        """Enable (START) or disable (STOP) the pump. Returns True if ACKed."""
        if self.pump_address is None:
            raise RuntimeError("Handshake has not been done")
        cmd = genibus.CMD_START if enabled else genibus.CMD_STOP
        reply = await self.request(genibus.command(self.pump_address, cmd))
        ok = reply is not None and genibus.is_ack(reply, genibus.CLASS_COMMAND)
        if not ok:
            _LOGGER.warning("Pump did not ACK %s: %s", "START" if enabled else "STOP", reply)
        return ok

    def register_notification_callback(self, callback: Callable[[bytes], None]) -> None:
        """Register a callback for notifications."""
        self._notification_callbacks.append(callback)

    async def disconnect(self) -> None:
        """Disconnect from the device."""
        # Store local reference to avoid race condition
        client = self.client

        if client and client.is_connected:
            try:
                # Stop notifications if they were started
                if self._notify_char:
                    try:
                        await client.stop_notify(self._notify_char)
                        _LOGGER.debug("Stopped notifications on %s", self._notify_char.uuid)
                    except Exception as ex:
                        _LOGGER.warning("Error stopping notifications: %s", ex)

                await client.disconnect()
                _LOGGER.info("✅ Gracefully disconnected from device %s", self.ble_device.address)
            except BleakError as ex:
                _LOGGER.error("Error disconnecting from device: %s", ex)
            finally:
                # Always clear client reference after disconnect attempt
                self.client = None

    @property
    def is_connected(self) -> bool:
        """Return if device is connected."""
        return self.client is not None and self.client.is_connected

    @property
    def address(self) -> str:
        """Return device address."""
        return self.ble_device.address

    @property
    def name(self) -> str:
        """Return device name."""
        return self.ble_device.name or "Unknown"

    def get_data(self) -> dict[str, Any]:
        """Get current device data."""
        return self._data.copy()
