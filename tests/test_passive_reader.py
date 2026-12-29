"""Passive cache behavior and a receive-only serial lifecycle."""

from types import SimpleNamespace
from unittest.mock import Mock
from itertools import count

import pytest

from deye2mqtt.modbus_ivg_reader import ModbusIVGReader
from deye2mqtt.sensors import Sensor


@pytest.fixture
def reader():
    # Constructing the reader does not open a device.
    return ModbusIVGReader("synthetic-port")


@pytest.mark.parametrize("function,table", [(3, "holding"), (4, "input")])
def test_cache_requires_matching_request_and_response(reader, exchange, function, table):
    request, response = exchange([123, 456], function=function)
    reader._consume_stream(response)
    assert reader.get_u16(table, 100) is None
    reader._consume_stream(request + response)
    assert reader.get_u16(table, 100) == 123
    assert reader.get_u16(table, 101) == 456
    assert reader.get_u16("input" if table == "holding" else "holding", 100) is None


@pytest.mark.parametrize("split", range(1, 15))
def test_fragmented_exchange(reader, exchange, split):
    request, response = exchange([321])
    stream = request + response
    tail = reader._consume_stream(stream[:split])
    assert reader.read_holding_u16(100) is None
    reader._consume_stream(bytes(tail) + stream[split:])
    assert reader.read_holding_u16(100) == 321


def test_multiple_exchanges_and_noise(reader, exchange):
    first = exchange([123], address=100)
    second = exchange([456], address=200)
    reader._consume_stream(b"\xff\x00\x00" + b"".join(first + second))
    assert reader.read_holding_u16(100) == 123
    assert reader.read_holding_u16(200) == 456


@pytest.mark.parametrize("invalid", ["crc", "request_crc", "incomplete", "wrong_unit", "wrong_function", "wrong_count", "odd_bytes", "exception", "write"])
def test_invalid_traffic_cannot_produce_readings(reader, exchange, rtu_frame, invalid):
    request, response = exchange([123])
    if invalid == "crc":
        response = response[:-1] + bytes([response[-1] ^ 1])
    elif invalid == "request_crc":
        request = request[:-1] + bytes([request[-1] ^ 1])
    elif invalid == "incomplete":
        response = response[:-1]
    elif invalid == "wrong_unit":
        request, response = exchange([123], unit=2)
    elif invalid == "wrong_function":
        _, response = exchange([123], function=4)
    elif invalid == "wrong_count":
        _, response = exchange([123, 456])
    elif invalid == "odd_bytes":
        response = rtu_frame(bytes.fromhex("01 03 01 7b"))
    elif invalid == "exception":
        response = rtu_frame(bytes.fromhex("01 83 02"))
    elif invalid == "write":
        response = rtu_frame(bytes.fromhex("01 06 00 64 00 7b"))
    reader._consume_stream(request + response)
    assert reader.read_holding_u16(100) is None
    assert reader.read_sensor(Sensor("test", "Test", 100)) is None


def test_expired_request_is_not_correlated(reader, exchange, monkeypatch):
    clock = Mock(return_value=1000.0)
    monkeypatch.setattr("deye2mqtt.modbus_ivg_reader.time", SimpleNamespace(time=clock))
    request, response = exchange([123])
    reader._consume_stream(request)
    clock.return_value += reader.correlation_ttl_s + 1
    reader._consume_stream(response)
    assert reader.read_holding_u16(100) is None


@pytest.mark.parametrize("table,function", [("holding", 3), ("input", 4)])
@pytest.mark.parametrize("dtype,registers,expected", [
    ("u16", [0], 0), ("u16", [65534], 65534),
    ("s16", [32767], 32767), ("s16", [32768], -32768),
    ("s16", [65516], -20), ("u32", [1, 2], 65538),
    ("s32", [32768, 0], -2147483648),
])
def test_register_decoding(reader, exchange, table, function, dtype, registers, expected):
    reader._consume_stream(b"".join(exchange(registers, function=function)))
    sensor = Sensor("test", "Test", 100, table=table, dtype=dtype)
    assert reader.read_sensor(sensor) == expected


