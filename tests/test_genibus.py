"""Tests for GENIBus framing, using frames from real btsnoop captures."""

import importlib.util
import pathlib
import sys

_path = pathlib.Path(__file__).parents[1] / "custom_components/grundfos_bluetooth/genibus.py"
_spec = importlib.util.spec_from_file_location("genibus", _path)
genibus = importlib.util.module_from_spec(_spec)
sys.modules["genibus"] = genibus
_spec.loader.exec_module(genibus)


def test_connect_request_matches_app():
    assert genibus.connect_request().hex() == "2707fff802039495964f91"


def test_keep_alive_matches_app():
    assert genibus.keep_alive(0xE7).hex() == "2707e7f802c396959416c1"


def test_read_ascii_matches_app():
    assert genibus.read_ascii(0xE7, 0x01).hex() == "2705e7f80701015238"
    assert genibus.read_ascii(0xE7, 0x11).hex() == "2705e7f80701114009"
    assert genibus.read_ascii(0xE7, 0x3A).hex() == "2705e7f807013ad500"


def test_parse_connect_reply():
    frame = genibus.parse_frame(bytes.fromhex("2407f8e7020339010041cf"))
    assert frame.is_reply
    assert frame.src == 0xE7 and frame.dest == 0xF8
    assert frame.apdus[0].klass == genibus.CLASS_MEASURED
    assert frame.apdus[0].data == bytes([0x39, 0x01, 0x00])


def test_assemble_split_reply():
    asm = genibus.FrameAssembler()
    assert asm.feed(bytes.fromhex("241df8e707195343414c413120332d3435203178")) == []
    frames = asm.feed(bytes.fromhex("32333056203530487a20003ba1"))
    assert len(frames) == 1
    frame = genibus.parse_frame(frames[0])
    assert genibus.decode_ascii(frame.apdus[0].data) == "SCALA1 3-45 1x230V 50Hz"


def test_bad_crc_rejected():
    import pytest

    with pytest.raises(ValueError):
        genibus.parse_frame(bytes.fromhex("2407f8e7020339010041ce"))


def test_start_stop_frames_match_confirmed():
    # Frames confirmed working on a SCALA1 by another owner
    assert genibus.command(0xE7, genibus.CMD_START).hex() == "2705e7f8038106e587"
    assert genibus.command(0xE7, genibus.CMD_STOP).hex() == "2705e7f8038105d5e4"


def test_status_request_matches_app():
    assert genibus.status_request(0xE7).hex() == "2707e7f80a035b00a412a3"


def _status(s1_s2: str):
    asm = genibus.FrameAssembler()
    head = "2416f8e70a120001a40300000b" + s1_s2 + "0000000000"
    # pad to the declared length (0x16 + 4 bytes) like the real reply
    raw = bytes.fromhex(head) + bytes(4)
    raw += genibus.crc16(raw[1:]).to_bytes(2, "big")
    (frame,) = asm.feed(raw)
    return genibus.parse_status(genibus.parse_frame(frame))


def test_status_from_capture():
    # Real reply from the capture: idle, enabled
    asm = genibus.FrameAssembler()
    asm.feed(bytes.fromhex("2416f8e70a120001a40300000b81080000000000"))
    (frame,) = asm.feed(bytes.fromhex("00000000fa90"))
    st = genibus.parse_status(genibus.parse_frame(frame))
    assert st.enabled and not st.demand and not st.running


def test_status_bits():
    st = _status("c10b")
    assert st.enabled and st.demand and st.running
    st = _status("c508")
    assert not st.enabled and st.demand and not st.running
    st = _status("810a")
    assert st.running_down and not st.running


def test_command_ack():
    frame = genibus.parse_frame(genibus.build_frame(0xF8, [genibus.Apdu(3, 0)]))
    assert genibus.is_ack(frame, genibus.CLASS_COMMAND)


def test_status_accepts_other_byte_before_a4() -> None:
    # Only the 0xA4 sub id is checked, like the forum ESPHome controller.
    apdu = genibus.Apdu(genibus.CLASS_DATA_OBJECT, 0, bytes.fromhex("005ba40300000b4003"))
    frame = genibus.build_frame(0xF8, [apdu], 0xE7)
    st = genibus.parse_status(genibus.parse_frame(frame))
    assert st is not None and st.enabled and st.demand and st.running


def test_request_class() -> None:
    assert genibus.request_class(genibus.command(0xE7, genibus.CMD_START)) == genibus.CLASS_COMMAND
    assert genibus.request_class(genibus.status_request(0xE7)) == genibus.CLASS_DATA_OBJECT


