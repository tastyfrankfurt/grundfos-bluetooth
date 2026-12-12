# Grundfos Bluetooth Protocol Documentation

This document describes the Bluetooth Low Energy protocol used by Grundfos SCALA water pumps, as reverse-engineered from btsnoop HCI captures.

## Pairing, encryption and the GENIBus handshake

- The pump drops unencrypted connections about 1-2 s after the first write. A **Bluetooth bond** is
  required. The pump only accepts a new bond while the blue **Connect** button LED is flashing. Once
  bonded, reconnects encrypt automatically and need no button press.
- **The advert shows the pairing window.** The 0xFE5D service data is
  `03 01 00 39 01 00 11 XX b0 75`. `XX` = `0x10` while the pump accepts a new bond (under about
  10 s after pressing Connect), `0x00` otherwise (`0x08` was also seen briefly; bonds were still
  refused then). Pairing outside the window fails at once with BlueZ `AuthenticationFailed`.
  `bluetoothctl pair <addr>` while `XX` = `0x10` bonds (Just Works, no PIN).
- Bonding works from a local BlueZ adapter (`BleakClient.pair()`). Through an ESPHome Bluetooth
  proxy `pair()` is refused (error 82). An ESP32 must request encryption itself on connect instead.
- After connecting, the app sends a GENIBus broadcast connect request
  `27 07 FF F8 02 03 94 95 96 4F 91`. The pump answers from its own address (0xE7), and all later
  requests go to that address.
- The protocol is standard **GENIBus**: CRC-16/CCITT (poly 0x1021, init 0xFFFF, result inverted,
  big-endian) over every byte after the start delimiter.

## BLE Service UUIDs

On at least one SCALA1 the GENIBus channel is service `0xFE5D`, characteristic
`859cffd1-036e-432a-aa28-1a0085b87ba9` (handle 0x0016). The UUIDs below came from an earlier
reading of the captures and may be wrong.


- **Service 1**: `9d41001835d6f4adad60e7bd8dc491c0`
- **Service 2**: `9d41001935d6f4adad60e7bd8dc491c0`

## Communication Characteristic

- **Main Handle**: `0x0016`
- **Properties**: Write + Notify
- Used for bidirectional communication (commands and responses)

## Message Format

### Command Format (Host → Pump)

Commands typically follow this structure:

```
[Header] [Length] [Type] [Subtype] [Payload...] [CRC16]
```

**Common Headers:**
- `0x27` - Command header

**Examples from btsnoop:**

1. **Device Info Request**:
   ```
   27 05 e7 f8 07 01 01 52 38
   ├─ Header (0x27)
   ├─ Length (0x05)
   ├─ Command type (e7 f8)
   ├─ Subcommand (07 01)
   ├─ Parameter (01)
   └─ CRC16 (52 38)
   ```

2. **Status Request**:
   ```
   27 07 e7 f8 0a 03 5e 00 04 4c b9
   ├─ Header (0x27)
   ├─ Length (0x07)
   ├─ Command type (e7 f8)
   ├─ Subcommand (0a 03)
   ├─ Parameters (5e 00 04)
   └─ CRC16 (4c b9)
   ```

### Response Format (Pump → Host)

Responses come as notifications:

```
[Header] [Length] [Marker] [Payload...] [CRC16]
```

**Response Header:**
- `0x24` - Response header

**Response Markers:**
- `f8 e7` - Common response marker

**Examples:**

1. **Device Model Response**:
   ```
   24 1d f8 e7 07 19 53 43 41 4c 41 31 20 33 2d 34 35 20 31 78
   ├─ Header (0x24)
   ├─ Length (0x1d = 29 bytes)
   ├─ Marker (f8 e7)
   ├─ Subtype (07 19)
   ├─ ASCII: "SCALA1 3-45 1x"
   └─ (continues in next packet)
   ```
   Decoded: "SCALA1 3-45 1x230V 50Hz"

2. **Serial Number Response**:
   ```
   24 0d f8 e7 07 09 39 39 35 33 30 34 32 30 00 55 9e
   ├─ Header (0x24)
   ├─ Length (0x0d = 13 bytes)
   ├─ Marker (f8 e7)
   ├─ Subtype (07 09)
   ├─ ASCII: "99530420"
   └─ CRC16 (55 9e)
   ```

## Known Commands

### Device Information

