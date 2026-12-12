"""Maximum runtime setting: ACK handling and read-back when the ACK is slow."""

from __future__ import annotations

import types
from unittest.mock import AsyncMock, patch

from custom_components.grundfos_bluetooth import genibus
from custom_components.grundfos_bluetooth import grundfos_device as gd

ON20 = "240ef8e70a0a0001b9010000030104b0ed0a"
ON19 = "240ef8e70a0a0001b90100000301047474c2"
ACK = "2405f8e70a0100aea2"


def _frame(hexstr: str) -> genibus.Frame:
    return genibus.parse_frame(bytes.fromhex(hexstr))


def _device(replies):
    dev = gd.GrundfosDevice(types.SimpleNamespace(address="FC:A8:9B:04:B0:75", name=None))
    dev.pump_address = 0xE7
    sent = []

    async def request(frame, timeout=2.0):
        sent.append(frame.hex())
        reply = replies(frame.hex(), len(sent))
        return _frame(reply) if reply else None

    dev.request = request
    return dev, sent


async def test_set_limit_keeps_enabled_flag() -> None:
    dev, sent = _device(lambda f, n: ON20 if f == "2707e7f80a035700c8cae8" else ACK)
    assert await dev.set_max_runtime(minutes=19) is True
    assert sent[-1] == "2710e7f80a8c5700c801b90100000301047471ed"
    assert dev.get_data()["max_runtime_minutes"] == 19
    assert dev.get_data()["max_runtime_enabled"] is True


async def test_lost_ack_is_checked_by_reading_back() -> None:
    # No ACK for the write, but the pump shows the new value when read later
    def replies(f, n):
        if f.startswith("2710"):
            return None
        return ON20 if n == 1 else ON19

    dev, _ = _device(replies)
    with patch("asyncio.sleep", AsyncMock()):
        assert await dev.set_max_runtime(minutes=19) is True


async def test_lost_ack_and_unchanged_value_fails() -> None:
    dev, _ = _device(lambda f, n: None if f.startswith("2710") else ON20)
    with patch("asyncio.sleep", AsyncMock()):
        assert await dev.set_max_runtime(minutes=19) is False


NO_ALARM = "240df8e70a090000e9010000020000ca1a"


async def test_read_alarms_none_active() -> None:
    dev, sent = _device(lambda f, n: NO_ALARM)
    await dev.read_alarms()
    assert sent == ["2707e7f80a03580000be9d", "2707e7f80a0358000b0ff6"]
    assert dev.get_data()["alarm_codes"] == []
    assert dev.get_data()["warning_codes"] == []


async def test_reset_alarm_outcomes() -> None:
    ack = "2404f8e70300" + genibus.crc16(bytes.fromhex("04f8e70300")).to_bytes(2, "big").hex()
    body = bytes.fromhex("05f8e7038102")
    reject = "24" + body.hex() + genibus.crc16(body).to_bytes(2, "big").hex()
    for reply, expected in ((ack, True), (reject, False), (None, None)):
        dev, sent = _device(lambda f, n, r=reply: r)
        assert await dev.reset_alarm() is expected
        assert sent == ["2705e7f8038102a503"]
