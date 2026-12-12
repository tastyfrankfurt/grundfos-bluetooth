#!/usr/bin/env python3
"""Bluetooth-to-MQTT bridge for Grundfos SCALA pumps.

Runs on a small Linux box (e.g. a Raspberry Pi Zero W) placed near the pump.
It keeps one Bluetooth connection to the pump open and publishes the pump to
Home Assistant over MQTT, using MQTT discovery so the entities appear on
their own.

    grundfos_bridge.py pair   # once, while the pump's Connect LED flashes
    grundfos_bridge.py run    # normal service (what systemd starts)

The GENIBus framing is shared with the Home Assistant integration: this file
loads ``custom_components/grundfos_bluetooth/genibus.py`` from the same
checkout rather than keeping its own copy.
"""

import argparse
import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

__version__ = "0.2.1"

_LOGGER = logging.getLogger("grundfos_bridge")

GENI_SERVICE_UUID = "0000fe5d-0000-1000-8000-00805f9b34fb"
GENI_CHAR_UUID = "859cffd1-036e-432a-aa28-1a0085b87ba9"

PAIR_WAIT = 30  # seconds to wait for a first-time bond (Connect LED flashing)
RECONNECT_BOND_WAIT = 8  # seconds to wait for re-encryption on a known pump
SET_TIMEOUT = 5.0  # pump replies can be slow; wait longer for a SET to be ACKed
CONFIRM_DELAY = 5.0  # read a changed value back this long after the write
# Maximum runtime limit offered in Home Assistant (minutes). The pump's own range
# is not known; the Grundfos GO app was seen using 19, 20 and 45 min.
MAX_RUNTIME_MIN_MINUTES = 1
MAX_RUNTIME_MAX_MINUTES = 240


# --- Shared protocol code ---------------------------------------------------


