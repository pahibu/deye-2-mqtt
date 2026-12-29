"""deye2mqtt.modbus_ivg_reader

Passive Modbus RTU reader.

This module is intentionally **read-only**: it never transmits on the RS485 line.
It is designed for setups where another device (e.g. an IVG/Sync box) is already the
Modbus master. In that scenario, running a second active master will cause frame
collisions and errors.

How it works (passive reader)
- Open the serial port via pyserial.
- Continuously read bytes and segment RTU frames using an inter-frame silent gap.
- Validate frames via Modbus CRC16.
- Track the last seen request (function 0x03/0x04) so we can map response payload
  back to start address + register count.
- Maintain an in-memory cache of the latest registers (holding + input).

The public interface mirrors a typical Modbus client read API so the runner can
swap between active and passive implementations.

Note: If you want to "split" a big block-read (e.g. start=587 count=89), use:
  - dump_response_registers_tab(587)
  - dump_response_u32_pairs_tab(587)

"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Deque, Dict, List, Optional, Tuple, Union

from collections import deque

import contextlib
import logging
import threading
import time

import serial

logger = logging.getLogger(__name__)

PortLike = Union[str, Dict[str, Any]]


# ---------------------------------------------------------------------------
# CRC16 (Modbus)
# ---------------------------------------------------------------------------

def _crc16_modbus(data: bytes) -> int:
    """Compute Modbus RTU CRC16 (poly 0xA001, init 0xFFFF)."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def _valid_crc(frame: bytes) -> bool:
    if len(frame) < 4:
        return False
    body = frame[:-2]
    got = frame[-2] | (frame[-1] << 8)
    return _crc16_modbus(body) == got


# ---------------------------------------------------------------------------
# Frame correlation
# ---------------------------------------------------------------------------


@dataclass
class _LastRequest:
    dev_id: int
    func: int
    address: int
    count: int
    ts: float


@dataclass
class _FrameEvent:
    ts: float
    direction: str  # "REQ" | "RSP" | "EXC" | "OTH"
    dev_id: int
    func: int
    address: Optional[int] = None
    count: Optional[int] = None
    bytecount: Optional[int] = None
    regs: Optional[List[int]] = None
    frame: bytes = b""


# ---------------------------------------------------------------------------
# Passive reader
# ---------------------------------------------------------------------------