@pytest.mark.parametrize("options,expected", [
    ({"scale": 0.1, "offset": -100}, 23.4),
    ({"factor": 0.01}, 12.34), ({"divisor": 10}, 123.4),
    ({"divide": 100, "offset": 1}, 13.34),
    ({"scale": 2, "divisor": 10}, 2468),
])
def test_sensor_conversion_aliases(reader, exchange, options, expected):
    reader._consume_stream(b"".join(exchange([1234])))
    assert reader.read_sensor({"address": 100, "datatype": "uint16", **options}) == pytest.approx(expected)


def test_word_swap(reader, exchange):
    reader._consume_stream(b"".join(exchange([2, 1])))
    assert reader.read_sensor({"reg": 100, "encoding": "uint32", "swap_words": True}) == 65538


def test_missing_register_is_not_zero(reader):
    assert reader.read_holding_u16(100) is None
    assert reader.read_input_s32(100) is None


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Signed -1 is discarded as an unsigned sentinel")
def test_signed_minus_one_is_a_valid_reading(reader, exchange):
    reader._consume_stream(b"".join(exchange([65535])))
    assert reader.read_holding_s16(100) == -1


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Unsigned counter filter rejects valid negative s32")
def test_signed_small_negative_32_bit_value(reader, exchange):
    reader._consume_stream(b"".join(exchange([65535, 65516])))
    assert reader.read_holding_s32(100) == -20


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Stream tail contains already consumed frames")
def test_processed_frames_are_not_replayed(reader, exchange):
    tail = reader._consume_stream(b"".join(exchange([123])))
    before = reader.get_stats()["frames_ok"]
    reader._consume_stream(bytes(tail))
    assert reader.get_stats()["frames_ok"] == before


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Consumed request stays in the correlation queue")
def test_request_cannot_authorize_a_second_response(reader, exchange):
    request, response = exchange([123])
    reader._consume_stream(request + response)
    _, unsolicited = exchange([456])
    reader._consume_stream(unsolicited)
    assert reader.read_holding_u16(100) == 123


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Passive reader ignores serial options in config mapping")
def test_passive_serial_configuration_is_honored():
    reader = ModbusIVGReader({
        "port": "synthetic-port", "unit_id": 7, "baudrate": 19200, "timeout_s": 1,
    })
    assert (reader.unit_id, reader.baudrate, reader.timeout) == (7, 19200, 1)


def test_serial_lifecycle_never_transmits(reader, exchange, monkeypatch):
    request, response = exchange([123])
    chunks = [request[:3], request[3:] + response[:2], response[2:]]
    serial_port = Mock()
    serial_port.is_open = True
    serial_port.read.side_effect = lambda size: chunks.pop(0)
    serial_port.write.side_effect = AssertionError("Passive reader transmitted bytes")
    serial_port.writelines.side_effect = AssertionError("Passive reader transmitted lines")
    serial_port.send_break.side_effect = AssertionError("Passive reader sent a break")

    class Port:
        @property
        def in_waiting(self):
            return len(chunks[0]) if chunks else 0

        def __getattr__(self, name):
            return getattr(serial_port, name)

    monkeypatch.setattr("deye2mqtt.modbus_ivg_reader.serial.Serial", lambda **kw: Port())
    active = Mock(side_effect=AssertionError("Active Modbus client initialized"))
    monkeypatch.setattr("deye2mqtt.modbus_client.ModbusSerialClient", active)
    ticks = count(1000, 0.001)
    monkeypatch.setattr("deye2mqtt.modbus_ivg_reader.time", SimpleNamespace(
        time=lambda: next(ticks), sleep=lambda seconds: None,
    ))

    # Run the actual receive loop synchronously for deterministic lifecycle testing.
    class InlineThread:
        def __init__(self, target, **kwargs):
            self.target = target

        def start(self):
            self.target()

        def is_alive(self):
            return False

    monkeypatch.setattr("deye2mqtt.modbus_ivg_reader.threading", SimpleNamespace(Thread=InlineThread))
    stop_checks = count()
    assert reader.start(stop_cb=lambda: next(stop_checks) >= 100)
    assert reader.read_sensor(SimpleNamespace(register=100, scale=0.1)) == pytest.approx(12.3)
    reader.close()
    serial_port.close.assert_called_once()
    serial_port.write.assert_not_called()
    serial_port.writelines.assert_not_called()
    serial_port.send_break.assert_not_called()
    active.assert_not_called()
