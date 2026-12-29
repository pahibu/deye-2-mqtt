"""Synthetic RTU traffic shared by the protocol and passive-reader tests."""

import struct

import pytest

from deye2mqtt.modbus_rtu_decoder import crc16_modbus


@pytest.fixture
def rtu_frame():
    def build(body):
        return body + crc16_modbus(body).to_bytes(2, "little")

    return build


@pytest.fixture
def exchange(rtu_frame):
    def build(registers, *, address=100, unit=1, function=3):
        request = rtu_frame(struct.pack(">BBHH", unit, function, address, len(registers)))
        payload = b"".join(struct.pack(">H", value) for value in registers)
        response = rtu_frame(bytes([unit, function, len(payload)]) + payload)
        return request, response

    return build
