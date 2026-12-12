"""Minimal Grundfos GENIBus framing, as carried over BLE by SCALA pumps.

Frame layout (both directions):

    [start] [length] [dest] [src] [APDU ...] [crc_hi] [crc_lo]

* start is 0x27 for a request and 0x24 for a reply.
* length counts dest, src and the APDUs (not start, length or CRC).
* CRC is CRC-16/CCITT (poly 0x1021, init 0xFFFF, result inverted), calculated
  over every byte after the start byte, sent big-endian.

An APDU is ``[class] [op_len] [data ...]``. In ``op_len`` the top two bits are
the operation (0 = GET, 2 = SET, 3 = INFO) and the low six bits the data length.
In replies the top two bits are an acknowledge code instead (0 = OK).
"""

from __future__ import annotations

from dataclasses import dataclass, field

START_REQUEST = 0x27
START_REPLY = 0x24

BROADCAST_ADDRESS = 0xFF
DEFAULT_SOURCE_ADDRESS = 0xF8  # Address the Grundfos GO app uses for itself

OP_GET = 0
OP_SET = 2
OP_INFO = 3

CLASS_MEASURED = 2
CLASS_COMMAND = 3
CLASS_ASCII = 7
CLASS_DATA_OBJECT = 10

# Class 2 IDs the app asks for in its connect request (unit family/type/version)
UNIT_INFO_IDS = (0x94, 0x95, 0x96)

# Class 7 string IDs seen in the btsnoop captures
ASCII_IDS: dict[int, str] = {
    0x01: "model",
    0x08: "serial_number",
    0x09: "device_id",
    0x0A: "model_number",
    0x11: "location",
    0x32: "firmware",
    0x3A: "firmware_2",
}


