"""Notifications from an old Bluetooth client must not be fed in again."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from custom_components.grundfos_bluetooth import genibus
from custom_components.grundfos_bluetooth.grundfos_device import GrundfosDevice

STATUS = bytes.fromhex("2416f8e70a120001a40300000b8108000000000000000000fa90")


def _device() -> GrundfosDevice:
    return GrundfosDevice(MagicMock(address="FC:A8:9B:04:B0:75", name="SCALA1"))


def test_only_current_connection_feeds_frames() -> None:
    dev = _device()
    handlers = []
    for _ in range(6):  # five reconnects whose old clients still deliver
        dev._generation += 1
        handlers.append(dev._make_notification_handler(dev._generation))
    for chunk in (STATUS[:20], STATUS[20:]):
        for handler in handlers:
            handler(None, bytearray(chunk))
    assert dev._response_queue.qsize() == 1
    frame = dev._response_queue.get_nowait()
    assert genibus.parse_status(frame) is not None


async def test_connect_releases_old_clients() -> None:
    dev = _device()
    old, dropped = MagicMock(disconnect=AsyncMock()), MagicMock(disconnect=AsyncMock())
    dev.client = old
    dev._dropped_clients.append(dropped)
    stale = dev._make_notification_handler(dev._generation)
    await dev._release_client()
    old.disconnect.assert_awaited_once()
    dropped.disconnect.assert_awaited_once()
    assert dev.client is None and dev._dropped_clients == []
    stale(None, bytearray(STATUS))
    assert dev._response_queue.empty()
