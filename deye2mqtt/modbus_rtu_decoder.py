

"""modbus_rtu_decoder.py

Streaming Modbus RTU frame decoder.

- Input: raw bytes from a serial line (may contain partial frames, noise, concatenated frames)
- Output: validated Modbus RTU frames (CRC-checked)

This module is intentionally protocol-level only. It does not interpret register maps.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Optional


# Modbus RTU: address(1) + function(1) + data(N) + crc(2)
_MIN_FRAME_LEN = 4
_MAX_FRAME_LEN_DEFAULT = 256


@dataclass(frozen=True, slots=True)
class RTUFrame:
    address: int
    function: int
    payload: bytes
    crc: int
    raw: bytes

    @property
    def is_exception(self) -> bool:
        return (self.function & 0x80) != 0

    @property
    def exception_code(self) -> Optional[int]:
        if not self.is_exception or len(self.payload) < 1:
            return None
        return self.payload[0]


def crc16_modbus(data: bytes) -> int:
    """Return Modbus CRC16 for `data` (low byte first on the wire)."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def _u16_le(b0: int, b1: int) -> int:
    return (b1 << 8) | b0


def _looks_like_modbus_header(addr: int, func: int) -> bool:
    # Address 1..247 are valid for RTU slaves; 0 is broadcast, 248-255 reserved.
    if addr == 0 or addr > 247:
        return False

    # Function 1..127 are valid; exceptions are function|0x80.
    f = func & 0x7F
    if f == 0 or f > 127:
        return False

    return True


class ModbusRTUDecoder:
    """Incremental RTU decoder.

    Feed bytes via `feed()`; validated frames are returned in-order.
    """

    def __init__(
        self,
        *,
        max_frame_len: int = _MAX_FRAME_LEN_DEFAULT,
        max_buffer_len: int = 4096,
    ):
        if max_frame_len < _MIN_FRAME_LEN:
            raise ValueError("max_frame_len too small")
        self._max_frame_len = int(max_frame_len)
        self._max_buffer_len = int(max_buffer_len)
        self._buf = bytearray()

    def reset(self) -> None:
        self._buf.clear()

    def feed(self, chunk: bytes | bytearray | memoryview) -> List[RTUFrame]:
        if not chunk:
            return []

        self._buf.extend(chunk)

        # Prevent unbounded growth if the line is noisy.
        if len(self._buf) > self._max_buffer_len:
            keep = self._max_buffer_len // 2
            self._buf = self._buf[-keep:]

        frames: List[RTUFrame] = []

        while True:
            f = self._extract_one()
            if f is None:
                break
            frames.append(f)

        return frames

    def iter_frames(self, chunks: Iterable[bytes]) -> Iterable[RTUFrame]:
        for c in chunks:
            for f in self.feed(c):
                yield f

    def _extract_one(self) -> Optional[RTUFrame]:
        buf = self._buf
        n = len(buf)
        if n < _MIN_FRAME_LEN:
            return None

        # Strategy:
        # - Find the earliest start index that can begin a valid frame header.
        # - For that start, scan possible end positions and validate CRC.
        # - If found: cut the frame from buffer and return it.
        # - If not found: drop one byte and retry (resync).

        start = 0
        while start <= n - _MIN_FRAME_LEN:
            addr = buf[start]
            func = buf[start + 1]
            if not _looks_like_modbus_header(addr, func):
                start += 1
                continue

            max_end = min(n, start + self._max_frame_len)

            # We need at least 2 bytes of CRC at the end.
            # `end` is exclusive index.
            for end in range(start + _MIN_FRAME_LEN, max_end + 1):
                frame = bytes(buf[start:end])
                if len(frame) < _MIN_FRAME_LEN:
                    continue

                # Validate CRC: last two bytes are CRC low, high.
                crc_wire = _u16_le(frame[-2], frame[-1])
                crc_calc = crc16_modbus(frame[:-2])
                if crc_wire != crc_calc:
                    continue

                # CRC matched: accept.
                payload = frame[2:-2]
                f = RTUFrame(
                    address=addr,
                    function=func,
                    payload=payload,
                    crc=crc_wire,
                    raw=frame,
                )

                # Remove consumed bytes from buffer.
                del buf[:end]
                return f

            # Header looked plausible but no valid CRC for any end yet.
            # If we might be missing bytes, stop and wait for more.
            if n - start < self._max_frame_len and start == 0:
                return None

            # Otherwise, resync by skipping this start byte.
            start += 1

        # No header matched; drop some bytes (leave a small tail in case we cut mid-frame).
        if n > 0:
            del buf[: max(1, n - (_MIN_FRAME_LEN - 1))]

        return None


def decode_rtu_frames(data: bytes, *, max_frame_len: int = _MAX_FRAME_LEN_DEFAULT) -> List[RTUFrame]:
    """Decode all RTU frames from `data` in one shot (CRC-validated)."""
    dec = ModbusRTUDecoder(max_frame_len=max_frame_len)
    return dec.feed(data)