"""The device waits for the pump-initiated bond before any GATT write."""

from __future__ import annotations

import types
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.grundfos_bluetooth import grundfos_device as gd

MANAGER = "bleak.backends.bluezdbus.manager.get_global_bluez_manager"


def _device(paired_after: int | None):
    dev = gd.GrundfosDevice(types.SimpleNamespace(address="FC:A8:9B:04:B0:75", name=None))
    dev.client = MagicMock(is_connected=True, _backend=MagicMock(_device_path="/org/bluez/x"))
    calls = {"n": 0}

    def is_paired(_path):
        calls["n"] += 1
        return paired_after is not None and calls["n"] > paired_after

    manager = MagicMock(is_paired=is_paired)
    return dev, manager


async def test_waits_until_pump_bonds() -> None:
    dev, manager = _device(paired_after=3)
    with patch(MANAGER, AsyncMock(return_value=manager)), patch("asyncio.sleep", AsyncMock()):
        assert await dev._wait_for_bond(15) is True


async def test_already_bonded() -> None:
    dev, manager = _device(paired_after=0)
    with patch(MANAGER, AsyncMock(return_value=manager)), patch("asyncio.sleep", AsyncMock()):
        assert await dev._wait_for_bond(5) is True


async def test_gives_up_if_pump_hangs_up() -> None:
    dev, manager = _device(paired_after=None)
    dev.client.is_connected = False
    with patch(MANAGER, AsyncMock(return_value=manager)):
        assert await dev._wait_for_bond(15) is False


async def test_unknown_backend_returns_none() -> None:
    dev = gd.GrundfosDevice(types.SimpleNamespace(address="AA", name=None))
    dev.client = types.SimpleNamespace(is_connected=True)
    with patch("asyncio.sleep", AsyncMock()):
        assert await dev._wait_for_bond(15) is None


def test_in_pairing_mode_reads_advert_flag() -> None:
    uuid = gd.GRUNDFOS_SERVICE_UUID
    assert gd.in_pairing_mode({uuid: bytes.fromhex("0301003901001110b075")}) is True
    assert gd.in_pairing_mode({uuid: bytes.fromhex("0301003901001100b075")}) is False
    # 0x08 was seen just before pairing mode; the pump still refused bonds then.
    assert gd.in_pairing_mode({uuid: bytes.fromhex("0301003901001108b075")}) is False
    assert gd.in_pairing_mode({}) is None
    assert gd.in_pairing_mode(None) is None
    assert gd.in_pairing_mode({uuid: b"\x03\x01"}) is None
