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


MAX_FRAME_LEN = 0xFF + 4
# Bytes we keep while waiting for a frame to complete. Twice the largest frame
# leaves room for a broken frame followed by a whole good one.
MAX_BUFFER_LEN = 2 * MAX_FRAME_LEN


def _is_start(byte: int) -> bool:
    return byte in (START_REQUEST, START_REPLY)


class FrameAssembler:
    """Join BLE notifications into whole, CRC-checked frames.

    Long replies arrive split over several notifications; continuation
    packets carry no header, so we rely on the length byte of the first one.

    The length byte alone is not trusted. If the bytes it covers fail the
    CRC (a repeated or lost notification, or a start byte that was really
    data), we do not throw them all away: we look for the next start byte
    that begins a frame with a good CRC. A frame is only returned once its
    CRC checks out. Skipped bytes are kept in ``discarded`` for logging.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self.discarded: list[bytes] = []

    def _find_frame(self) -> tuple[int, int] | None:
        """(offset, length) of the first complete frame with a good CRC."""
        buf = self._buf
        for i, byte in enumerate(buf):
            if not _is_start(byte) or i + 2 > len(buf):
                continue
            total = buf[i + 1] + 4
            if total < 6 or i + total > len(buf):
                continue
            if crc16(buf[i + 1 : i + total - 2]) == int.from_bytes(
                buf[i + total - 2 : i + total], "big"
            ):
                return i, total
        return None

    def feed(self, chunk: bytes) -> list[bytes]:
        """Add a notification; return the frames it completed (CRC checked)."""
        self._buf += chunk
        self.discarded = []
        frames: list[bytes] = []
        while True:
            found = self._find_frame()
            if found is None:
                break
            offset, total = found
            if offset:
                self.discarded.append(bytes(self._buf[:offset]))
            frames.append(bytes(self._buf[offset : offset + total]))
            del self._buf[: offset + total]
        self._trim()
        return frames

    def _trim(self) -> None:
        # Bytes before the first start byte can never be part of a frame.
        first = next((i for i, b in enumerate(self._buf) if _is_start(b)), len(self._buf))
        # A start byte whose frame is complete but failed the CRC can only be
        # rescued by a later start byte; a buffer that keeps growing without
        # a good frame is junk. Drop from the front until it fits.
        while len(self._buf) - first > MAX_BUFFER_LEN:
            first = next(
                (i for i in range(first + 1, len(self._buf)) if _is_start(self._buf[i])),
                len(self._buf),
            )
        if first:
            self.discarded.append(bytes(self._buf[:first]))
            del self._buf[:first]

    def reset(self) -> None:
        self._buf.clear()
        self.discarded = []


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


# --- Usage statistics (class 10 data objects 0x5D) --------------------------
# Every class 10 reply payload starts with a 7 byte header:
#   [00] [00/01] [type] [version] [00 00] [length]  then ``length`` bytes of data.
# Objects longer than one frame continue in the next sub ids (one byte
# header each); the first page is enough for what we read here.
#
# The SCALA1 has no flow sensor and the Grundfos GO app never asks it for
# flow, power or speed, so there is nothing to read for those. What the app
# does read (checked against three btsnoop captures):
#
# 0x5D/0x0001, lifetime counters, seven big-endian uint32:
#   [0] total starts          (matches the sum of the monthly history)
#   [1] ?  [2] total running seconds (matches the monthly history)
#   [3] ?  [4] ?  [5] ?       ([1]/[3] equalled yesterday's starts/seconds
#                              in the one capture; [4]/[5] are unknown)
#   [6] powered-on seconds    (ticks once a second)
# 0x5D/0x03E8, daily history: [uint32 midnight of today, pump clock]
#   [uint16 record count = 32] then 7 byte records
#   [day index (0 = today)] [uint16 starts] [uint32 running seconds].
# 0x5D/0x05DC holds the same per month (index 0 = this month).
DATA_HEADER_LEN = 7
COUNTERS_OBJECT = bytes.fromhex("5d0001")
DAILY_OBJECT = bytes.fromhex("5d03e8")
# Third header byte of each reply; lets us skip a late reply to another request
COUNTERS_TYPE = 0xF8
DAILY_TYPE = 0xA2


def data_object_request(dest: int, obj: bytes, src: int = DEFAULT_SOURCE_ADDRESS) -> bytes:
    """GET request for a class 10 data object, ``obj`` = id + 16 bit sub id."""
    return build_frame(dest, [Apdu(CLASS_DATA_OBJECT, OP_GET, obj)], src)


def data_object_payload(frame: Frame, data_type: int) -> bytes | None:
    """Payload of a class 10 reply of ``data_type``, after its 7 byte header."""
    for apdu in frame.apdus:
        data = apdu.data
        if (
            apdu.klass != CLASS_DATA_OBJECT
            or apdu.op != 0
            or len(data) <= DATA_HEADER_LEN
            or data[2] != data_type
        ):
            continue
        return data[DATA_HEADER_LEN:]
    return None


@dataclass
class PumpCounters:
    total_starts: int
    total_running_seconds: int
    powered_on_seconds: int
    raw: list[int]


def parse_counters(frame: Frame) -> PumpCounters | None:
    payload = data_object_payload(frame, COUNTERS_TYPE)
    if payload is None or len(payload) < 28:
        return None
    values = [int.from_bytes(payload[i : i + 4], "big") for i in range(0, 28, 4)]
    return PumpCounters(
        total_starts=values[0],
        total_running_seconds=values[2],
        powered_on_seconds=values[6],
        raw=values,
    )


@dataclass
class DailyUsage:
    day_start: int  # Unix time of the pump's midnight for "today"
    starts_today: int
    running_seconds_today: int
    starts_yesterday: int | None
    running_seconds_yesterday: int | None


def parse_daily(frame: Frame) -> DailyUsage | None:
    payload = data_object_payload(frame, DAILY_TYPE)
    if payload is None or len(payload) < 13:
        return None
    day_start = int.from_bytes(payload[0:4], "big")
    days: dict[int, tuple[int, int]] = {}
    pos = 6
    while pos + 7 <= len(payload):
        rec = payload[pos : pos + 7]
        days[rec[0]] = (int.from_bytes(rec[1:3], "big"), int.from_bytes(rec[3:7], "big"))
        pos += 7
    if 0 not in days:
        return None
    yesterday = days.get(1)
    return DailyUsage(
        day_start=day_start,
        starts_today=days[0][0],
        running_seconds_today=days[0][1],
        starts_yesterday=yesterday[0] if yesterday else None,
        running_seconds_yesterday=yesterday[1] if yesterday else None,
    )


# --- Maximum runtime (class 10 data object 0x57, sub id 0x00C8) -------------
# The pump's own overrun protection: when enabled, the pump stops and raises
# an alarm after running continuously for longer than the limit. Seen in the
# captures while the owner changed it in the Grundfos GO app (20 -> 19 min,
# then off and on again); a later capture showed it on at 45 min.
#   reply payload: [enabled 0/1] [uint16 limit in seconds]
#   SET data:      57 00 c8  01 b9 01 00 00 03  [enabled] [seconds hi] [lo]
#   ACK:           class 10 reply with data 00
MAX_RUNTIME_OBJECT = bytes.fromhex("5700c8")
MAX_RUNTIME_TYPE = 0xB9
MAX_RUNTIME_SET_HEADER = bytes([0x01, MAX_RUNTIME_TYPE, 0x01, 0x00, 0x00, 0x03])


@dataclass
class MaxRuntime:
    enabled: bool
    seconds: int


def parse_max_runtime(frame: Frame) -> MaxRuntime | None:
    payload = data_object_payload(frame, MAX_RUNTIME_TYPE)
    if payload is None or len(payload) < 3:
        return None
    return MaxRuntime(enabled=bool(payload[0]), seconds=int.from_bytes(payload[1:3], "big"))


def set_max_runtime(
    dest: int, enabled: bool, seconds: int, src: int = DEFAULT_SOURCE_ADDRESS
) -> bytes:
    """SET frame for the maximum runtime setting, exactly as the GO app sends it."""
    if not 0 < seconds <= 0xFFFF:
        raise ValueError("seconds out of range")
    data = (
        MAX_RUNTIME_OBJECT
        + MAX_RUNTIME_SET_HEADER
        + bytes([1 if enabled else 0])
        + seconds.to_bytes(2, "big")
    )
    return build_frame(dest, [Apdu(CLASS_DATA_OBJECT, OP_SET, data)], src)


def is_data_object_ack(frame: Frame) -> bool:
    """True for the pump's plain "OK" answer to a class 10 SET."""
    return any(
        a.klass == CLASS_DATA_OBJECT and a.op == 0 and a.data == b"\x00" for a in frame.apdus
    )