def load_genibus():
    """Import genibus.py from the integration without importing Home Assistant."""
    default = (
        Path(__file__).resolve().parent.parent
        / "custom_components"
        / "grundfos_bluetooth"
        / "genibus.py"
    )
    path = Path(os.environ.get("GENIBUS_PATH", default))
    spec = importlib.util.spec_from_file_location("genibus", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"Can't load the GENIBus module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["genibus"] = module  # dataclasses need the module registered
    spec.loader.exec_module(module)
    return module


genibus = load_genibus()


# --- Configuration ----------------------------------------------------------


def env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


class Config:
    def __init__(self) -> None:
        mac = env("PUMP_MAC")
        if not mac:
            raise SystemExit("Set PUMP_MAC (the pump's Bluetooth address) in the config file")
        self.mac = mac.upper()
        self.node_id = "grundfos_" + self.mac.replace(":", "").lower()
        self.name = env("PUMP_NAME", "Grundfos pump")
        self.adapter = env("BT_ADAPTER", "hci0")
        self.mqtt_host = env("MQTT_HOST", "homeassistant.local")
        self.mqtt_port = int(env("MQTT_PORT", "1883"))
        self.mqtt_user = env("MQTT_USER")
        self.mqtt_password = env("MQTT_PASSWORD")
        self.base_topic = env("MQTT_BASE_TOPIC", "grundfos").rstrip("/") + "/" + self.node_id
        self.discovery_prefix = env("DISCOVERY_PREFIX", "homeassistant").rstrip("/")
        self.poll_interval = float(env("POLL_INTERVAL", "3"))
        self.stats_interval = float(env("STATS_INTERVAL", "60"))
        self.alarm_interval = float(env("ALARM_INTERVAL", "15"))


# --- BlueZ helpers (D-Bus) ---------------------------------------------------


def device_path(adapter: str, mac: str) -> str:
    return f"/org/bluez/{adapter}/dev_{mac.replace(':', '_')}"


async def system_bus():
    from dbus_fast import BusType
    from dbus_fast.aio import MessageBus

    return await MessageBus(bus_type=BusType.SYSTEM).connect()


async def get_device_props(bus, path: str) -> dict[str, Any] | None:
    """Return org.bluez.Device1 properties, or None if BlueZ doesn't know the device."""
    from dbus_fast import Message, MessageType

    reply = await bus.call(
        Message(
            destination="org.bluez",
            path=path,
            interface="org.freedesktop.DBus.Properties",
            member="GetAll",
            signature="s",
            body=["org.bluez.Device1"],
        )
    )
    if reply.message_type == MessageType.ERROR:
        return None
    return {k: v.value for k, v in reply.body[0].items()}


async def set_prop(bus, path: str, interface: str, name: str, signature: str, value) -> None:
    from dbus_fast import Message, MessageType, Variant

    reply = await bus.call(
        Message(
            destination="org.bluez",
            path=path,
            interface="org.freedesktop.DBus.Properties",
            member="Set",
            signature="ssv",
            body=[interface, name, Variant(signature, value)],
        )
    )
    if reply.message_type == MessageType.ERROR:
        _LOGGER.warning("Could not set %s.%s: %s", interface, name, reply.body)


async def is_paired(bus, path: str) -> bool:
    props = await get_device_props(bus, path)
    return bool(props and props.get("Paired"))


async def register_agent(bus):
    """Register a NoInputNoOutput agent that accepts Just Works pairing.

    The SCALA1 asks for LE Legacy "Just Works" pairing. BlueZ normally pairs
    that without asking, but some versions want an agent to confirm it.
    """
    from dbus_fast import Message
    from dbus_fast.service import ServiceInterface, method

    class Agent(ServiceInterface):
        def __init__(self) -> None:
            super().__init__("org.bluez.Agent1")

        @method()
        def Release(self):  # noqa: N802
            pass

        @method()
        def RequestConfirmation(self, device: "o", passkey: "u"):  # noqa: F821, N802
            _LOGGER.info("Accepting pairing confirmation for %s", device)

        @method()
        def RequestAuthorization(self, device: "o"):  # noqa: F821, N802
            _LOGGER.info("Accepting pairing authorisation for %s", device)

        @method()
        def AuthorizeService(self, device: "o", uuid: "s"):  # noqa: F821, N802
            pass

        @method()
        def RequestPasskey(self, device: "o") -> "u":  # noqa: F821, N802
            return 0

        @method()
        def RequestPinCode(self, device: "o") -> "s":  # noqa: F821, N802
            return "0000"

        @method()
        def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):  # noqa: F821, N802
            pass

        @method()
        def DisplayPinCode(self, device: "o", pincode: "s"):  # noqa: F821, N802
            pass

        @method()
        def Cancel(self):  # noqa: N802
            _LOGGER.info("Pairing cancelled by BlueZ")

    agent_path = "/grundfos/agent"
    bus.export(agent_path, Agent())
    for member, sig, body in (
        ("RegisterAgent", "os", [agent_path, "NoInputNoOutput"]),
        ("RequestDefaultAgent", "o", [agent_path]),
    ):
        reply = await bus.call(
            Message(
                destination="org.bluez",
                path="/org/bluez",
                interface="org.bluez.AgentManager1",
                member=member,
                signature=sig,
                body=body,
            )
        )
        _LOGGER.debug("%s: %s %s", member, reply.message_type, reply.body)


# --- Pump connection --------------------------------------------------------