# Real replies from the 2025-12-13 btsnoop capture
COUNTERS_REPLY = (
    "2427f8e70a230000f80200001c000005d90000000500026b54000004a5000002db0000001201e34d8d927e"
)
DAILY_REPLY = (
    "2439f8e70a350001a2010000e6693cac80002000000000000000010005000004a502000b0000014b"
    "030000000000000400000000000005000100004df3"
)


def _frame(hexstr: str):
    (raw,) = genibus.FrameAssembler().feed(bytes.fromhex(hexstr))
    return genibus.parse_frame(raw)


def test_usage_requests_match_app():
    assert (
        genibus.data_object_request(0xE7, genibus.COUNTERS_OBJECT).hex() == "2707e7f80a035d0001454c"
    )
    assert genibus.data_object_request(0xE7, genibus.DAILY_OBJECT).hex() == "2707e7f80a035d03e87c18"


def test_counters_from_capture():
    c = genibus.parse_counters(_frame(COUNTERS_REPLY))
    assert c.total_starts == 1497
    assert c.total_running_seconds == 158548
    assert c.powered_on_seconds == 31673741
    assert c.raw[4:6] == [731, 18]


def test_daily_from_capture():
    d = genibus.parse_daily(_frame(DAILY_REPLY))
    assert d.day_start == 0x693CAC80  # 2025-12-13 00:00 UTC
    assert (d.starts_today, d.running_seconds_today) == (0, 0)
    assert (d.starts_yesterday, d.running_seconds_yesterday) == (5, 1189)


def test_usage_parsers_skip_other_replies():
    status = _frame("2416f8e70a120001a40300000b8108000000000000000000fa90")
    assert genibus.parse_counters(status) is None
    assert genibus.parse_daily(status) is None
    assert genibus.parse_daily(_frame(COUNTERS_REPLY)) is None
    assert genibus.parse_counters(_frame(DAILY_REPLY)) is None


def test_max_runtime_set_frames_match_app():
    # Frames the GO app sent while the owner toggled the setting (19 min)
    assert (
        genibus.set_max_runtime(0xE7, True, 1140).hex()
        == "2710e7f80a8c5700c801b90100000301047471ed"
    )
    assert (
        genibus.set_max_runtime(0xE7, False, 1140).hex()
        == "2710e7f80a8c5700c801b90100000300047446dd"
    )


def test_max_runtime_from_capture():
    assert (
        genibus.data_object_request(0xE7, genibus.MAX_RUNTIME_OBJECT).hex()
        == "2707e7f80a035700c8cae8"
    )
    on20 = genibus.parse_max_runtime(_frame("240ef8e70a0a0001b9010000030104b0ed0a"))
    assert (on20.enabled, on20.seconds) == (True, 1200)
    off19 = genibus.parse_max_runtime(_frame("240ef8e70a0a0001b90100000300047443f2"))
    assert (off19.enabled, off19.seconds) == (False, 1140)
    on45 = genibus.parse_max_runtime(_frame("240ef8e70a0a0001b901000003010a8c39da"))
    assert (on45.enabled, on45.seconds) == (True, 2700)
    assert genibus.parse_max_runtime(_frame(COUNTERS_REPLY)) is None


def test_data_object_ack():
    assert genibus.is_data_object_ack(_frame("2405f8e70a0100aea2"))
    assert not genibus.is_data_object_ack(_frame("240ef8e70a0a0001b9010000030104b0ed0a"))


def test_alarm_requests_match_app():
    assert (
        genibus.data_object_request(0xE7, genibus.ALARMS_OBJECT).hex() == "2707e7f80a03580000be9d"
    )
    assert (
        genibus.data_object_request(0xE7, genibus.WARNINGS_OBJECT).hex() == "2707e7f80a0358000b0ff6"
    )
    assert genibus.command(0xE7, genibus.CMD_RESET_ALARM).hex() == "2705e7f8038102a503"


def test_no_alarms_from_capture():
    assert genibus.parse_alarm_codes(_frame("240df8e70a090000e9010000020000ca1a")) == []
    assert genibus.parse_alarm_codes(_frame(COUNTERS_REPLY)) is None


def _alarm_reply(payload: bytes) -> str:
    data = bytes([0, 0, 0xE9, 1, 0, 0, len(payload)]) + payload
    body = bytes([0xF8, 0xE7, 0x0A, len(data)]) + data
    head = bytes([len(body)]) + body
    return (b"\x24" + head + genibus.crc16(head).to_bytes(2, "big")).hex()