class ModbusIVGReader:
    """Passive Modbus RTU reader.

    Notes
    - This is *not* a Modbus master.
    - Values are best-effort: if the upstream master never queries a register,
      it will not appear in the cache.
    """

    def __init__(
        self,
        port: PortLike,
        baudrate: int = 9600,
        unit_id: int = 1,
        parity: str = "N",
        stopbits: int = 1,
        bytesize: int = 8,
        timeout: float = 0.1,
        # Try to lock the serial device exclusively if supported by pyserial (POSIX).
        exclusive: bool = False,
        # Optional: read all unit IDs when set to 0; otherwise filter to `unit_id`.
        accept_unit_id_0_means_all: bool = True,
        # RTU frame boundary detection via silent gap.
        # At 9600 baud, 3.5 chars ~ 4ms. We use a more forgiving value.
        frame_gap_s: float = 0.03,
        # Drop last-request correlation if response arrives too late.
        correlation_ttl_s: float = 0.6,
    ):
        self.port = self._normalize_port(port)
        self.baudrate = baudrate
        self.unit_id = int(unit_id)
        self.parity = parity
        self.stopbits = stopbits
        self.bytesize = bytesize
        self.timeout = float(timeout)

        self.frame_gap_s = float(frame_gap_s)
        self.correlation_ttl_s = float(correlation_ttl_s)
        self.exclusive = bool(exclusive)
        self.accept_unit_id_0_means_all = bool(accept_unit_id_0_means_all)

        self._ser: Optional[serial.Serial] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()

        # Cache: (table, address) -> (u16_value, ts)
        self._cache: Dict[Tuple[str, int], Tuple[int, float]] = {}
        self._cache_lock = threading.Lock()

        self._req_q: Deque[_LastRequest] = deque(maxlen=20)
        self._req_lock = threading.Lock()
        # Fast-path correlation: Modbus RTU is request->response, so track the latest request per (dev_id, func).
        self._last_req: Dict[Tuple[int, int], _LastRequest] = {}
        self._last_noise_log = 0.0

        # Stats
        self._frames_ok = 0
        self._frames_bad_crc = 0
        self._frames_ignored = 0

        self._publish = None
        self._base_topic = "deye/ivg_reader"
        self._last_pub_ts = 0.0
        self._stop_cb = None

        # Optional raw-value logging to help verify register mapping/scaling.
        self._raw_log_keys = set()
        self._raw_log_interval_s = 10.0
        self._raw_log_level = logging.INFO
        self._last_raw_log_ts = 0.0

        # Optional: log request/response correlation for troubleshooting mapping.
        self._log_frames = False
        self._log_frames_level = logging.DEBUG

        # Keep a history of CRC-valid frames for console inspection (TAB tables / response decoding).
        self._frame_history: Deque[_FrameEvent] = deque(maxlen=4000)
        self._frame_history_lock = threading.Lock()

        # Structured console decoder for passive discovery/debugging.
        debug_cfg: Dict[str, Any] = {}
        if isinstance(port, dict):
            maybe_debug_cfg = port.get("debug_console")
            if isinstance(maybe_debug_cfg, dict):
                debug_cfg = maybe_debug_cfg

        self._console_dump_enabled = bool(debug_cfg.get("enabled", False))
        self._console_dump_only_changes = bool(debug_cfg.get("only_changes", True))
        self._console_dump_include_unknown = bool(debug_cfg.get("include_unknown", True))
        self._console_dump_show_u32 = bool(debug_cfg.get("show_u32_candidates", True))
        self._console_dump_max_registers = int(debug_cfg.get("max_registers", 32))
        self._console_dump_min_interval_s = float(debug_cfg.get("min_interval_s", 0.0))
        self._console_last_ts = 0.0
        self._console_last_blocks: Dict[Tuple[str, int, int], Tuple[int, ...]] = {}
        self._known_registers = self._build_known_register_map()

    # ------------------------------------------------------------------
    # Frame history / TAB table debugging
    # ------------------------------------------------------------------

    @staticmethod
    def _ascii_preview(data: bytes, limit: int = 32) -> str:
        if not data:
            return ""
        b = data[: max(0, int(limit))]
        return "".join(chr(x) if 32 <= x <= 126 else "." for x in b)

    @staticmethod
    def _u16_hex_list(regs: Optional[List[int]], limit: int = 24) -> str:
        if not regs:
            return ""
        lim = max(0, int(limit))
        r = regs[:lim]
        s = ",".join(f"{(v & 0xFFFF):04X}" for v in r)
        if len(regs) > lim:
            s += ",…"
        return s

    @staticmethod
    def _s16(v: int) -> int:
        v &= 0xFFFF
        return v - 0x10000 if v & 0x8000 else v

    @staticmethod
    def _u32_from_pair(hi: int, lo: int) -> int:
        return ((hi & 0xFFFF) << 16) | (lo & 0xFFFF)

    @staticmethod
    def _s32(v: int) -> int:
        v &= 0xFFFFFFFF
        return v - 0x100000000 if v & 0x80000000 else v

    @staticmethod
    def _guess_preview(regs: Optional[List[int]], limit_pairs: int = 4) -> str:
        """Compact guess string: u16/s16 and first u32/s32 pairs (+ swapped)."""
        if not regs:
            return ""
        parts: List[str] = []
        first = regs[0] & 0xFFFF
        parts.append(f"u16={first}")
        parts.append(f"s16={ModbusIVGReader._s16(first)}")

        pairs = min(len(regs) // 2, max(0, int(limit_pairs)))
        for i in range(pairs):
            hi = regs[2 * i] & 0xFFFF
            lo = regs[2 * i + 1] & 0xFFFF
            u32 = ModbusIVGReader._u32_from_pair(hi, lo)
            s32 = ModbusIVGReader._s32(u32)
            u32s = ModbusIVGReader._u32_from_pair(lo, hi)
            s32s = ModbusIVGReader._s32(u32s)
            parts.append(f"p{i}:u32={u32}")
            parts.append(f"p{i}:s32={s32}")
            parts.append(f"p{i}:u32sw={u32s}")
            parts.append(f"p{i}:s32sw={s32s}")

        out = "|".join(parts)
        return out[:220]

    @staticmethod
    def _build_known_register_map() -> Dict[Tuple[str, int], List[str]]:
        out: Dict[Tuple[str, int], List[str]] = {}
        try:
            from .sensors import SENSORS
        except Exception:
            return out

        for sensor in SENSORS:
            try:
                table = str(getattr(sensor, "table", "holding")).strip().lower() or "holding"
                address = int(getattr(sensor, "register"))
                key = str(getattr(sensor, "key", "unknown"))
                dtype = str(getattr(sensor, "dtype", "u16")).strip().lower()
                scale = getattr(sensor, "scale", None)
                unit = str(getattr(sensor, "unit", "") or "").strip()
            except Exception:
                continue

            scale_txt = ""
            try:
                if scale is not None and float(scale) != 1.0:
                    scale_txt = f"*{scale}"
            except Exception:
                pass

            unit_txt = f" {unit}" if unit else ""
            label = f"{key} ({dtype}{scale_txt}{unit_txt})"
            out.setdefault((table, address), []).append(label)

        return out

    def _log_console_decode(
        self,
        *,
        table: str,
        start_addr: int,
        regs: List[int],
        func: int,
        dev_id: int,
    ) -> None:
        if not self._console_dump_enabled:
            return
        if not regs:
            return

        now = time.time()
        if self._console_dump_min_interval_s > 0 and (now - self._console_last_ts) < self._console_dump_min_interval_s:
            return

        block_key = (table, int(start_addr), len(regs))
        previous = self._console_last_blocks.get(block_key)
        current = tuple(int(v) & 0xFFFF for v in regs)

        if previous is not None and self._console_dump_only_changes and previous == current:
            return

        self._console_last_ts = now
        self._console_last_blocks[block_key] = current

        max_regs = max(1, int(self._console_dump_max_registers))
        show_regs = current[:max_regs]
        truncated = len(current) - len(show_regs)

        lines: List[str] = []
        lines.append(
            f"IVG RSP unit={dev_id} fc=0x{(func & 0xFF):02X} table={table} start={start_addr} count={len(current)}"
        )
        lines.append("chg\tbyte\taddr\traw\tu16\ts16\tkey")

        for idx, raw in enumerate(show_regs):
            prev_val = previous[idx] if (previous is not None and idx < len(previous)) else None
            changed = "*" if (prev_val is None or prev_val != raw) else ""

            addr = start_addr + idx
            b_hi = (raw >> 8) & 0xFF
            b_lo = raw & 0xFF

            known = self._known_registers.get((table, addr), [])
            if (not known) and (not self._console_dump_include_unknown):
                continue
            key_txt = ", ".join(known) if known else "-"

            lines.append(
                f"{changed}\t{b_hi:02X} {b_lo:02X}\t{addr}\t0x{raw:04X}\t{raw}\t{self._s16(raw)}\t{key_txt}"
            )

        if self._console_dump_show_u32:
            lines.append("u32\taddr\traw_hi raw_lo\tu32\ts32\tkey")
            for idx in range(0, len(show_regs) - 1, 2):
                hi = show_regs[idx] & 0xFFFF
                lo = show_regs[idx + 1] & 0xFFFF
                addr = start_addr + idx
                u32 = self._u32_from_pair(hi, lo)
                s32 = self._s32(u32)
                known = self._known_registers.get((table, addr), [])
                key_txt = ", ".join(known) if known else "-"
                if (not known) and (not self._console_dump_include_unknown):
                    continue
                lines.append(f"32\t{addr}\t{hi:04X} {lo:04X}\t{u32}\t{s32}\t{key_txt}")

        if truncated > 0:
            lines.append(f"... truncated {truncated} registers (increase modbus.debug_console.max_registers)")

        logger.info("\n%s", "\n".join(lines))

    def _record_frame(self, ev: _FrameEvent) -> None:
        with self._frame_history_lock:
            self._frame_history.append(ev)

    def dump_frames_tab(
        self,
        *,
        max_rows: int = 5000,
        include_header: bool = True,
        responses_only: bool = True,
        addr: Optional[int] = None,
        unit: Optional[int] = None,
        func: Optional[int] = None,
    ) -> str:
        """Return a TAB-separated table of captured CRC-valid frames.

        Defaults to responses only because that's typically what you need to decode values.

        Args:
            max_rows: Maximum rows returned (most recent rows).
            include_header: Include the header line.
            responses_only: If True, include only RSP frames.
            addr: If set, include only events whose correlated start address matches.
            unit: If set, include only this unit id.
            func: If set, include only this Modbus function code (e.g., 0x03/0x04).
        """
        with self._frame_history_lock:
            rows = list(self._frame_history)

        try:
            mr = int(max_rows)
        except Exception:
            mr = 5000
        if mr > 0 and len(rows) > mr:
            rows = rows[-mr:]

        def _match(ev: _FrameEvent) -> bool:
            if responses_only and ev.direction != "RSP":
                return False
            if unit is not None and ev.dev_id != int(unit):
                return False
            if func is not None and (ev.func & 0xFF) != (int(func) & 0xFF):
                return False
            if addr is not None:
                if ev.address is None:
                    return False
                return int(ev.address) == int(addr)
            return True

        rows = [ev for ev in rows if _match(ev)]

        out_lines: List[str] = []
        if include_header:
            out_lines.append(
                "ts\tDIR\tunit\tfc\taddr\tcnt\tbytecnt\tregs_hex\tascii\tframe_hex\tguess"
            )

        for ev in rows:
            ts = f"{ev.ts:.3f}"
            direction = ev.direction
            unit_s = str(ev.dev_id)
            fc = f"{(ev.func & 0xFF):02X}"
            addr_s = "" if ev.address is None else str(int(ev.address))
            cnt_s = "" if ev.count is None else str(int(ev.count))
            bc_s = "" if ev.bytecount is None else str(int(ev.bytecount))
            regs_hex = self._u16_hex_list(ev.regs)
            ascii_prev = self._ascii_preview(ev.frame)
            frame_hex = ev.frame.hex()
            guess = self._guess_preview(ev.regs)

            out_lines.append(
                "\t".join(
                    [
                        ts,
                        direction,
                        unit_s,
                        fc,
                        addr_s,
                        cnt_s,
                        bc_s,
                        regs_hex,
                        ascii_prev,
                        frame_hex,
                        guess,
                    ]
                )
            )

        return "\n".join(out_lines)

    def dump_response_registers_tab(
        self,
        start_addr: int,
        *,
        max_age_s: float = 5.0,
        doc_offset: int = 0,
        limit: Optional[int] = None,
        unit: Optional[int] = None,
        func: Optional[int] = None,
    ) -> str:
        """Dump the most recent response for a given start address as a per-register TAB table.

        Columns:
            addr, addr_hex, doc_addr, u16, s16, hex

        Args:
            start_addr: Correlated Modbus start address (e.g. 587).
            max_age_s: Only consider responses newer than this many seconds.
            doc_offset: Optional offset to show an alternate documentation address space.
            limit: Limit number of registers printed.
            unit: Optional unit id filter.
            func: Optional function code filter (0x03/0x04).
        """
        now = time.time()
        target = int(start_addr)

        with self._frame_history_lock:
            rows = list(self._frame_history)

        chosen: Optional[_FrameEvent] = None
        for ev in reversed(rows):
            if ev.direction != "RSP":
                continue
            if ev.address is None or int(ev.address) != target:
                continue
            if (now - float(ev.ts)) > float(max_age_s):
                continue
            if unit is not None and ev.dev_id != int(unit):
                continue
            if func is not None and (ev.func & 0xFF) != (int(func) & 0xFF):
                continue
            chosen = ev
            break

        if not chosen or not chosen.regs:
            return ""

        regs = list(chosen.regs)
        if limit is not None:
            try:
                lim = int(limit)
                if lim >= 0:
                    regs = regs[:lim]
            except Exception:
                pass

        lines: List[str] = []
        lines.append("ts\tunit\tfc\tstart\tcount")
        lines.append(
            f"{chosen.ts:.3f}\t{chosen.dev_id}\t{(chosen.func & 0xFF):02X}\t{target}\t{len(regs)}"
        )
        lines.append("")
        lines.append("addr\taddr_hex\tdoc_addr\tu16\ts16\thex")

        for i, v in enumerate(regs):
            a = target + i
            doc_a = a + int(doc_offset)
            u16 = int(v) & 0xFFFF
            s16 = self._s16(u16)
            lines.append(f"{a}\t0x{a:04X}\t{doc_a}\t{u16}\t{s16}\t0x{u16:04X}")

        return "\n".join(lines)

    def dump_response_u32_pairs_tab(
        self,
        start_addr: int,
        *,
        max_age_s: float = 5.0,
        doc_offset: int = 0,
        limit_pairs: Optional[int] = None,
        unit: Optional[int] = None,
        func: Optional[int] = None,
    ) -> str:
        """Dump the most recent response for a start address as 32-bit pair candidates.

        Columns:
            addr, addr_hex, doc_addr, u32, s32, u32_sw, s32_sw
        """
        now = time.time()
        target = int(start_addr)

        with self._frame_history_lock:
            rows = list(self._frame_history)

        chosen: Optional[_FrameEvent] = None
        for ev in reversed(rows):
            if ev.direction != "RSP":
                continue
            if ev.address is None or int(ev.address) != target:
                continue
            if (now - float(ev.ts)) > float(max_age_s):
                continue
            if unit is not None and ev.dev_id != int(unit):
                continue
            if func is not None and (ev.func & 0xFF) != (int(func) & 0xFF):
                continue
            chosen = ev
            break

        if not chosen or not chosen.regs or len(chosen.regs) < 2:
            return ""

        regs = list(chosen.regs)
        pairs = len(regs) // 2
        if limit_pairs is not None:
            try:
                lp = int(limit_pairs)
                if lp >= 0:
                    pairs = min(pairs, lp)
            except Exception:
                pass

        lines: List[str] = []
        lines.append("ts\tunit\tfc\tstart\tpairs")
        lines.append(
            f"{chosen.ts:.3f}\t{chosen.dev_id}\t{(chosen.func & 0xFF):02X}\t{target}\t{pairs}"
        )
        lines.append("")
        lines.append("addr\taddr_hex\tdoc_addr\tu32\ts32\tu32_sw\ts32_sw")

        for i in range(pairs):
            a = target + (2 * i)
            doc_a = a + int(doc_offset)
            hi = regs[2 * i] & 0xFFFF
            lo = regs[2 * i + 1] & 0xFFFF
            u32 = self._u32_from_pair(hi, lo)
            s32 = self._s32(u32)
            u32sw = self._u32_from_pair(lo, hi)
            s32sw = self._s32(u32sw)
            lines.append(f"{a}\t0x{a:04X}\t{doc_a}\t{u32}\t{s32}\t{u32sw}\t{s32sw}")

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Cache: (table, address) -> (u16_value, ts)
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
        s = self._ser
        try:
            return bool(s) and bool(s.is_open)
        except Exception:
            return False

    def connect(self) -> bool:
        if self.is_connected():
            return True

        self.close()

        logger.info(
            "Connecting Modbus RTU (passive reader): port=%s baud=%s unit=%s",
            self.port,
            self.baudrate,
            self.unit_id,
        )

        try:
            self._ser = self._open_serial()

            # Clear existing junk
            with contextlib.suppress(Exception):
                self._ser.reset_input_buffer()
            with contextlib.suppress(Exception):
                self._ser.reset_output_buffer()

            return True
        except Exception as exc:
            logger.error("Failed to open serial port for passive reader: %s", exc)
            self._ser = None
            return False

    def _open_serial(self) -> serial.Serial:
        """Open the serial port in a version-tolerant way."""
        kwargs: Dict[str, Any] = dict(
            port=self.port,
            baudrate=self.baudrate,
            bytesize=self.bytesize,
            parity=self.parity,
            stopbits=self.stopbits,
            timeout=self.timeout,
            rtscts=False,
            dsrdtr=False,
            write_timeout=0,
        )

        # pyserial on POSIX supports `exclusive=`; older versions may not.
        if self.exclusive:
            kwargs["exclusive"] = True

        try:
            return serial.Serial(**kwargs)
        except TypeError:
            kwargs.pop("exclusive", None)
            return serial.Serial(**kwargs)

    def start(
        self,
        publish=None,
        base_topic: str = "deye/ivg_reader",
        stop_cb=None,
        raw_log_keys=None,
        raw_log_interval_s: float = 10.0,
        raw_log_level: str = "INFO",
    ) -> bool:
        if publish is not None:
            self._publish = publish
        if base_topic:
            self._base_topic = str(base_topic).rstrip("/")
        self._stop_cb = stop_cb

        auto_debug_raw = logger.isEnabledFor(logging.DEBUG)

        if raw_log_keys is not None:
            if raw_log_keys:
                try:
                    self._raw_log_keys = {str(k) for k in raw_log_keys}
                except Exception:
                    self._raw_log_keys = set()
            else:
                self._raw_log_keys = set()
        else:
            self._raw_log_keys = {"*"} if auto_debug_raw else set()

        try:
            self._raw_log_interval_s = float(raw_log_interval_s)
        except Exception:
            self._raw_log_interval_s = 10.0

        if auto_debug_raw and ("*" in self._raw_log_keys):
            self._raw_log_interval_s = min(self._raw_log_interval_s, 1.0)
            self._raw_log_level = logging.DEBUG
        else:
            lvl = str(raw_log_level or "INFO").upper()
            self._raw_log_level = getattr(logging, lvl, logging.INFO)

        self._log_frames = logger.isEnabledFor(logging.DEBUG)

        if not self.connect():
            return False

        if self._thread and self._thread.is_alive():
            return True

        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run, name="ModbusIVGReader", daemon=True)
        self._thread.start()
        return True

    def close(self) -> None:
        self._stop_evt.set()

        t = self._thread
        if t and t.is_alive():
            t.join(timeout=1.0)

        self._thread = None

        s = self._ser
        if s:
            with contextlib.suppress(Exception):
                s.close()
        self._ser = None

    # ------------------------------------------------------------------
    # Background loop / frame parsing
    # ------------------------------------------------------------------

    def _run(self) -> None:
        """Read bytes, split frames by silence gap, and decode."""
        backoff = 0.2
        buf = bytearray()
        last_rx_ts = 0.0

        while not self._stop_evt.is_set():
            if not self._ser or not self.is_connected():
                try:
                    self._ser = self._open_serial()
                    with contextlib.suppress(Exception):
                        self._ser.reset_input_buffer()
                    with contextlib.suppress(Exception):
                        self._ser.reset_output_buffer()
                    backoff = 0.2
                    logger.info("Passive reader serial port opened")
                except Exception as exc:
                    logger.warning("Passive reader reconnect failed: %s", exc)
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 5.0)
                    continue

            s = self._ser
            if not s:
                time.sleep(0.1)
                continue

            try:
                n = s.in_waiting or 0
            except Exception:
                n = 0

            now = time.time()

            if n:
                try:
                    chunk = s.read(n)
                except Exception as exc:
                    logger.warning("Serial read failed: %s", exc)
                    with contextlib.suppress(Exception):
                        s.close()
                    self._ser = None
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 5.0)
                    continue

                if chunk:
                    buf.extend(chunk)
                    last_rx_ts = now

            if callable(self._stop_cb):
                try:
                    if bool(self._stop_cb()):
                        self._stop_evt.set()
                        break
                except Exception:
                    pass

            if buf and ((last_rx_ts and (now - last_rx_ts) >= self.frame_gap_s) or len(buf) >= 1024):
                buf[:] = self._consume_stream(bytes(buf))

            time.sleep(0.01)

        if buf:
            self._consume_stream(bytes(buf))

    def _handle_frame(self, frame: bytes) -> None:
        """Decode a single CRC-valid RTU frame."""
        if len(frame) < 5:
            self._frames_ignored += 1
            return

        dev_id = frame[0]
        func = frame[1]

        # Unit-id filtering. Optionally treat configured unit_id==0 as "accept all".
        if self.accept_unit_id_0_means_all and self.unit_id == 0:
            pass
        else:
            if dev_id != self.unit_id:
                self._frames_ignored += 1
                return

        # Requests: 0x03/0x04 are 8 bytes
        if func in (0x03, 0x04) and len(frame) == 8:
            addr = (frame[2] << 8) | frame[3]
            cnt = (frame[4] << 8) | frame[5]
            req = _LastRequest(dev_id=dev_id, func=func, address=addr, count=cnt, ts=time.time())
            with self._req_lock:
                self._req_q.append(req)
                self._last_req[(dev_id, func)] = req

            self._record_frame(
                _FrameEvent(
                    ts=time.time(),
                    direction="REQ",
                    dev_id=dev_id,
                    func=func,
                    address=addr,
                    count=cnt,
                    frame=frame,
                )
            )

            if self._log_frames:
                logger.log(self._log_frames_level, "REQ dev=%s func=%02X addr=%s cnt=%s", dev_id, func, addr, cnt)

            self._frames_ok += 1
            return

        # Responses: id func bytecount data... crc
        if func in (0x03, 0x04) and len(frame) >= 5:
            bytecount = frame[2]
            expected_len = 3 + bytecount + 2
            if expected_len != len(frame) or (bytecount % 2) != 0:
                self._frames_ignored += 1
                return

            regs: List[int] = []
            payload = frame[3 : 3 + bytecount]
            for i in range(0, len(payload), 2):
                regs.append((payload[i] << 8) | payload[i + 1])

            rsp_event = _FrameEvent(
                ts=time.time(),
                direction="RSP",
                dev_id=dev_id,
                func=func,
                address=None,
                count=bytecount // 2,
                bytecount=bytecount,
                regs=list(regs),
                frame=frame,
            )

            want_cnt = bytecount // 2
            now = time.time()
            req: Optional[_LastRequest] = None

            with self._req_lock:
                while self._req_q and (now - self._req_q[0].ts) > self.correlation_ttl_s:
                    self._req_q.popleft()

                last = self._last_req.get((dev_id, func))
                if last and (now - last.ts) <= self.correlation_ttl_s and last.count == want_cnt:
                    req = last
                    self._last_req.pop((dev_id, func), None)
                else:
                    for r in reversed(self._req_q):
                        if r.dev_id == dev_id and r.func == func and r.count == want_cnt and (now - r.ts) <= self.correlation_ttl_s:
                            req = r
                            break

            if req is None:
                self._frames_ignored += 1
                return

            if req.count <= 0 or len(regs) < 1:
                self._frames_ignored += 1
                return

            start_addr = req.address
            rsp_event.address = int(start_addr)
            rsp_event.count = int(req.count)
            self._record_frame(rsp_event)

            table = "holding" if func == 0x03 else "input"

            if self._log_frames:
                sample = regs[: min(8, len(regs))]
                logger.log(
                    self._log_frames_level,
                    "RSP dev=%s func=%02X bytes=%s -> addr=%s cnt=%s table=%s sample=%s",
                    dev_id,
                    func,
                    bytecount,
                    start_addr,
                    req.count,
                    table,
                    sample,
                )

            ts = time.time()
            with self._cache_lock:
                for idx, raw in enumerate(regs[: req.count]):
                    self._cache[(table, start_addr + idx)] = (raw & 0xFFFF, ts)

            self._log_console_decode(
                table=table,
                start_addr=int(start_addr),
                regs=list(regs[: req.count]),
                func=func,
                dev_id=dev_id,
            )
            self._maybe_publish()
            self._frames_ok += 1
            return

        # Exception responses (func|0x80)
        if func & 0x80 and len(frame) == 5:
            self._record_frame(_FrameEvent(ts=time.time(), direction="EXC", dev_id=dev_id, func=func, frame=frame))
            self._frames_ok += 1
            return

        # Other frames (writes etc.) are recorded but ignored
        self._record_frame(_FrameEvent(ts=time.time(), direction="OTH", dev_id=dev_id, func=func, frame=frame))
        self._frames_ignored += 1

    def _consume_stream(self, data: bytes) -> bytearray:
        if not data:
            return bytearray()

        if len(data) > 8192:
            data = data[-8192:]

        i = 0
        L = len(data)
        any_frame = False

        while i <= L - 5:
            func = data[i + 1]

            if func in (0x03, 0x04) and i + 8 <= L:
                cand = data[i : i + 8]
                if _valid_crc(cand):
                    any_frame = True
                    self._handle_frame(cand)
                    i += 8
                    continue

            if func in (0x03, 0x04) and i + 5 <= L:
                bytecount = data[i + 2]
                exp_len = 3 + bytecount + 2
                if bytecount % 2 == 0 and exp_len >= 5 and i + exp_len <= L:
                    cand = data[i : i + exp_len]
                    if _valid_crc(cand):
                        any_frame = True
                        self._handle_frame(cand)
                        i += exp_len
                        continue

            if (func & 0x80) and i + 5 <= L:
                cand = data[i : i + 5]
                if _valid_crc(cand):
                    any_frame = True
                    self._handle_frame(cand)
                    i += 5
                    continue

            i += 1

        if not any_frame:
            if len(data) < 5:
                self._frames_ignored += 1
            else:
                self._frames_bad_crc += 1

            if logger.isEnabledFor(logging.DEBUG):
                now = time.time()
                if (now - self._last_noise_log) > 2.0:
                    self._last_noise_log = now
                    sample = data[:64]
                    logger.debug("No valid frames in buffer (len=%s) head=%s", len(data), sample.hex())

        tail = data[-256:] if len(data) > 256 else data
        return bytearray(tail)

    # ------------------------------------------------------------------
    # Cache access
    # ------------------------------------------------------------------

    def get_u16(self, table: str, address: int) -> Optional[int]:
        key = (table, int(address))
        with self._cache_lock:
            v = self._cache.get(key)
        if not v:
            return None
        return int(v[0])

    def get_stats(self) -> Dict[str, int]:
        return {
            "frames_ok": int(self._frames_ok),
            "frames_bad_crc": int(self._frames_bad_crc),
            "frames_ignored": int(self._frames_ignored),
            "cache_size": int(len(self._cache)),
        }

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
        if h == 0xFFFF and low_word == 0xFFFF:
            return True
        if h == 0xFFFF or low_word == 0xFFFF:
            return True
        return False

    @staticmethod
    def _u32_from_regs(high: int, low: int, *, word_swap: bool = False) -> int:
        if word_swap:
            high, low = low, high
        return ((high & 0xFFFF) << 16) | (low & 0xFFFF)

    # ------------------------------------------------------------------
    # Public read API
    # ------------------------------------------------------------------

    def read_holding_u16(self, address: int) -> Optional[int]:
        v = self.get_u16("holding", address)
        if v is None or self._is_invalid_u16(v):
            return None
        return v

    def read_holding_s16(self, address: int) -> Optional[int]:
        raw = self.read_holding_u16(address)
        return None if raw is None else self._to_s16(raw)

    def read_input_u16(self, address: int) -> Optional[int]:
        v = self.get_u16("input", address)
        if v is None or self._is_invalid_u16(v):
            return None
        return v

    def read_input_s16(self, address: int) -> Optional[int]:
        raw = self.read_input_u16(address)
        return None if raw is None else self._to_s16(raw)

    def read_holding_u32(self, address: int, *, word_swap: bool = False) -> Optional[int]:
        hi = self.read_holding_u16(address)
        lo = self.read_holding_u16(address + 1)
        if hi is None or lo is None or self._is_invalid_u32(hi, lo):
            return None
        v = self._u32_from_regs(hi, lo, word_swap=word_swap)
        if v >= 0xFF000000:
            return None
        return v

    def read_holding_s32(self, address: int, *, word_swap: bool = False) -> Optional[int]:
        raw = self.read_holding_u32(address, word_swap=word_swap)
        return None if raw is None else self._to_s32(raw)

    def read_input_u32(self, address: int, *, word_swap: bool = False) -> Optional[int]:
        hi = self.read_input_u16(address)
        lo = self.read_input_u16(address + 1)
        if hi is None or lo is None or self._is_invalid_u32(hi, lo):
            return None
        v = self._u32_from_regs(hi, lo, word_swap=word_swap)
        if v >= 0xFF000000:
            return None
        return v

    def read_input_s32(self, address: int, *, word_swap: bool = False) -> Optional[int]:
        raw = self.read_input_u32(address, word_swap=word_swap)
        return None if raw is None else self._to_s32(raw)

    def read_sensor(self, sensor: Any) -> Optional[float]:
        """Runner-compatible sensor read from the passive cache.

        Expected fields (dataclass or dict-like):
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

    # ------------------------------------------------------------------
    # Optional publishing/logging hooks (kept minimal in this zip)
    # ------------------------------------------------------------------

    def _maybe_publish(self) -> None:
        pub = self._publish
        if not callable(pub):
            return

        now = time.time()
        if (now - self._last_pub_ts) < 1.0:
            return
        self._last_pub_ts = now

        base = self._base_topic
        for k, v in self.get_stats().items():
            with contextlib.suppress(Exception):
                pub(f"{base}/{k}", v)