class Pump:
    """One Bluetooth connection to the pump, speaking GENIBus."""

    def __init__(self, cfg: Config, bus) -> None:
        self.cfg = cfg
        self.bus = bus
        self.path = device_path(cfg.adapter, cfg.mac)
        self.client = None
        self.address: int | None = None
        self.disconnected = asyncio.Event()
        self._char = None
        self._assembler = genibus.FrameAssembler()
        self._replies: asyncio.Queue = asyncio.Queue()
        self._lock = asyncio.Lock()

    async def connect(self, bond_wait: float) -> None:
        from bleak import BleakClient, BleakScanner

        _LOGGER.info("Looking for pump %s", self.cfg.mac)
        device = await BleakScanner.find_device_by_address(
            self.cfg.mac, timeout=20, adapter=self.cfg.adapter
        )
        if device is None:
            raise ConnectionError("pump not found; is it powered and in range?")

        self.disconnected.clear()
        self.client = BleakClient(
            device,
            disconnected_callback=lambda _c: self.disconnected.set(),
            adapter=self.cfg.adapter,
        )
        await self.client.connect(timeout=20)
        _LOGGER.info("Connected to %s", self.cfg.mac)

        # Like the Grundfos GO app: never start pairing ourselves. The pump
        # sends a Security Request; BlueZ bonds (first time, only while the
        # Connect LED flashes) or re-encrypts with the stored key. Writing
        # before the link is encrypted makes the pump hang up.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + bond_wait
        while not await is_paired(self.bus, self.path):
            if not self.client.is_connected:
                raise ConnectionError("pump dropped the connection before bonding")
            if loop.time() > deadline:
                raise ConnectionError(
                    "pump did not bond. Run 'pair' and press Connect on the pump first"
                )
            await asyncio.sleep(0.25)
        await asyncio.sleep(1.0)  # let encryption settle

        # Enable notifications on every notify characteristic in the Grundfos
        # service, GENIBus channel first, as the app does.
        service = self.client.services.get_service(GENI_SERVICE_UUID)
        chars = list(service.characteristics) if service else []
        self._char = next((c for c in chars if c.uuid.lower() == GENI_CHAR_UUID), None)
        if self._char is None:
            raise ConnectionError("GENIBus characteristic not found")
        await self.client.start_notify(self._char, self._on_notify)
        for char in chars:
            if char is not self._char and "notify" in char.properties:
                with contextlib.suppress(Exception):
                    await self.client.start_notify(char, lambda _s, _d: None)

        self._assembler.reset()
        reply = await self.request(genibus.connect_request(), timeout=3)
        if reply is None:
            raise ConnectionError("pump did not answer the GENIBus connect request")
        self.address = reply.src
        _LOGGER.info("GENIBus handshake OK, pump address 0x%02x", self.address)

    async def disconnect(self) -> None:
        if self.client is not None:
            with contextlib.suppress(Exception):
                await self.client.disconnect()
        self.client = None

    def _on_notify(self, _sender, data: bytearray) -> None:
        for raw in self._assembler.feed(bytes(data)):
            try:
                frame = genibus.parse_frame(raw)
            except ValueError as ex:
                _LOGGER.debug("Dropping bad frame %s: %s", raw.hex(), ex)
                continue
            _LOGGER.debug("<- %s", raw.hex())
            self._replies.put_nowait(frame)

    async def request(self, frame: bytes, timeout: float = 2.0):
        if self.client is None or not self.client.is_connected:
            raise ConnectionError("not connected")
        async with self._lock:
            while not self._replies.empty():
                self._replies.get_nowait()
            _LOGGER.debug("-> %s", frame.hex())
            await self.client.write_gatt_char(self._char, frame, response=False)
            try:
                return await asyncio.wait_for(self._replies.get(), timeout)
            except asyncio.TimeoutError:
                return None

    async def read_strings(self) -> dict[str, str]:
        result = {}
        for ascii_id, key in genibus.ASCII_IDS.items():
            reply = await self.request(genibus.read_ascii(self.address, ascii_id))
            if reply and reply.apdus and reply.apdus[0].klass == genibus.CLASS_ASCII:
                value = genibus.decode_ascii(reply.apdus[0].data)
                if value:
                    result[key] = value
        return result

    async def status(self):
        reply = await self.request(genibus.status_request(self.address))
        return genibus.parse_status(reply) if reply else None

    async def usage(self) -> dict | None:
        """Starts and running time, lifetime and today (see genibus.py)."""
        reply = await self.request(
            genibus.data_object_request(self.address, genibus.COUNTERS_OBJECT)
        )
        counters = genibus.parse_counters(reply) if reply else None
        reply = await self.request(genibus.data_object_request(self.address, genibus.DAILY_OBJECT))
        daily = genibus.parse_daily(reply) if reply else None
        if counters is None and daily is None:
            return None
        out: dict = {}
        if counters is not None:
            out.update(
                total_starts=counters.total_starts,
                total_running_hours=round(counters.total_running_seconds / 3600, 2),
                powered_on_hours=round(counters.powered_on_seconds / 3600, 1),
                raw_counters=counters.raw,
            )
        if daily is not None:
            out.update(
                starts_today=daily.starts_today,
                running_minutes_today=round(daily.running_seconds_today / 60, 1),
                starts_yesterday=daily.starts_yesterday,
                running_minutes_yesterday=(
                    None
                    if daily.running_seconds_yesterday is None
                    else round(daily.running_seconds_yesterday / 60, 1)
                ),
                pump_date=time.strftime("%Y-%m-%d", time.gmtime(daily.day_start)),
            )
        return out

    async def max_runtime(self):
        reply = await self.request(
            genibus.data_object_request(self.address, genibus.MAX_RUNTIME_OBJECT)
        )
        return genibus.parse_max_runtime(reply) if reply else None

    async def set_max_runtime(self, enabled: bool | None = None, minutes: float | None = None):
        """Write the setting; returns what was written if ACKed, else None.

        The parts not given keep the pump's current value.
        """
        if enabled is None or minutes is None:
            current = await self.max_runtime()
            if current is None:
                return None
            if enabled is None:
                enabled = current.enabled
            if minutes is None:
                minutes = current.seconds / 60
        seconds = round(float(minutes) * 60)
        reply = await self.request(
            genibus.set_max_runtime(self.address, enabled, seconds), timeout=SET_TIMEOUT
        )
        if reply is None or not genibus.is_data_object_ack(reply):
            return None
        return genibus.MaxRuntime(enabled=enabled, seconds=seconds)

    async def alarms(self) -> dict | None:
        """Active alarm and warning codes, with names."""
        out: dict = {}
        for key, obj in (("alarm", genibus.ALARMS_OBJECT), ("warning", genibus.WARNINGS_OBJECT)):
            reply = await self.request(genibus.data_object_request(self.address, obj))
            codes = genibus.parse_alarm_codes(reply) if reply else None
            if codes is None:
                return None
            out[key] = ", ".join(genibus.alarm_name(c) for c in codes) if codes else "None"
            out[f"{key}_codes"] = codes
        out["active"] = on_off(bool(out["alarm_codes"]))
        return out

    async def reset_alarm(self) -> bool | None:
        """True if ACKed, False if rejected, None if no reply came in time."""
        reply = await self.request(
            genibus.command(self.address, genibus.CMD_RESET_ALARM), timeout=SET_TIMEOUT
        )
        if reply is None:
            return None
        return genibus.is_ack(reply, genibus.CLASS_COMMAND)

    async def command(self, cmd_id: int) -> bool:
        reply = await self.request(genibus.command(self.address, cmd_id))
        return bool(reply and genibus.is_ack(reply, genibus.CLASS_COMMAND))