| Command | Description | Example |
|---------|-------------|---------|
| `2705e7f80701015238` | Read model info | Returns "SCALA1..." |
| `2705e7f8070108c311` | Read serial number | Returns "99530420" |
| `2705e7f8070109d330` | Read device ID | Returns "00000815" |
| `2705e7f807010ae353` | Read model number | Returns "2405" |
| `2705e7f80701114009` | Read location | Returns "grendal" |
| `2705e7f80701325408` | Read firmware 1 | Returns "99545258V01..." |
| `2705e7f807013ad500` | Read firmware 2 | Returns "99545256V03..." |

### Status and Sensor Data

| Command | Description | Observed Data |
|---------|-------------|---------------|
| `2707e7f80a035e00044cb9` | Object 0x5E/0x0004 | One byte (`01`) |
| `2707e7f80a035b00a412a3` | Read sensor data | Multi-packet response |
| `2707e7f80a035d03e87c18` | Daily history | See usage statistics below |

### Control Commands

Confirmed on a SCALA1 by another owner:

| Command | Description | Reply |
|---------|-------------|-------|
| `2705e7f8038106e587` | START (class 3, id 6): pump enabled, runs when pressure is low | `03 00` ACK |
| `2705e7f8038105d5e4` | STOP (class 3, id 5): pump disabled | `03 00` ACK |
| `...03 82 07 06` | REMOTE (id 7) + START | `03 81 07`: id 7 unknown, rejected |

Status reply to `2707e7f80a035b00a412a3`: `24 16 f8 e7 0a 12 00 01 a4 03 00 00 0b S1 S2 ...`
- S1 `0x04` = disabled, S1 `0x40` = demand (pressure low / water drawn, stays set while disabled)
- S2 `& 0x03`: `3` motor running, `2` running down, `0` stopped
- Examples: `81 08` idle and enabled, `c1 0b` running, `c5 08` disabled with demand

### Usage statistics (class 10, object 0x5D)

Class 10 replies carry a 7 byte header `00 00|01 TT VV 00 00 LL` (`TT` = data type, `LL` =
payload length), then the payload. Objects longer than one frame continue in the next sub ids.
Decoded from three captures and checked against each other:

| Request | Object | Payload |
|---|---|---|
| `2707e7f80a035d0001454c` | Lifetime counters (type `f8`) | 7 big-endian uint32: `[0]` total starts, `[2]` total running seconds, `[6]` powered-on seconds (ticks once a second). `[1]`/`[3]` equalled yesterday's starts and seconds in the one capture; `[4]` (731) and `[5]` (18) are unknown, possibly energy. `[0]` and `[2]` match the sum of the monthly history. |
| `2707e7f80a035d03e87c18` | Daily history (type `a2`), pages `03e8`-`03ec` | uint32 midnight of today (pump clock), uint16 count (32), then 7 byte records: day index (0 = today), uint16 starts, uint32 running seconds |
| `2707e7f80a035d05dca069` | Monthly history (type `a2`), pages `05dc`-`05df` | Same layout, 25 records, index 0 = this month |

**No flow, power or speed.** The SCALA1 has no flow meter, and the Grundfos GO app never asks
for any measured value except unit family/type/version. Object `0x5E/0x0004` (electrical data
on the ALPHA HWR) returns a single byte on the SCALA1.

### Maximum runtime (class 10, object 0x57/0x00C8)

The pump's own overrun protection: when on, the pump stops and raises an alarm after running
continuously for longer than the limit. Captured while the owner changed it in the GO app
(20 min to 19 min, then off and on again); a later capture showed it on at 45 min.

| Frame | Meaning |
|---|---|
| `2707e7f80a035700c8cae8` | Read. Reply type `b9`, payload `[on 0/1] [uint16 limit, seconds]`, e.g. `01 04b0` = on, 20 min |
| `2710e7f80a8c5700c8 01b9010000 03 01 0474 71ed` | Set on, 1140 s (19 min). Data = object + `01 b9 01 00 00 03` + payload |
| `2405f8e70a0100aea2` | ACK (class 10, data `00`) |

Replies can lag: the integration and bridge wait up to 5 s for the ACK and read the value back
5 s after a change to confirm it. The range the pump accepts is not known (HA offers 1-240 min).

### Alarms, warnings and reset

