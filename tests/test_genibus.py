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
