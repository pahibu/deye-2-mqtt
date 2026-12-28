"""Protocol tests; no serial device, inverter or MQTT broker is involved."""

import pytest

from deye2mqtt.modbus_rtu_decoder import (
    ModbusRTUDecoder,
    crc16_modbus,
    decode_rtu_frames,
)


def test_crc_known_wire_vector():
    # Independent reference vector, including the low-byte-first wire CRC.
    frame = bytes.fromhex("01 03 00 00 00 0a c5 cd")
    assert crc16_modbus(frame[:-2]) == 0xCDC5
    assert decode_rtu_frames(frame)[0].raw == frame


@pytest.mark.parametrize("function", [3, 4])
def test_request_and_response_in_one_stream(exchange, function):
    request, response = exchange([0, 32768, 65534], function=function)
    frames = decode_rtu_frames(request + response)
    assert [frame.raw for frame in frames] == [request, response]
    assert [(frame.address, frame.function) for frame in frames] == [(1, function)] * 2
    assert frames[1].payload == bytes.fromhex("06 0000 8000 fffe")


@pytest.mark.parametrize("split", range(1, 8))
def test_fragmented_frame_at_every_boundary(split):
    frame = bytes.fromhex("01 03 00 00 00 0a c5 cd")
    decoder = ModbusRTUDecoder()
    assert decoder.feed(frame[:split]) == []
    assert [item.raw for item in decoder.feed(memoryview(frame[split:]))] == [frame]
    assert decoder.feed(b"") == []


def test_bytewise_stream_and_reset(exchange):
    request, response = exchange([123])
    decoder = ModbusRTUDecoder()
    assert [f.raw for f in decoder.iter_frames(bytes([b]) for b in request + response)] == [
        request, response,
    ]
    assert decoder.feed(request[:4]) == []
    decoder.reset()
    assert [f.raw for f in decoder.feed(response)] == [response]


@pytest.mark.parametrize("data", [b"", b"\x01", b"\x01\x03", b"\x01\x03\x02\x00"])
def test_incomplete_frames_are_not_emitted(data):
    assert decode_rtu_frames(data) == []


@pytest.mark.parametrize("offset", range(8))
def test_corrupt_frame_is_not_emitted(offset):
    frame = bytearray.fromhex("01 03 00 00 00 0a c5 cd")
    frame[offset] ^= 0x01
    assert decode_rtu_frames(frame) == []


def test_exception_response(rtu_frame):
    frame = decode_rtu_frames(rtu_frame(bytes.fromhex("01 83 02")))[0]
    assert frame.is_exception
    assert frame.exception_code == 2


@pytest.mark.parametrize("unit", [0, 248, 255])
def test_reserved_or_broadcast_addresses_are_ignored(rtu_frame, unit):
    assert decode_rtu_frames(rtu_frame(bytes([unit, 3, 2, 0, 1]))) == []


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Plausible noise header blocks later valid frames")
def test_resynchronize_after_corrupt_frame(exchange):
    request, response = exchange([123])
    corrupt = request[:-1] + bytes([request[-1] ^ 1])
    assert [f.raw for f in decode_rtu_frames(corrupt + response)] == [response]