# --- MQTT --------------------------------------------------------------------


class Mqtt:
    """paho-mqtt client (1.x or 2.x) feeding commands into the asyncio loop."""

    def __init__(self, cfg: Config, loop: asyncio.AbstractEventLoop) -> None:
        import paho.mqtt.client as mqtt

        self.cfg = cfg
        self.loop = loop
        self.commands: asyncio.Queue = asyncio.Queue()
        self.connected = threading.Event()
        client_id = f"{cfg.node_id}_bridge"
        if hasattr(mqtt, "CallbackAPIVersion"):
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=client_id)
        else:
            self.client = mqtt.Client(client_id=client_id)
        if cfg.mqtt_user:
            self.client.username_pw_set(cfg.mqtt_user, cfg.mqtt_password)
        self.client.will_set(self.topic("bridge"), "offline", retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = lambda *_a: self.connected.clear()
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(1, 60)

    def topic(self, suffix: str) -> str:
        return f"{self.cfg.base_topic}/{suffix}"

    def start(self) -> None:
        self.client.connect_async(self.cfg.mqtt_host, self.cfg.mqtt_port, keepalive=60)
        self.client.loop_start()

    def stop(self) -> None:
        self.publish("bridge", "offline")
        self.client.disconnect()
        self.client.loop_stop()

    def publish(self, suffix: str, payload, retain: bool = True) -> None:
        if not isinstance(payload, str):
            payload = json.dumps(payload)
        self.client.publish(self.topic(suffix), payload, retain=retain)

    def _on_connect(self, client, _userdata, _flags, rc) -> None:
        if rc != 0:
            _LOGGER.error("MQTT connection refused (code %s); check user and password", rc)
            return
        _LOGGER.info("Connected to MQTT broker %s", self.cfg.mqtt_host)
        client.subscribe(self.topic("+/set"))
        client.subscribe(f"{self.cfg.discovery_prefix}/status")
        self.connected.set()
        self.loop.call_soon_threadsafe(self.commands.put_nowait, ("mqtt_connected", None))

    def _on_message(self, _client, _userdata, msg) -> None:
        payload = msg.payload.decode(errors="ignore").strip()
        if msg.topic == f"{self.cfg.discovery_prefix}/status":
            if payload == "online":  # Home Assistant restarted: resend discovery
                self.loop.call_soon_threadsafe(self.commands.put_nowait, ("mqtt_connected", None))
            return
        name = msg.topic[len(self.cfg.base_topic) + 1 :].removesuffix("/set")
        self.loop.call_soon_threadsafe(self.commands.put_nowait, (name, payload))


def discovery_configs(cfg: Config, info: dict[str, str]) -> dict[str, dict]:
    """Home Assistant MQTT discovery payloads, keyed by '<component>/<object_id>'."""
    base = cfg.base_topic
    device = {
        "identifiers": [cfg.node_id],
        "connections": [["bluetooth", cfg.mac]],
        "name": cfg.name,
        "manufacturer": "Grundfos",
        "model": info.get("model", "SCALA1"),
    }
    if info.get("serial_number"):
        device["serial_number"] = info["serial_number"]
    if info.get("firmware"):
        device["sw_version"] = info["firmware"]
    pump_available = {
        "availability": [
            {"topic": f"{base}/bridge"},
            {"topic": f"{base}/link"},
        ],
        "availability_mode": "all",
    }
    state = {"state_topic": f"{base}/state"}

    def entity(key: str, **extra) -> dict:
        return {
            "unique_id": f"{cfg.node_id}_{key}",
            "device": device,
            **extra,
        }

    return {
        "switch/enabled": entity(
            "enabled",
            name="Pump enabled",
            icon="mdi:water-pump",
            command_topic=f"{base}/enabled/set",
            value_template="{{ value_json.enabled }}",
            **state,
            **pump_available,
        ),
        "button/restart": entity(
            "restart",
            name="Restart pump",
            icon="mdi:restart",
            command_topic=f"{base}/restart/set",
            payload_press="PRESS",
            **pump_available,
        ),
        "binary_sensor/running": entity(
            "running",
            name="Motor running",
            device_class="running",
            value_template="{{ value_json.running }}",
            **state,
            **pump_available,
        ),
        "binary_sensor/demand": entity(
            "demand",
            name="Water demand",
            icon="mdi:water",
            value_template="{{ value_json.demand }}",
            **state,
            **pump_available,
        ),
        "switch/max_runtime_enabled": entity(
            "max_runtime_enabled",
            name="Maximum runtime",
            icon="mdi:timer-stop-outline",
            entity_category="config",
            command_topic=f"{base}/max_runtime_enabled/set",
            state_topic=f"{base}/max_runtime",
            value_template="{{ value_json.enabled }}",
            **pump_available,
        ),
        "number/max_runtime_minutes": entity(
            "max_runtime_minutes",
            name="Maximum runtime limit",
            icon="mdi:timer-cog-outline",
            entity_category="config",
            device_class="duration",
            unit_of_measurement="min",
            min=MAX_RUNTIME_MIN_MINUTES,
            max=MAX_RUNTIME_MAX_MINUTES,
            step=1,
            mode="box",
            command_topic=f"{base}/max_runtime_minutes/set",
            state_topic=f"{base}/max_runtime",
            value_template="{{ value_json.minutes }}",
            **pump_available,
        ),
        "sensor/alarm": entity(
            "alarm",
            name="Alarm",
            icon="mdi:alarm-light",
            state_topic=f"{base}/alarms",
            value_template="{{ value_json.alarm }}",
            json_attributes_topic=f"{base}/alarms",
            json_attributes_template="{{ {'codes': value_json.alarm_codes} | to_json }}",
            **pump_available,
        ),
        "sensor/warning": entity(
            "warning",
            name="Warning",
            icon="mdi:alert-outline",
            state_topic=f"{base}/alarms",
            value_template="{{ value_json.warning }}",
            json_attributes_topic=f"{base}/alarms",
            json_attributes_template="{{ {'codes': value_json.warning_codes} | to_json }}",
            **pump_available,
        ),
        "binary_sensor/alarm_active": entity(
            "alarm_active",
            name="Alarm active",
            device_class="problem",
            state_topic=f"{base}/alarms",
            value_template="{{ value_json.active }}",
            **pump_available,
        ),
        "button/reset_alarm": entity(
            "reset_alarm",
            name="Reset alarm",
            icon="mdi:alarm-light-off-outline",
            command_topic=f"{base}/reset_alarm/set",
            payload_press="PRESS",
            **pump_available,
        ),
        **usage_sensors(entity, base, pump_available),
        "binary_sensor/connected": entity(
            "connected",
            name="Bluetooth connected",
            device_class="connectivity",
            entity_category="diagnostic",
            state_topic=f"{base}/link",
            payload_on="online",
            payload_off="offline",
            availability_topic=f"{base}/bridge",
        ),
        "sensor/status_raw": entity(
            "status_raw",
            name="Status bits",
            entity_category="diagnostic",
            enabled_by_default=False,
            value_template="{{ value_json.raw }}",
            **state,
            **pump_available,
        ),
        "sensor/last_error": entity(
            "last_error",
            name="Bridge last error",
            icon="mdi:alert-circle-outline",
            entity_category="diagnostic",
            state_topic=f"{base}/error",
            availability_topic=f"{base}/bridge",
        ),
    }


def usage_sensors(entity, base: str, pump_available: dict) -> dict[str, dict]:
    """Starts / running time sensors. The SCALA1 reports no flow, power or speed."""
    stats = {"state_topic": f"{base}/stats", "state_class": "total_increasing"}

    def usage(key: str, name: str, icon: str, unit: str | None = None, **extra) -> dict:
        if unit:
            extra.update(device_class="duration", unit_of_measurement=unit)
        return entity(
            key,
            name=name,
            icon=icon,
            value_template=f"{{{{ value_json.{key} }}}}",
            **stats,
            **pump_available,
            **extra,
        )

    day_attrs = "{{ {'yesterday': value_json.%s, 'pump_date': value_json.pump_date} | to_json }}"
    return {
        "sensor/total_starts": usage("total_starts", "Total starts", "mdi:counter"),
        "sensor/total_running_hours": usage(
            "total_running_hours",
            "Total running time",
            "mdi:timer-outline",
            "h",
            json_attributes_topic=f"{base}/stats",
            json_attributes_template="{{ {'raw_counters': value_json.raw_counters} | to_json }}",
        ),
        "sensor/starts_today": usage(
            "starts_today",
            "Starts today",
            "mdi:counter",
            json_attributes_topic=f"{base}/stats",
            json_attributes_template=day_attrs % "starts_yesterday",
        ),
        "sensor/running_minutes_today": usage(
            "running_minutes_today",
            "Running time today",
            "mdi:timer-outline",
            "min",
            json_attributes_topic=f"{base}/stats",
            json_attributes_template=day_attrs % "running_minutes_yesterday",
        ),
        "sensor/powered_on_hours": usage(
            "powered_on_hours",
            "Powered on time",
            "mdi:power-plug-outline",
            "h",
            entity_category="diagnostic",
        ),
    }


# --- Main loops ---------------------------------------------------------------


def on_off(value: bool) -> str:
    return "ON" if value else "OFF"


async def run(cfg: Config) -> None:
    loop = asyncio.get_running_loop()
    mqtt = Mqtt(cfg, loop)
    mqtt.start()
    bus = await system_bus()
    await register_agent(bus)  # harmless when already bonded; helps re-pairing

    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    info: dict[str, str] = {}

    def publish_discovery() -> None:
        for key, payload in discovery_configs(cfg, info).items():
            mqtt.client.publish(
                f"{cfg.discovery_prefix}/{key}/{cfg.node_id}/config",
                json.dumps(payload),
                retain=True,
            )
        mqtt.publish("bridge", "online")

    pump = Pump(cfg, bus)
    backoff = 5.0

    async def handle_commands() -> None:
        while True:
            name, payload = await mqtt.commands.get()
            try:
                if name == "mqtt_connected":
                    publish_discovery()
                    mqtt.publish("link", "online" if pump.address is not None else "offline")
                elif pump.address is None:
                    _LOGGER.warning("Ignoring %s: pump not connected", name)
                elif name == "enabled":
                    cmd = genibus.CMD_START if payload.upper() == "ON" else genibus.CMD_STOP
                    ok = await pump.command(cmd)
                    _LOGGER.info(
                        "Pump %s: %s",
                        "start" if cmd == genibus.CMD_START else "stop",
                        "acknowledged" if ok else "no acknowledge",
                    )
                    await publish_status()
                    schedule_confirm()
                elif name in ("max_runtime_enabled", "max_runtime_minutes"):
                    if name == "max_runtime_enabled":
                        written = await pump.set_max_runtime(enabled=payload.upper() == "ON")
                    else:
                        written = await pump.set_max_runtime(minutes=float(payload))
                    if written:
                        _LOGGER.info("Maximum runtime set: %s", written)
                        publish_max_runtime(written)
                    else:
                        _LOGGER.warning("No acknowledge for maximum runtime %s", payload)
                    # Replies can lag the write: read it back shortly to confirm.
                    schedule_confirm()
                elif name == "reset_alarm":
                    result = await pump.reset_alarm()
                    _LOGGER.info(
                        "Alarm reset: %s",
                        {True: "acknowledged", False: "rejected", None: "no reply"}[result],
                    )
                    await refresh_alarms()
                    # The alarm list can lag the reset: read again shortly.
                    schedule_confirm()
                elif name == "restart":
                    _LOGGER.info("Restarting pump (stop, then start)")
                    await pump.command(genibus.CMD_STOP)
                    await asyncio.sleep(3)
                    await pump.command(genibus.CMD_START)
                    await publish_status()
            except Exception as ex:  # noqa: BLE001
                _LOGGER.warning("Command %s failed: %s", name, ex)

    def publish_max_runtime(setting) -> None:
        mqtt.publish(
            "max_runtime",
            {"enabled": on_off(setting.enabled), "minutes": round(setting.seconds / 60, 1)},
        )

    async def refresh_alarms() -> None:
        alarms = await pump.alarms()
        if alarms is not None:
            mqtt.publish("alarms", alarms)

    async def refresh_max_runtime() -> None:
        setting = await pump.max_runtime()
        if setting is not None:
            publish_max_runtime(setting)

    confirm_task: asyncio.Task | None = None

    def schedule_confirm() -> None:
        nonlocal confirm_task

        async def confirm() -> None:
            await asyncio.sleep(CONFIRM_DELAY)
            if pump.address is not None:
                await refresh_max_runtime()
                await refresh_alarms()
                await publish_status()

        if confirm_task and not confirm_task.done():
            confirm_task.cancel()
        confirm_task = asyncio.create_task(confirm())

    async def publish_status() -> None:
        status = await pump.status()
        if status is None:
            return
        mqtt.publish(
            "state",
            {
                "enabled": on_off(status.enabled),
                "running": on_off(status.running or status.running_down),
                "demand": on_off(status.demand),
                "raw": status.raw,
            },
        )

    commands = asyncio.create_task(handle_commands())
    try:
        while not stop.is_set():
            try:
                await pump.connect(RECONNECT_BOND_WAIT)
                if not info:
                    info.update(await pump.read_strings())
                    _LOGGER.info("Pump info: %s", info)
                    if mqtt.connected.is_set():
                        publish_discovery()
                mqtt.publish("link", "online")
                mqtt.publish("error", "none")
                backoff = 5.0
                next_stats = next_alarms = 0.0
                while not stop.is_set() and not pump.disconnected.is_set():
                    if await pump.request(genibus.keep_alive(pump.address)) is None:
                        _LOGGER.debug("No answer to keep-alive")
                    await publish_status()
                    if loop.time() >= next_stats:
                        next_stats = loop.time() + cfg.stats_interval
                        stats = await pump.usage()
                        if stats:
                            mqtt.publish("stats", stats)
                        await refresh_max_runtime()
                    if loop.time() >= next_alarms:
                        next_alarms = loop.time() + cfg.alarm_interval
                        await refresh_alarms()
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(pump.disconnected.wait(), cfg.poll_interval)
                _LOGGER.warning("Pump connection lost")
            except Exception as ex:  # noqa: BLE001
                _LOGGER.error("Pump connection failed: %s", ex)
                mqtt.publish("error", str(ex)[:250])
            pump.address = None
            mqtt.publish("link", "offline")
            await pump.disconnect()
            if not stop.is_set():
                _LOGGER.info("Retrying in %.0fs", backoff)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), backoff)
                backoff = min(backoff * 2, 120)
    finally:
        commands.cancel()
        await pump.disconnect()
        mqtt.stop()


