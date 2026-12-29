"""deye2mqtt runner

Main loop that supports two modes:
- polling mode (Modbus master): connects to MQTT + Modbus, polls configured sensors, publishes values to MQTT, handles reconnects and clean shutdown
- passive reader mode (listen-only): listens for Modbus frames and publishes decoded values to MQTT (no polling)

Notes
- Register addresses and scaling live in `sensors.py` (and related helpers), not here.
- Topics are derived from `settings.mqtt["base_topic"]` (or `deye`) + sensor key.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

import argparse
import os
from pathlib import Path


from .settings import Settings
from .modbus_client import ModbusClient
from .mqtt_client import MqttClient
from .sensors import SENSORS

log = logging.getLogger("deye2mqtt.runner")


@dataclass(frozen=True)
class RunnerStatusTopics:
    """MQTT topics used by the runner itself (not sensor topics)."""

    base_topic: str

    @property
    def availability(self) -> str:
        # Home Assistant convention is typically `<base>/status`
        return f"{self.base_topic}/status"

    @property
    def last_poll(self) -> str:
        return f"{self.base_topic}/last_poll_epoch"


class Runner:
    def __init__(self, settings: Settings):
        self.settings = settings

        # Current production setup uses an IVG sync box as Modbus master.
        # Therefore we run in passive `ivg_reader` mode by default.
        # Keep polling/master mode in code for future fallback/testing.
        self.mode = self._detect_mode(settings)
        self._sensors = tuple(self._load_sensors(settings))

        self.modbus: Optional[ModbusClient] = None
        if self.mode not in ("reader", "ivg_reader"):
            cfg = settings.modbus
            self.modbus = ModbusClient(
                cfg,
                baudrate=cfg.get("baudrate", 9600),
                unit_id=cfg.get("unit_id", 1),
                parity=cfg.get("parity", "N"),
                stopbits=cfg.get("stopbits", 1),
                bytesize=cfg.get("bytesize", 8),
                timeout=cfg.get("timeout_s", cfg.get("timeout", 2.0)),
            )
        self.mqtt = MqttClient(settings.mqtt)
        self.reader = None

        # seconds
        # Support both styles:
        # - Settings.poll_interval (legacy)
        # - Settings.poll.interval (preferred)
        poll_interval = getattr(settings, "poll_interval", None)
        if poll_interval is None and hasattr(settings, "poll"):
            poll_obj = getattr(settings, "poll")
            poll_interval = getattr(poll_obj, "interval", None)
        if poll_interval is None:
            poll_interval = 5
        self.poll_interval = float(poll_interval)

        self.reconnect_backoff = float(getattr(settings, "reconnect_backoff", 5.0))

        # runner topics (mqtt config is a dict)
        mqtt_cfg = settings.mqtt
        base_topic = str(mqtt_cfg.get("base_topic", "deye"))
        self._topics = RunnerStatusTopics(base_topic=base_topic)

        self._stop = False

    @staticmethod
    def _normalize_sensor(raw: Any) -> Optional[dict[str, Any]]:
        """Normalize YAML sensor definitions to the internal read_sensor shape.

        Supported YAML styles:
        - register: 625
        - register: holding, address: 625
        - table: holding, address: 625
        """
        if not isinstance(raw, dict):
            return None

        sensor = dict(raw)

        table_raw = sensor.get("table")
        register_raw = sensor.get("register")
        address_raw = sensor.get("address", sensor.get("reg"))

        # Backward-compatible style:
        # register: holding|input
        # address: <number>
        if table_raw is None and isinstance(register_raw, str):
            table_candidate = register_raw.strip().lower()
            if table_candidate in ("holding", "input"):
                table_raw = table_candidate

        table = str(table_raw or "holding").strip().lower()
        if table not in ("holding", "input"):
            return None

        # Numeric register can be provided as:
        # - register: 625
        # - address: 625
        addr_src = address_raw if address_raw is not None else register_raw
        try:
            address = int(addr_src)
        except Exception:
            return None
        if address < 0:
            return None

        normalized: dict[str, Any] = dict(sensor)
        normalized["register"] = address
        normalized["table"] = table

        if "dtype" not in normalized:
            # Config commonly uses "type: u16|s16|u32|s32".
            if "type" in normalized:
                normalized["dtype"] = normalized.get("type")
            else:
                normalized["dtype"] = "u16"

        return normalized

    def _load_sensors(self, settings: Settings) -> Sequence[Any]:
        """Use configured sensors when present; fallback to built-ins."""
        configured = list(getattr(settings, "sensors", []) or [])
        if not configured:
            return SENSORS

        normalized: list[dict[str, Any]] = []
        for idx, raw in enumerate(configured):
            item = self._normalize_sensor(raw)
            if item is None:
                log.warning("Skipping invalid sensor config at index %s: %r", idx, raw)
                continue
            normalized.append(item)

        if not normalized:
            log.warning("No valid sensors in config; falling back to built-in sensor map")
            return SENSORS

        return normalized

    @staticmethod
    def _detect_mode(settings: Settings) -> str:
        mode = None
        try:
            mode = getattr(settings, "mode", None)
        except Exception:
            mode = None

        if mode is None and hasattr(settings, "run"):
            try:
                mode = getattr(getattr(settings, "run"), "mode", None)
            except Exception:
                mode = None

        if mode is None and hasattr(settings, "get"):
            try:
                mode = settings.get("mode")
            except Exception:
                mode = None

        # If mode is dict-like and has 'type' key, use that as mode
        try:
            if mode is not None:
                if hasattr(mode, "get") and callable(getattr(mode, "get")):
                    mode_type = mode.get("type")
                    if mode_type is not None:
                        mode = mode_type
                elif hasattr(mode, "type"):
                    mode = getattr(mode, "type")
        except Exception:
            pass

        if mode is None or str(mode).strip() == "":
            mode = "ivg_reader"

        mode = str(mode).strip().lower()
        if mode not in ("ivg_reader", "reader", "polling"):
            raise ValueError(
                f"Unknown operating mode {mode!r}; expected 'ivg_reader', 'reader', or 'polling'."
            )
        return mode

    def request_stop(self) -> None:
        """Ask the loop to stop at the next safe opportunity."""
        self._stop = True

    def start(self) -> None:
        """Start the runner and block until stopped."""
        log.info("Starting runner")
        log.info("Mode: %s", self.mode)

        try:
            if self.mode in ("reader", "ivg_reader"):
                self._ensure_mqtt()
                self._publish_availability("online")
                self.reader_loop()
            else:
                self._ensure_connections()
                self._publish_availability("online")
                self.loop()
        except KeyboardInterrupt:
            log.info("KeyboardInterrupt received, stopping...")
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        log.info("Shutting down")

        # Best-effort: publish offline before closing MQTT
        try:
            self._publish_availability("offline")
        except Exception:
            pass

        if self.reader is not None:
            try:
                if hasattr(self.reader, "stop") and callable(getattr(self.reader, "stop")):
                    self.reader.stop()
                elif hasattr(self.reader, "close") and callable(getattr(self.reader, "close")):
                    self.reader.close()
            except Exception as e:
                log.debug("Reader close failed: %s", e)
            self.reader = None

        if self.modbus is not None:
            try:
                self.modbus.close()
            except Exception as e:
                log.debug("Modbus close failed: %s", e)
        try:
            self.mqtt.close()
        except Exception as e:
            log.debug("MQTT close failed: %s", e)

    def loop(self) -> None:
        """Continuous polling loop with timing based on monotonic clock."""
        next_tick = time.monotonic()

        while not self._stop:
            now = time.monotonic()

            # If we are late (e.g. reconnect or long read), reset schedule.
            if now > next_tick + self.poll_interval:
                next_tick = now

            # Wait until next tick
            sleep_for = max(0.0, next_tick - now)
            if sleep_for:
                time.sleep(sleep_for)

            # Do work
            try:
                self.poll_once(self._iter_sensors())
                self._publish_last_poll()
            except Exception as e:
                # Any unexpected exception should not crash the service;
                # log and try to recover.
                log.warning("Poll cycle failed: %s", e)

            next_tick += self.poll_interval

    def reader_loop(self) -> None:
        """Passive serial reader mode (no Modbus requests).

        Expects an implementation in `modbus_ivg_reader.py` named `ModbusIVGReader`.
        The reader should publish decoded values via the provided `publish` callable.
        """
        try:
            from .modbus_ivg_reader import ModbusIVGReader
        except Exception as e:
            raise RuntimeError("Reader mode requested but modbus_ivg_reader.py is not available") from e

        mqtt_cfg = self.settings.mqtt
        base_topic = str(mqtt_cfg.get("base_topic", "deye"))
        publish = getattr(self.mqtt, "publish")

        self.reader = ModbusIVGReader(self.settings.modbus)

        import inspect

        def _call(fn):
            sig = inspect.signature(fn)
            kwargs = {}
            if "publish" in sig.parameters:
                kwargs["publish"] = publish
            if "base_topic" in sig.parameters:
                kwargs["base_topic"] = base_topic
            if "stop_cb" in sig.parameters:
                kwargs["stop_cb"] = (lambda: self._stop)
            return fn(**kwargs)

        # Prefer a blocking API if available
        if hasattr(self.reader, "run") and callable(self.reader.run):
            _call(self.reader.run)
            return

        if hasattr(self.reader, "loop") and callable(self.reader.loop):
            _call(self.reader.loop)
            return

        # If the reader only offers a non-blocking start(), publish values from cache.
        if hasattr(self.reader, "start") and callable(self.reader.start):
            _call(self.reader.start)
            while not self._stop:
                self.publish_reader_once(self._iter_sensors())
                self._publish_last_poll()
                time.sleep(self.poll_interval)
            return

        raise RuntimeError("ModbusIVGReader must implement run(), loop(), or start()")

    def _iter_sensors(self) -> Iterable[Any]:
        """Return the sensors to poll.

        Prefer YAML-configured sensors; fallback to built-ins.
        """
        return self._sensors

    def _ensure_mqtt(self) -> None:
        """Ensure MQTT is connected; retry with backoff."""
        while not self._stop:
            try:
                self.mqtt.connect()
                return
            except Exception as e:
                log.warning("MQTT connect failed: %s", e)
                log.info("Reconnect in %.1fs...", self.reconnect_backoff)
                time.sleep(self.reconnect_backoff)

    def _ensure_connections(self) -> None:
        """Ensure both MQTT and Modbus are connected; retry with backoff."""
        if self.modbus is None:
            self._ensure_mqtt()
            return
        mqtt_ok = False
        while not self._stop:
            modbus_ok = False

            try:
                # Once connected, paho reconnects by itself in the background.
                if not mqtt_ok:
                    self.mqtt.connect()
                mqtt_ok = True
            except Exception as e:
                log.warning("MQTT connect failed: %s", e)

            try:
                # connect() returns False (no exception) if the port can't be opened
                modbus_ok = bool(self.modbus.connect())
                if not modbus_ok:
                    log.warning("Modbus connect failed: could not open %s", self.modbus.port)
            except Exception as e:
                log.warning("Modbus connect failed: %s", e)

            if mqtt_ok and modbus_ok:
                return

            # Release the serial port before retrying.
            if modbus_ok and not mqtt_ok:
                try:
                    self.modbus.close()
                except Exception:
                    pass
            if not modbus_ok:
                # Best-effort: ensure serial port is freed before the next attempt
                try:
                    self.modbus.close()
                except Exception:
                    pass

            log.info("Reconnect in %.1fs...", self.reconnect_backoff)
            time.sleep(self.reconnect_backoff)

    def _publish_availability(self, state: str) -> None:
        """Publish runner availability (online/offline)."""
        # We assume mqtt_client.publish(topic, payload) exists.
        # Retain/QoS are handled inside MqttClient if configured.
        self.mqtt.publish(self._topics.availability, state)

    def _publish_last_poll(self) -> None:
        """Publish last successful poll timestamp (epoch seconds)."""
        self.mqtt.publish(self._topics.last_poll, int(time.time()))

    @staticmethod
    def _sensor_key(sensor: Any) -> str:
        if isinstance(sensor, dict):
            key = sensor.get("key")
            if key:
                return str(key)
            name = sensor.get("name")
            if name:
                return str(name).strip().lower().replace(" ", "_")
            table = str(sensor.get("table", "holding")).lower()
            register = sensor.get("register", sensor.get("address", "unknown"))
            return f"{table}_{register}"
        return str(getattr(sensor, "key", "unknown"))

    def _sensor_topic(self, sensor: Any) -> str:
        base_topic = str(self.settings.mqtt.get("base_topic", "deye"))
        return f"{base_topic}/{self._sensor_key(sensor)}"

    def publish_reader_once(self, sensors: Iterable[Any]) -> None:
        """Read configured sensors from the passive cache and publish to MQTT."""
        if self.reader is None:
            return

        try:
            if hasattr(self.mqtt, "is_connected") and not self.mqtt.is_connected():
                raise RuntimeError("MQTT not connected")
        except Exception:
            self._ensure_mqtt()

        for sensor in sensors:
            if self._stop:
                break

            key = self._sensor_key(sensor)
            try:
                value = self.reader.read_sensor(sensor)
            except Exception as e:
                log.warning("Reader cache read failed for %s: %s", key, e)
                continue

            if value is None:
                continue

            topic = self._sensor_topic(sensor)
            try:
                self.mqtt.publish(topic, value)
                log.debug("Published %s = %s", topic, value)
            except Exception as e:
                log.warning("Publish failed for %s: %s", topic, e)
                self._ensure_mqtt()
                continue

    def poll_once(self, sensors: Iterable[Any]) -> None:
        """Poll all sensors once and publish values."""
        # If either side got disconnected, try to recover.
        # (Implementations may raise on use; we handle both styles.)
        try:
            if hasattr(self.mqtt, "is_connected") and not self.mqtt.is_connected():
                raise RuntimeError("MQTT not connected")
            if self.modbus is not None and hasattr(self.modbus, "is_connected") and not self.modbus.is_connected():
                raise RuntimeError("Modbus not connected")
        except Exception:
            self._ensure_connections()

        reconnect_attempted = False
        missing = 0

        for sensor in sensors:
            if self._stop:
                break
            if self.modbus is None:
                break

            value: Optional[object]
            try:
                value = self.modbus.read_sensor(sensor)
            except Exception as e:
                key = self._sensor_key(sensor)
                log.warning("Read failed for %s: %s", key, e)

                # Reconnect at most once per poll cycle to avoid rapid reconnect loops
                # that can leave the RTU bus in a noisy state.
                if not reconnect_attempted:
                    reconnect_attempted = True
                    try:
                        self.modbus.close()
                    except Exception:
                        pass
                    self._ensure_connections()
                    # Retry this sensor once after reconnect
                    try:
                        value = self.modbus.read_sensor(sensor)
                    except Exception as e2:
                        log.warning("Read failed after reconnect for %s: %s", key, e2)
                        break
                else:
                    break

            if value is None:
                missing += 1
                continue

            # If the RTU stream is temporarily misaligned, values can be wildly out of range.
            # Keep publishing minimal, and let the next poll recover.
            if isinstance(value, (int, float)) and (value != value):  # NaN check
                continue

            topic = self._sensor_topic(sensor)
            try:
                self.mqtt.publish(topic, value)
                log.debug("Published %s = %s", topic, value)
            except Exception as e:
                log.warning("Publish failed for %s: %s", topic, e)
                self._ensure_connections()
                continue

        if missing:
            log.warning("No value for %s sensor(s) in this poll cycle", missing)

        # keep availability fresh (in case broker restarted and retained wasn't set)
        try:
            self._publish_availability("online")
        except Exception:
            pass


# ---- CLI entrypoint ----

def _load_settings(config_path: str | Path) -> Settings:
    path = Path(config_path).expanduser()
    return Settings.load(path)


def _configure_logging(level: str = "INFO") -> None:
    lvl = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=lvl,
        format="%(asctime)s [%(levelname)s] %(name)s | %(message)s",
    )


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entry point.

    Usage examples:
      python -m deye2mqtt --config ~/.config/deye2mqtt/config.yaml
      DEYE2MQTT_CONFIG=~/.config/deye2mqtt/config.yaml python -m deye2mqtt
    """

    parser = argparse.ArgumentParser(prog="deye2mqtt", description="Deye Modbus RTU to MQTT bridge")
    parser.add_argument(
        "--config",
        default=os.environ.get("DEYE2MQTT_CONFIG")
        or os.environ.get("DEYE2MQTT_SETTINGS")
        or "~/.config/deye2mqtt/config.yaml",
        help="Path to YAML config (env: DEYE2MQTT_CONFIG)",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("DEYE2MQTT_LOG_LEVEL", "INFO"),
        help="Logging level (DEBUG, INFO, WARNING, ERROR)",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    _configure_logging(args.log_level)

    settings = _load_settings(args.config)
    runner = Runner(settings)
    runner.start()