def crc16(data: bytes) -> int:
    """Return the GENIBus CRC of ``data``."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc ^ 0xFFFF


@dataclass
class Apdu:
    """One application PDU inside a frame."""

    klass: int
    op: int
    data: bytes = b""

    def encode(self) -> bytes:
        if len(self.data) > 0x3F:
            raise ValueError("APDU data too long")
        return bytes([self.klass, (self.op << 6) | len(self.data)]) + self.data


@dataclass
class Frame:
    """A decoded GENIBus frame."""

    start: int
    dest: int
    src: int
    apdus: list[Apdu] = field(default_factory=list)

    @property
    def is_reply(self) -> bool:
        return self.start == START_REPLY


def build_frame(dest: int, apdus: list[Apdu], src: int = DEFAULT_SOURCE_ADDRESS) -> bytes:
    """Build a request frame, CRC included."""
    body = bytes([dest, src]) + b"".join(a.encode() for a in apdus)
    if len(body) > 0xFF:
        raise ValueError("Frame too long")
    without_crc = bytes([START_REQUEST, len(body)]) + body
    return without_crc + crc16(without_crc[1:]).to_bytes(2, "big")


def connect_request(src: int = DEFAULT_SOURCE_ADDRESS) -> bytes:
    """Broadcast "who are you?" request the app sends right after connecting."""
    return build_frame(BROADCAST_ADDRESS, [Apdu(CLASS_MEASURED, OP_GET, bytes(UNIT_INFO_IDS))], src)


def keep_alive(dest: int, src: int = DEFAULT_SOURCE_ADDRESS) -> bytes:
    """INFO request the app repeats every few seconds while connected."""
    return build_frame(dest, [Apdu(CLASS_MEASURED, OP_INFO, bytes(reversed(UNIT_INFO_IDS)))], src)


def read_ascii(dest: int, ascii_id: int, src: int = DEFAULT_SOURCE_ADDRESS) -> bytes:
    """Request a class 7 string such as model or serial number."""
    return build_frame(dest, [Apdu(CLASS_ASCII, OP_GET, bytes([ascii_id]))], src)


def frame_length(buf: bytes) -> int | None:
    """Total length of the frame at the start of ``buf``, if the header is there."""
    if len(buf) < 2:
        return None
    return buf[1] + 4


def parse_frame(raw: bytes) -> Frame:
    """Decode and CRC-check one complete frame."""
    if len(raw) < 6:
        raise ValueError("Frame too short")
    if raw[0] not in (START_REQUEST, START_REPLY):
        raise ValueError(f"Bad start byte 0x{raw[0]:02x}")
    total = frame_length(raw)
    if len(raw) != total:
        raise ValueError(f"Frame length {len(raw)} does not match header {total}")
    expected = crc16(raw[1:-2])
    got = int.from_bytes(raw[-2:], "big")
    if expected != got:
        raise ValueError(f"CRC mismatch: got 0x{got:04x}, expected 0x{expected:04x}")

    frame = Frame(start=raw[0], dest=raw[2], src=raw[3])
    pos, end = 4, len(raw) - 2
    while pos + 2 <= end:
        klass, op_len = raw[pos], raw[pos + 1]
        length = op_len & 0x3F
        data = raw[pos + 2 : pos + 2 + length]
        frame.apdus.append(Apdu(klass, op_len >> 6, bytes(data)))
        pos += 2 + length
    return frame


def decode_ascii(data: bytes) -> str:
    """Decode a class 7 reply payload (NUL terminated)."""
    return data.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()


class FrameAssembler:
    """Join BLE notifications into whole frames.

    Long replies arrive split over several notifications; continuation
    packets carry no header, so we rely on the length byte of the first one.
    """

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        self._buf += chunk
        frames: list[bytes] = []
        while self._buf:
            if self._buf[0] not in (START_REQUEST, START_REPLY):
                # Lost sync: drop bytes until the next plausible start byte.
                nxt = next(
                    (i for i, b in enumerate(self._buf) if b in (START_REQUEST, START_REPLY)),
                    len(self._buf),
                )
                del self._buf[:nxt]
                continue
            total = frame_length(self._buf)
            if total is None or len(self._buf) < total:
                break
            frames.append(bytes(self._buf[:total]))
            del self._buf[:total]
        return frames

    def reset(self) -> None:
        self._buf.clear()


# --- Control (class 3 commands) -------------------------------------------
# Confirmed on a SCALA1 by another owner: START/STOP are ACKed with
# "03 00" and enable/disable the pump. REMOTE (7) is rejected as unknown.
CMD_STOP = 5
CMD_START = 6


def command(dest: int, cmd_id: int, src: int = DEFAULT_SOURCE_ADDRESS) -> bytes:
    """Class 3 command frame, e.g. ``command(0xE7, CMD_START)``."""
    return build_frame(dest, [Apdu(CLASS_COMMAND, OP_SET, bytes([cmd_id]))], src)


def is_ack(frame: Frame, klass: int) -> bool:
    """True if the reply holds an OK acknowledge for ``klass``."""
    return any(a.klass == klass and a.op == 0 for a in frame.apdus)


# --- Status (class 10 data object 0x5B, sub id 0x00A4) ---------------------
# Seen in captures: reply 24 16 f8 e7 0a 12 00 01 a4 03 00 00 0b S1 S2 ...
# The forum ESPHome controller only checks that the third data byte is 0xA4
# and reads S1/S2 at data[7]/data[8]; the byte before it varies.
STATUS_OBJECT = bytes.fromhex("5b00a4")
STATUS_S1_DISABLED = 0x04
STATUS_S1_DEMAND = 0x40
STATUS_S2_MOTOR_MASK = 0x03  # 0x03 running, 0x02 running down, 0x00 stopped


def request_class(frame: bytes) -> int | None:
    """Class of the first APDU in a request frame built by ``build_frame``."""
    return frame[4] if len(frame) > 6 else None


def status_request(dest: int, src: int = DEFAULT_SOURCE_ADDRESS) -> bytes:
    return build_frame(dest, [Apdu(CLASS_DATA_OBJECT, OP_GET, STATUS_OBJECT)], src)


@dataclass
class PumpStatus:
    enabled: bool
    demand: bool
    running: bool
    running_down: bool
    raw: str


def parse_status(frame: Frame) -> PumpStatus | None:
    """Decode the status reply, or None if it is not one."""
    for apdu in frame.apdus:
        data = apdu.data
        if apdu.klass != CLASS_DATA_OBJECT or len(data) < 9 or data[2] != STATUS_OBJECT[2]:
            continue
        s1, s2 = data[7], data[8]
        motor = s2 & STATUS_S2_MOTOR_MASK
        return PumpStatus(
            enabled=not s1 & STATUS_S1_DISABLED,
            demand=bool(s1 & STATUS_S1_DEMAND),
            # 0x03 (seen) or 0x01 means turning; 0x02 alone is the run-down
            # after a stop. The forum controller treats any bit as running.
            running=motor in (0x01, 0x03),
            running_down=motor == 0x02,
            raw=f"{s1:02x} {s2:02x}",
        )
    return None