| Frame | Meaning |
|---|---|
| `2707e7f80a03580000be9d` | Active alarms (0x58/0x0000). Reply type `e9`, payload big-endian uint16 codes, 0 = empty. `0000` = none |
| `2707e7f80a0358000b0ff6` | Active warnings (0x58/0x000B), same layout |
| `2705e7f8038102a503` | Reset alarm (class 3, command 2). Standard GENIBus, not yet confirmed on a SCALA1: expect `03 00` (OK) or `03 81 02` (unknown command) |

The event log (0x58/0x27D8 to 0x58/0x27FF, one entry per sub id, type `f4`) holds 11 byte entries
`[uint16 sequence] [uint16 code] [00 00] [01 raised / 02 cleared] [uint32 Unix time]`. On this
pump it shows code 57 (dry running) and code 245 (maximum runtime exceeded).

Code names (from the forum ESPHome controller, which took them from the ALPHA HWR project): 4 max
restarts, 21 too many starts per hour, 32 over voltage, 35 air in pump head, 40 low supply
voltage, 48 motor overload, 49 motor over current, 51 motor blocked, 57 dry running, 58 low flow,
59 no flow, 63/114 frost protection, 64-67/69 over temperature, 72/73 internal fault, 89/168
pressure sensor fault, 169 flow sensor fault, 206 water shortage, 207 water leakage, 210
overpressure, 215 pipe filling time out, 245 maximum runtime exceeded, 247 power on notice.

Other objects the app reads: `0x5E/0x0064` the pump clock (the app sets it on connect), `0x58/0x0072`,
`0x58/0x0078` and `0xCA/0x0009` settings the app writes back.

Older unknowns from the captures:

| Command | Description | Notes |
|---------|-------------|-------|
| `2708e7f802040094959667b8` | Unknown control | Response: ff390100 |
| `2708e7f802c4009495965400` | Unknown control | Response: 80808080 |

## Multi-Packet Responses

Long responses are split across multiple notification packets. Example:

```
Packet 1: 24 1c f8 e7 07 18 39 39 35 34 35 32 35 38 56 30 31 2e 30 30
Packet 2: 2e 30 32 2e 30 30 30 30 30 31 00 b7 92
```

Combined: "99545258V01.00.02.000001"

The packets share:
- Same subtype in first packet
- Continuation packets start directly with data (no header)
- Last packet contains CRC16

## CRC Calculation

The protocol uses CRC16 for message integrity. The exact polynomial needs to be determined through testing.

Observations:
- CRC is the last 2 bytes of each message
- Both commands and responses include CRC
- Byte order appears to be little-endian

## Data Types Observed

### Strings
- ASCII encoded
- Null-terminated (0x00)
- Examples: model, serial, firmware, location

### Numeric Values
- 32-bit integers (little-endian)
- 16-bit integers (little-endian)
- Timestamps (Unix epoch?)

### Status Flags
- Binary flags in response packets
- Exact meaning to be determined

## Timing

- Wait ~200ms between commands
- Wait ~1s for multi-part responses
- Notifications arrive asynchronously

## Connection

1. Scan for device by address or name
2. Connect to GATT server
3. Discover services and characteristics
4. Enable notifications on handle 0x0016
5. Send commands via Write (without response)
6. Receive data via notifications

## Notes for Developers

1. **Enable Notifications First**: Always enable notifications before sending commands
2. **Wait for Responses**: Some commands trigger multiple notification packets
3. **Parse Multi-Packet**: Handle responses that span multiple notification packets
4. **CRC Validation**: Implement CRC checking for message integrity
5. **Retry Logic**: Add retry for failed commands (Bluetooth can be unreliable)

## Unknown/TODO

- [ ] Exact CRC16 polynomial
- [ ] Complete command list
- [ ] Pump start/stop commands
- [ ] Speed control commands
- [ ] Pressure setpoint commands
- [ ] Alarm/error codes
- [x] Usage statistics (starts, running time). The SCALA1 reports no pressure, flow or temperature to the app.

## Capturing More Data

To extend this documentation:

1. **Enable Android Bluetooth HCI Snoop Log**:
   - Settings → Developer Options → Enable Bluetooth HCI snoop log

2. **Use Official App**: Perform actions in the Grundfos app

3. **Extract Log**:
   ```bash
   adb pull /data/misc/bluetooth/logs/btsnoop_hci.log
   ```

4. **Parse**:
   ```bash
   python3 parse_btsnoop.py
   ```

5. **Document**: Add findings to this file
