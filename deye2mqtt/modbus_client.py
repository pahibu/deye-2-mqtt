"""
modbus_client.py

Low-level Modbus RTU client for Deye inverters.
Responsible only for:
- opening Modbus connection
- reading registers (holding + input)
- converting raw registers to scaled Python values
- returning Python-native values (no MQTT, no HA logic)

"""

from __future__ import annotations

from typing import Any, Dict, Optional, Union
import contextlib
import logging
import threading
import time

from pymodbus.client import ModbusSerialClient

logger = logging.getLogger(__name__)

PortLike = Union[str, Dict[str, Any]]


class ModbusClient:
    """
    Notes about robustness for RTU/RS485 on Linux + USB adapters:

    - "Cleanup recv buffer before send" and "request ask for id=1 but got id=XYZ"
      typically mean stray bytes are sitting in RX (late response, partial frame,
      adapter local-echo, or noise). To mitigate, we:
        * serialize I/O with a lock
        * enforce a silent interval between requests (RTU framing)
        * drain RX before each request (best-effort)
        * on transport/timeout errors, flush RX/TX and briefly backoff
    - We avoid passing optional kwargs to ModbusSerialClient that vary across
      pymodbus versions (e.g., method/exclusive).
    """

    def __init__(
        self,
        port: PortLike,
        baudrate: int = 9600,
        unit_id: int = 1,
        parity: str = "N",
        stopbits: int = 1,
        bytesize: int = 8,
        timeout: float = 2.0,
    ):
        self.port = self._normalize_port(port)
        self.baudrate = int(baudrate)
        self.unit_id = int(unit_id)
        self.parity = str(parity)
        self.stopbits = int(stopbits)
        self.bytesize = int(bytesize)
        self.timeout = float(timeout)

        self._client: Optional[ModbusSerialClient] = None

        # Serialize Modbus RTU I/O.
        self._io_lock = threading.Lock()

        # RTU framing: enforce minimum silent interval between requests.
        # (3.5 chars is the spec; we use a conservative fixed value.)
        self._min_silent_interval_s: float = 0.12
        self._last_request_ts: float = 0.0

        # Error handling / resync
        self._needs_flush: bool = False
        self._consecutive_errors: int = 0
        self._max_consecutive_errors_before_reconnect: int = 5
        # Avoid reconnect storms on noisy lines: reconnect at most once per cooldown.
        self._reconnect_cooldown_s: float = 15.0
        self._last_reconnect_ts: float = 0.0
        self._reconnect_attempts: int = 0
        self._last_success_ts: float = 0.0

    # ------------------------------------------------------------------
    # Connection handling
    # ------------------------------------------------------------------
    @staticmethod
    def _normalize_port(port: PortLike) -> str:
        if isinstance(port, str):
            return port
        if isinstance(port, dict):
            for k in ("port", "device", "path", "serial_port", "dev"):
                v = port.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        raise TypeError(f'"port" must be a string or dict with a port-like key, got {type(port)}')

    def is_connected(self) -> bool:
        c = self._client
        try:
            return bool(c) and bool(getattr(c, "connected", False))
        except Exception:
            return False

    def connect(self) -> bool:
        if self.is_connected():
            return True

        self.close()

        logger.info(
            "Connecting Modbus RTU: port=%s baud=%s unit=%s",
            self.port,
            self.baudrate,
            self.unit_id,
        )

        # Keep kwargs conservative for pymodbus 3.11.x.
        self._client = ModbusSerialClient(
            port=self.port,
            baudrate=self.baudrate,
            parity=self.parity,
            stopbits=self.stopbits,
            bytesize=self.bytesize,
            timeout=self.timeout,
        )

        ok = False
        try:
            ok = bool(self._client.connect())
        except Exception as exc:
            logger.warning("Modbus connect failed: %s", exc)
            ok = False

        if ok:
            self._consecutive_errors = 0
            self._needs_flush = False
            self._flush_serial_buffers(settle_s=0.08)
            return True

        self.close()
        return False

    def close(self) -> None:
        if self._client:
            with contextlib.suppress(Exception):
                self._client.close()
        self._client = None

    def _serial(self):
        c = self._client
        if not c:
            return None
        return getattr(c, "socket", None)

    def _flush_serial_buffers(self, *, settle_s: float = 0.04) -> None:
        ser = self._serial()
        if not ser:
            return

        if settle_s > 0:
            time.sleep(settle_s)

        with contextlib.suppress(Exception):
            if hasattr(ser, "reset_input_buffer"):
                ser.reset_input_buffer()
            if hasattr(ser, "reset_output_buffer"):
                ser.reset_output_buffer()

        with contextlib.suppress(Exception):
            if hasattr(ser, "flushInput"):
                ser.flushInput()
            if hasattr(ser, "flushOutput"):
                ser.flushOutput()

    def _drain_rx(self, *, max_bytes: int = 4096, settle_s: float = 0.02, max_loops: int = 8) -> int:
        """
        Best-effort drain of any pending RX bytes.
        Returns number of bytes drained.
        """
        ser = self._serial()
        if not ser:
            return 0

        if settle_s > 0:
            time.sleep(settle_s)

        drained_total = 0
        for _ in range(max_loops):
            try:
                in_waiting = int(getattr(ser, "in_waiting", 0) or 0)
            except Exception:
                break

            if in_waiting <= 0:
                break

            try:
                to_read = min(in_waiting, max_bytes)
                data = ser.read(to_read)
                drained = len(data) if data else 0
            except Exception:
                break

            drained_total += drained
            if drained <= 0:
                break

            time.sleep(0.005)

        return drained_total

    def _ensure_client(self) -> ModbusSerialClient:
        if not self._client:
            raise RuntimeError("Modbus client not connected")
        return self._client

    def _maybe_reconnect_after_errors(self) -> None:
        """Reconnect when we see a burst of transport errors.

        Important: do NOT reconnect in a tight loop. On RS485 this can create
        even more garbage on the line and make recovery harder.
        """
        if self._consecutive_errors < self._max_consecutive_errors_before_reconnect:
            return

        now = time.time()

        # prevent reconnect storms
        if (now - self._last_reconnect_ts) < self._reconnect_cooldown_s:
            return

        self._last_reconnect_ts = now
        self._reconnect_attempts += 1

        # small exponential backoff (capped)
        backoff = min(5.0, 0.2 * (2 ** min(self._reconnect_attempts, 4)))

        logger.warning(
            "Too many Modbus errors (%s), reconnecting (backoff %.1fs)...",
            self._consecutive_errors,
            backoff,
        )

        self._needs_flush = True

        # reset counter so we can observe whether reconnect helped
        self._consecutive_errors = 0

        try:
            self.close()
        except Exception:
            pass

        time.sleep(backoff)

        try:
            self.connect()
        except Exception:
            # next caller will try again later
            pass


    def _call_read(self, fn_name: str, address: int, count: int):
        """
        Call pymodbus read_*_registers.
        We keep calling convention simple for pymodbus 3.x:
          read_*(address, count=COUNT, device_id=UNIT)
        """
        client = self._ensure_client()
        fn = getattr(client, fn_name)

        with self._io_lock:
            # If we previously saw an error, flush hard once before next request.
            if self._needs_flush:
                self._flush_serial_buffers(settle_s=0.06)
                self._needs_flush = False
                time.sleep(self._min_silent_interval_s)
            else:
                # Drain lingering bytes to avoid "Cleanup recv buffer..." and ID mismatches.
                self._drain_rx(settle_s=0.03)

            # Enforce minimum silent interval (RTU framing).
            now = time.time()
            dt = now - self._last_request_ts
            if dt < self._min_silent_interval_s:
                time.sleep(self._min_silent_interval_s - dt)

            try:
                self._last_request_ts = time.time()
                resp = fn(address, count=count, device_id=self.unit_id)

                # If pymodbus returns an error response, treat as None.
                if resp is not None and hasattr(resp, "isError") and callable(resp.isError):
                    if resp.isError():
                        self._consecutive_errors += 1
                        self._needs_flush = True
                        self._maybe_reconnect_after_errors()
                        return None

                # Drain again: some adapters echo TX or leave trailing bytes.
                self._drain_rx(settle_s=0.01)

                self._consecutive_errors = 0
                return resp

            except TypeError:
                # pymodbus < 3.10 uses `slave=` instead of `device_id=`; retry once.
                try:
                    self._last_request_ts = time.time()
                    resp = fn(address, count=count, slave=self.unit_id)
                    if resp is not None and hasattr(resp, "isError") and callable(resp.isError) and resp.isError():
                        self._consecutive_errors += 1
                        self._needs_flush = True
                        self._maybe_reconnect_after_errors()
                        return None
                    self._drain_rx(settle_s=0.01)
                    self._consecutive_errors = 0
                    return resp
                except Exception as exc:
                    self._consecutive_errors += 1
                    self._needs_flush = True
                    self._maybe_reconnect_after_errors()
                    logger.debug("Modbus read failed (%s @%s): %s", fn_name, address, exc)
                    return None

            except Exception as exc:
                self._consecutive_errors += 1
                self._needs_flush = True
                self._maybe_reconnect_after_errors()
                logger.debug("Modbus read failed (%s @%s): %s", fn_name, address, exc)
                return None

    def _read_holding(self, address: int, count: int):
        return self._call_read("read_holding_registers", address, count)

    def _read_input(self, address: int, count: int):
        return self._call_read("read_input_registers", address, count)

    # ------------------------------------------------------------------
    # Conversions
    # ------------------------------------------------------------------
    @staticmethod
    def _to_s16(raw: int) -> int:
        return raw - 0x10000 if raw & 0x8000 else raw

    @staticmethod
    def _to_s32(raw: int) -> int:
        return raw - 0x100000000 if raw & 0x80000000 else raw

    @staticmethod
    def _is_invalid_u16(raw: int) -> bool:
        return (raw & 0xFFFF) == 0xFFFF

    @staticmethod
    def _is_invalid_u32(high: int, low: int) -> bool:
        h = high & 0xFFFF
        low_word = low & 0xFFFF
        return (h == 0xFFFF and low_word == 0xFFFF) or (h == 0xFFFF) or (low_word == 0xFFFF)

    @staticmethod
    def _u32_from_regs(high: int, low: int, *, word_swap: bool = False) -> int:
        if word_swap:
            high, low = low, high
        return ((high & 0xFFFF) << 16) | (low & 0xFFFF)

    # ------------------------------------------------------------------
    # Holding registers
    # ------------------------------------------------------------------
    def read_holding_u16(self, address: int) -> Optional[int]:
        resp = self._read_holding(address, 1)
        try:
            if not resp or not getattr(resp, "registers", None):
                return None
            v = resp.registers[0]
            return None if self._is_invalid_u16(v) else int(v)
        except Exception:
            self._needs_flush = True
            return None

    def read_holding_s16(self, address: int) -> Optional[int]:
        raw = self.read_holding_u16(address)
        return None if raw is None else self._to_s16(raw)

    def read_holding_u32(self, address: int, *, word_swap: bool = False) -> Optional[int]:
        resp = self._read_holding(address, 2)
        try:
            regs = getattr(resp, "registers", None) if resp else None
            if not regs or len(regs) < 2:
                return None
            high, low = regs[0], regs[1]
            if self._is_invalid_u32(high, low):
                return None
            value = self._u32_from_regs(high, low, word_swap=word_swap)
            # Filter obviously bogus counters like 0xFFxxxxxx
            if value >= 0xFF000000:
                return None
            return int(value)
        except Exception:
            self._needs_flush = True
            return None

    def read_holding_s32(self, address: int, *, word_swap: bool = False) -> Optional[int]:
        raw = self.read_holding_u32(address, word_swap=word_swap)
        return None if raw is None else self._to_s32(raw)

    # ------------------------------------------------------------------
    # Input registers
    # ------------------------------------------------------------------
    def read_input_u16(self, address: int) -> Optional[int]:
        resp = self._read_input(address, 1)
        try:
            if not resp or not getattr(resp, "registers", None):
                return None
            v = resp.registers[0]
            return None if self._is_invalid_u16(v) else int(v)
        except Exception:
            self._needs_flush = True
            return None

    def read_input_s16(self, address: int) -> Optional[int]:
        raw = self.read_input_u16(address)
        return None if raw is None else self._to_s16(raw)

    def read_input_u32(self, address: int, *, word_swap: bool = False) -> Optional[int]:
        resp = self._read_input(address, 2)
        try:
            regs = getattr(resp, "registers", None) if resp else None
            if not regs or len(regs) < 2:
                return None
            high, low = regs[0], regs[1]
            if self._is_invalid_u32(high, low):
                return None
            value = self._u32_from_regs(high, low, word_swap=word_swap)
            if value >= 0xFF000000:
                return None
            return int(value)
        except Exception:
            self._needs_flush = True
            return None

    def read_input_s32(self, address: int, *, word_swap: bool = False) -> Optional[int]:
        raw = self.read_input_u32(address, word_swap=word_swap)
        return None if raw is None else self._to_s32(raw)

    # ------------------------------------------------------------------
    # Generic sensor read (used by runner)
    # ------------------------------------------------------------------
    def read_sensor(self, sensor: Any) -> Optional[float]:
        """
        Read a sensor definition (dataclass or dict-like), return scaled float.
        Expected fields (various aliases supported):
          - register/address/reg
          - table: 'holding' or 'input'
          - dtype: u16/s16/u32/s32
          - scale/factor/divisor, offset
        """

        def g(obj: Any, *keys: str, default=None):
            if isinstance(obj, dict):
                for k in keys:
                    if k in obj:
                        return obj[k]
                return default
            for k in keys:
                if hasattr(obj, k):
                    return getattr(obj, k)
            return default

        address = int(g(sensor, "register", "address", "reg"))
        table = str(g(sensor, "table", "register_type", "type", default="holding")).lower()
        dtype = str(g(sensor, "dtype", "datatype", "encoding", default="u16")).lower().strip()

        dtype = {
            "uint16": "u16",
            "int16": "s16",
            "uint32": "u32",
            "int32": "s32",
        }.get(dtype, dtype)

        word_swap = bool(g(sensor, "word_swap", "swap_words", "swap", default=False))
        scale = g(sensor, "scale", "factor", default=None)
        divisor = g(sensor, "divisor", "divide", default=None)
        offset = g(sensor, "offset", default=0)

        try:
            offset_f = float(offset or 0)
        except Exception:
            offset_f = 0.0

        if table not in ("holding", "input"):
            raise ValueError(f"Unsupported table '{table}'")

        if dtype == "u16":
            raw = self.read_holding_u16(address) if table == "holding" else self.read_input_u16(address)
        elif dtype == "s16":
            raw = self.read_holding_s16(address) if table == "holding" else self.read_input_s16(address)
        elif dtype == "u32":
            raw = self.read_holding_u32(address, word_swap=word_swap) if table == "holding" else self.read_input_u32(address, word_swap=word_swap)
        elif dtype == "s32":
            raw = self.read_holding_s32(address, word_swap=word_swap) if table == "holding" else self.read_input_s32(address, word_swap=word_swap)
        else:
            raise ValueError(f"Unsupported datatype '{dtype}'")

        if raw is None:
            return None

        val = float(raw)
        if scale is not None:
            with contextlib.suppress(Exception):
                val *= float(scale)
        elif divisor is not None:
            with contextlib.suppress(Exception):
                val /= float(divisor)

        val += offset_f
        return val