# --- Alarms and warnings (class 10 data object 0x58) -----------------------
# 0x58/0x0000 active alarms, 0x58/0x000B active warnings. Reply type e9,
# payload = big-endian uint16 codes, 0 = empty slot. In the captures both
# were "00 00" (nothing active). The pump's event log (0x58/0x27D8..0x27FF)
# shows codes 57 and 245 on this SCALA1, which fits the names below. Names
# are from the forum ESPHome controller (from the ALPHA HWR project).
ALARMS_OBJECT = bytes.fromhex("580000")
WARNINGS_OBJECT = bytes.fromhex("58000b")
ALARMS_TYPE = 0xE9
CMD_RESET_ALARM = 2  # confirmed: clears a maximum runtime (245) alarm on a SCALA1

ALARM_NAMES: dict[int, str] = {
    4: "Max number of restarts",
    21: "Too many starts per hour",
    32: "Over voltage",
    35: "Air in pump head",
    40: "Low supply voltage",
    48: "Motor overload",
    49: "Motor over current",
    51: "Motor blocked",
    57: "Dry running",
    58: "Low flow",
    59: "No flow",
    63: "Frost protection",
    64: "Over temperature",
    65: "Over temperature",
    66: "Over temperature",
    67: "Over temperature",
    69: "Over temperature",
    72: "Internal fault",
    73: "Internal fault",
    89: "Pressure sensor fault",
    114: "Frost protection",
    168: "Pressure sensor fault",
    169: "Flow sensor fault",
    206: "Water shortage",
    207: "Water leakage",
    210: "Overpressure",
    215: "Pipe filling time out",
    245: "Maximum runtime exceeded",
    247: "Power on notice",
}


def alarm_name(code: int) -> str:
    return ALARM_NAMES.get(code, f"Code {code}")


def parse_alarm_codes(frame: Frame) -> list[int] | None:
    """Active alarm or warning codes (empty list = none), None if not a reply."""
    payload = data_object_payload(frame, ALARMS_TYPE)
    if payload is None:
        return None
    codes = [int.from_bytes(payload[i : i + 2], "big") for i in range(0, len(payload) - 1, 2)]
    return [c for c in codes if c]