async def pair(cfg: Config, forget: bool) -> int:
    from dbus_fast import Message

    bus = await system_bus()
    await register_agent(bus)
    adapter = f"/org/bluez/{cfg.adapter}"
    await set_prop(bus, adapter, "org.bluez.Adapter1", "Powered", "b", True)
    await set_prop(bus, adapter, "org.bluez.Adapter1", "Pairable", "b", True)
    path = device_path(cfg.adapter, cfg.mac)

    if forget and await get_device_props(bus, path) is not None:
        _LOGGER.info("Removing the old bond with %s", cfg.mac)
        await bus.call(
            Message(
                destination="org.bluez",
                path=adapter,
                interface="org.bluez.Adapter1",
                member="RemoveDevice",
                signature="o",
                body=[path],
            )
        )
    elif await is_paired(bus, path):
        print(f"Already paired with {cfg.mac}. Use 'pair --forget' to pair again.")
        return 0

    print("Press the Connect button on the pump now, so its blue LED flashes.")
    pump = Pump(cfg, bus)
    try:
        await pump.connect(PAIR_WAIT)
        await set_prop(bus, path, "org.bluez.Device1", "Trusted", "b", True)
        info = await pump.read_strings()
        status = await pump.status()
    except Exception as ex:  # noqa: BLE001
        print(f"Pairing failed: {ex}")
        props = await get_device_props(bus, path) or {}
        if "RSSI" in props:
            print(f"Signal strength (RSSI): {props['RSSI']} dBm")
        return 1
    finally:
        await pump.disconnect()

    print(f"Paired with {cfg.mac} and GENIBus works.")
    if info:
        print("Pump info: " + ", ".join(f"{k}={v}" for k, v in info.items()))
    if status:
        print(
            f"Status: enabled={status.enabled} running={status.running} "
            f"demand={status.demand} (raw {status.raw})"
        )
    print("Now start the bridge: sudo systemctl enable --now grundfos-bridge")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="run the bridge (normal service mode)")
    p = sub.add_parser("pair", help="pair with the pump once (press its Connect button)")
    p.add_argument("--forget", action="store_true", help="remove an existing bond first")
    sub.add_parser("version", help="print the bridge version")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose or env("DEBUG") else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if args.cmd == "version":
        print(__version__)
        return 0
    cfg = Config()
    if args.cmd == "pair":
        return asyncio.run(pair(cfg, args.forget))
    asyncio.run(run(cfg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