def test_alarm_codes_and_names():
    codes = genibus.parse_alarm_codes(_frame(_alarm_reply(bytes.fromhex("00f5003900000000"))))
    assert codes == [245, 57]
    assert [genibus.alarm_name(c) for c in codes] == ["Maximum runtime exceeded", "Dry running"]
    assert genibus.alarm_name(999) == "Code 999"


def test_reset_ack_and_reject():
    assert genibus.is_ack(
        _frame(
            "2404f8e70300" + genibus.crc16(bytes.fromhex("04f8e70300")).to_bytes(2, "big").hex()
        ),
        3,
    )
    reject = bytes.fromhex("05f8e7038107")
    assert not genibus.is_ack(
        _frame("24" + reject.hex() + genibus.crc16(reject).to_bytes(2, "big").hex()), 3
    )


# --- Repeated notifications (Home Assistant log, 2026-12-13) ---------------
# Each poll logged the same reply dropped several times, e.g. three times
# "2416f8e70a120001a40300000b810800000000002416f8e70a12: CRC mismatch".
# That is exactly what happens when every BLE notification is delivered six
# times (old Bluetooth clients still subscribed): the length byte then cuts a
# "frame" out of the first packet and a copy of itself.
STATUS_PART_1 = bytes.fromhex("2416f8e70a120001a40300000b81080000000000")
STATUS_PART_2 = bytes.fromhex("00000000fa90")


def _feed_repeated(asm, chunks, times):
    frames = []
    for chunk in chunks:
        for _ in range(times):
            frames += asm.feed(chunk)
    return frames


def test_repeated_notifications_still_give_the_reply():
    for times in (2, 3, 6):
        asm = genibus.FrameAssembler()
        frames = _feed_repeated(asm, [STATUS_PART_1, STATUS_PART_2], times)
        assert frames == [STATUS_PART_1 + STATUS_PART_2], times
        st = genibus.parse_status(genibus.parse_frame(frames[0]))
        assert st.enabled and not st.running


def test_logged_bad_frames_are_never_returned():
    # The exact byte runs from the log: none is a good frame on its own.
    logged = [
        "2416f8e70a120001a40300000b810800000000002416f8e70a12",
        "2427f8e70a230000f80200001c000008ad0000002427f8e70a230000f80200001c000008ad0000002427f8",
        "2439f8e70a350001a2010000e66b1de0000020002439f8e70a350001a2010000e66b1de000002000"
        "0000000000000100090000065c0200000000000000",
        "2439f8e70a350001a2010000e66b1de0000020002439f8e70a350001a2010000e66b1de000002000"
        "2439f8e70a350001a2010000e66b1de00000200024",
        "2703c27f070003",
        "2703c27f7c41c6",
    ]
    for hexstr in logged:
        asm = genibus.FrameAssembler()
        assert asm.feed(bytes.fromhex(hexstr)) == [], hexstr


def test_start_byte_inside_data_does_not_hide_the_next_reply():
    # "2703c27f7c41c6" in the log is the tail of the counters reply (powered
    # on seconds 0x03c27f7c + CRC) read as a frame because 0x27 is also the
    # request start byte. Junk like that, or a start byte promising a long
    # frame, must not block the next good reply.
    asm = genibus.FrameAssembler()
    assert asm.feed(bytes.fromhex("2703c27f7c41c6")) == []
    assert asm.feed(bytes.fromhex("27f8e70a23")) == []  # "frame" of 252 bytes
    frames = asm.feed(STATUS_PART_1) + asm.feed(STATUS_PART_2)
    assert frames == [STATUS_PART_1 + STATUS_PART_2]


def test_two_replies_in_one_notification():
    connect_reply = bytes.fromhex("2407f8e7020339010041cf")
    asm = genibus.FrameAssembler()
    frames = asm.feed(connect_reply + STATUS_PART_1) + asm.feed(STATUS_PART_2)
    assert frames == [connect_reply, STATUS_PART_1 + STATUS_PART_2]


def test_buffer_does_not_grow_without_bound():
    asm = genibus.FrameAssembler()
    for _ in range(100):
        asm.feed(STATUS_PART_1)
    assert len(asm._buf) <= genibus.MAX_BUFFER_LEN
    assert asm.feed(STATUS_PART_1 + STATUS_PART_2) == [STATUS_PART_1 + STATUS_PART_2]
