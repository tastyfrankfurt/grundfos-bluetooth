"""Tests for the Pi bridge (bridge/grundfos_bridge.py), without Bluetooth or MQTT."""

import asyncio
import importlib.util
import pathlib
import sys

_path = pathlib.Path(__file__).parents[1] / "bridge/grundfos_bridge.py"
_spec = importlib.util.spec_from_file_location("grundfos_bridge", _path)
bridge = importlib.util.module_from_spec(_spec)
sys.modules["grundfos_bridge"] = bridge
_spec.loader.exec_module(bridge)

MAC = "fc:a8:9b:04:b0:75"


def _cfg(monkeypatch):
    monkeypatch.setenv("PUMP_MAC", MAC)
    return bridge.Config()


def test_config_topics(monkeypatch):
    cfg = _cfg(monkeypatch)
    assert cfg.mac == "FC:A8:9B:04:B0:75"
    assert cfg.base_topic == "grundfos/grundfos_fca89b04b075"
    assert bridge.device_path("hci0", cfg.mac) == "/org/bluez/hci0/dev_FC_A8_9B_04_B0_75"


def test_discovery_payloads(monkeypatch):
    cfg = _cfg(monkeypatch)
    configs = bridge.discovery_configs(cfg, {"model": "SCALA1", "serial_number": "123"})
    switch = configs["switch/enabled"]
    assert switch["command_topic"] == f"{cfg.base_topic}/enabled/set"
    assert switch["device"]["serial_number"] == "123"
    assert switch["availability_mode"] == "all"
    assert configs["button/restart"]["command_topic"] == f"{cfg.base_topic}/restart/set"
    # Connectivity must stay visible when the pump link is down.
    assert configs["binary_sensor/connected"]["availability_topic"] == f"{cfg.base_topic}/bridge"
    ids = [c["unique_id"] for c in configs.values()]
    assert len(ids) == len(set(ids))


def _reply(body_hex: str) -> str:
    """Pump reply frame (start 0x24) with a correct CRC."""
    body = bytes.fromhex(body_hex)
    head = bytes([len(body)]) + body
    return (b"\x24" + head + bridge.genibus.crc16(head).to_bytes(2, "big")).hex()


ACK_COMMAND = _reply("f8e70300")


class FakeClient:
    """Answers GENIBus requests with replies seen in real captures."""

    is_connected = True

    def __init__(self, pump):
        self.pump = pump
        self.sent = []

    async def write_gatt_char(self, _char, data, response=False):
        self.sent.append(data.hex())
        replies = {
            "2707fff802039495964f91": "2407f8e7020339010041cf",
            bridge.genibus.command(0xE7, bridge.genibus.CMD_STOP).hex(): None,
        }
        reply = replies.get(data.hex(), ACK_COMMAND)
        if reply:
            # Deliver in two notifications, like long replies over BLE.
            raw = bytes.fromhex(reply)
            asyncio.get_running_loop().call_soon(self.pump._on_notify, None, raw[:3])
            asyncio.get_running_loop().call_soon(self.pump._on_notify, None, raw[3:])


def test_request_and_command(monkeypatch):
    cfg = _cfg(monkeypatch)

    async def go():
        pump = bridge.Pump(cfg, bus=None)
        pump.client = FakeClient(pump)
        pump._char = object()
        reply = await pump.request(bridge.genibus.connect_request())
        assert reply.src == 0xE7
        pump.address = reply.src
        assert await pump.command(bridge.genibus.CMD_START) is True
        assert pump.client.sent[-1] == "2705e7f8038106e587"
        # No reply to STOP within the timeout -> not acknowledged
        assert await pump.request(bridge.genibus.command(0xE7, 5), timeout=0.05) is None

    asyncio.run(go())


