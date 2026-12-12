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