def test_usage_stats(monkeypatch):
    cfg = _cfg(monkeypatch)
    counters = (
        "2427f8e70a230000f80200001c000005d90000000500026b54000004a5000002db0000001201e34d8d927e"
    )
    daily = (
        "2439f8e70a350001a2010000e6693cac80002000000000000000010005000004a502000b0000014b"
        "030000000000000400000000000005000100004df3"
    )

    class UsageClient(FakeClient):
        async def write_gatt_char(self, _char, data, response=False):
            reply = {"2707e7f80a035d0001454c": counters, "2707e7f80a035d03e87c18": daily}[
                data.hex()
            ]
            raw = bytes.fromhex(reply)
            for i in range(0, len(raw), 20):  # 20 byte notifications
                asyncio.get_running_loop().call_soon(self.pump._on_notify, None, raw[i : i + 20])

    async def go():
        pump = bridge.Pump(cfg, bus=None)
        pump.client = UsageClient(pump)
        pump._char = object()
        pump.address = 0xE7
        return await pump.usage()

    stats = asyncio.run(go())
    assert stats["total_starts"] == 1497
    assert stats["total_running_hours"] == 44.04
    assert stats["powered_on_hours"] == 8798.3
    assert stats["starts_today"] == 0
    assert stats["running_minutes_yesterday"] == 19.8
    assert stats["pump_date"] == "2025-12-13"
    configs = bridge.discovery_configs(cfg, {})
    assert configs["sensor/total_starts"]["state_topic"] == f"{cfg.base_topic}/stats"
    assert configs["sensor/running_minutes_today"]["unit_of_measurement"] == "min"


def test_max_runtime(monkeypatch):
    cfg = _cfg(monkeypatch)
    on20 = "240ef8e70a0a0001b9010000030104b0ed0a"
    ack = "2405f8e70a0100aea2"

    class RuntimeClient(FakeClient):
        async def write_gatt_char(self, _char, data, response=False):
            self.sent.append(data.hex())
            reply = on20 if data.hex() == "2707e7f80a035700c8cae8" else ack
            asyncio.get_running_loop().call_soon(self.pump._on_notify, None, bytes.fromhex(reply))

    async def go():
        pump = bridge.Pump(cfg, bus=None)
        pump.client = RuntimeClient(pump)
        pump._char = object()
        pump.address = 0xE7
        current = await pump.max_runtime()
        assert (current.enabled, current.seconds) == (True, 1200)
        # Changing only the limit keeps the pump's enabled flag
        written = await pump.set_max_runtime(minutes=19)
        assert (written.enabled, written.seconds) == (True, 1140)
        assert pump.client.sent[-1] == "2710e7f80a8c5700c801b90100000301047471ed"
        written = await pump.set_max_runtime(enabled=False)
        assert pump.client.sent[-1] == bridge.genibus.set_max_runtime(0xE7, False, 1200).hex()

    asyncio.run(go())
    configs = bridge.discovery_configs(cfg, {})
    number = configs["number/max_runtime_minutes"]
    assert number["command_topic"] == f"{cfg.base_topic}/max_runtime_minutes/set"
    assert configs["switch/max_runtime_enabled"]["state_topic"] == f"{cfg.base_topic}/max_runtime"


def test_alarms_and_reset(monkeypatch):
    cfg = _cfg(monkeypatch)
    no_alarm = "240df8e70a090000e9010000020000ca1a"

    class AlarmClient(FakeClient):
        async def write_gatt_char(self, _char, data, response=False):
            self.sent.append(data.hex())
            reply = ACK_COMMAND if data[4] == 0x03 else no_alarm
            asyncio.get_running_loop().call_soon(self.pump._on_notify, None, bytes.fromhex(reply))

    async def go():
        pump = bridge.Pump(cfg, bus=None)
        pump.client = AlarmClient(pump)
        pump._char = object()
        pump.address = 0xE7
        alarms = await pump.alarms()
        assert alarms == {
            "alarm": "None",
            "alarm_codes": [],
            "warning": "None",
            "warning_codes": [],
            "active": "OFF",
        }
        assert await pump.reset_alarm() is True
        assert pump.client.sent[-1] == "2705e7f8038102a503"

    asyncio.run(go())
    configs = bridge.discovery_configs(cfg, {})
    assert configs["button/reset_alarm"]["command_topic"] == f"{cfg.base_topic}/reset_alarm/set"
    assert configs["sensor/alarm"]["state_topic"] == f"{cfg.base_topic}/alarms"
