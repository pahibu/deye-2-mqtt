import json
import logging
import socket
import threading
import time
from typing import Any, Mapping

import paho.mqtt.client as mqtt


log = logging.getLogger(__name__)

CONNECT_TIMEOUT_S = 10.0
REJECT_LOG_INTERVAL_S = 60.0


class MqttClient:
    """
    Lightweight MQTT publisher for deye2mqtt.

    Responsibilities:
    - connect to broker
    - publish sensor values
    - keep topic structure consistent
    """

    def __init__(
        self,
        host: str | Mapping[str, Any],
        port: int = 1883,
        username: str | None = None,
        password: str | None = None,
        base_topic: str = "deye",
        client_id: str | None = None,
        keepalive: int = 60,
        transport: str = "tcp",
        tls: bool = False,
        ws_path: str = "/mqtt",
    ):
        # Some callers may pass the whole MQTT config mapping instead of a host string.
        # Accept that gracefully to avoid getaddrinfo() errors.
        cfg: Mapping[str, Any] | None = None
        if isinstance(host, Mapping):
            cfg = host
            host = str(cfg.get("host", ""))
            port = int(cfg.get("port", port))
            username = cfg.get("username", username) or None
            password = cfg.get("password", password) or None
            base_topic = str(cfg.get("base_topic", base_topic))
            transport = str(cfg.get("transport") or transport)
            tls = bool(cfg.get("tls", tls))
            ws_path = str(cfg.get("ws_path") or ws_path)

        host = str(host)
        if not host:
            raise ValueError("MQTT host is empty. Please set mqtt.host in config.")

        self.host = str(host)
        self.port = int(port)
        self.base_topic = str(base_topic).rstrip("/")
        self.client_id = client_id or f"deye2mqtt-{socket.gethostname()}"
        self.keepalive = keepalive

        transport = transport.strip().lower()
        if transport not in ("tcp", "websockets"):
            raise ValueError(f"mqtt.transport must be 'tcp' or 'websockets', got '{transport}'")
        self.transport = transport
        self.tls = tls

        # MQTT 5 with QoS 1: only then the broker reports messages it rejects (e.g. missing
        # write permission). With MQTT 3.1.1 they are dropped silently.
        self._client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=self.client_id,
            protocol=mqtt.MQTTv5,
            transport=transport,
        )

        if transport == "websockets":
            self._client.ws_set_options(path="/" + ws_path.lstrip("/"))
        if tls:
            # Verifies the server certificate against the system CA store.
            self._client.tls_set()

        if username:
            self._client.username_pw_set(username, password)

        self._client.on_connect = self._on_connect
        self._client.on_connect_fail = self._on_connect_fail
        self._client.on_disconnect = self._on_disconnect
        self._client.on_publish = self._on_publish

        self.username = username
        self._connack = threading.Event()
        self._connect_error: str | None = None
        self._accepted_logged = False
        self._rejected = 0
        self._reject_logged_at: float | None = None

        log.debug("MQTT client initialized")

    # ------------------------------------------------------------------

    def connect(self) -> None:
        """Connect and wait for the broker's answer. Raises ConnectionError if it refuses."""
        if self._client.is_connected():
            return
        self._client.loop_stop()
        self._connack.clear()
        self._connect_error = None

        # Must be configured BEFORE connecting.
        self.set_availability()
        log.info(
            "Connecting to MQTT broker %s:%s (%s%s)",
            self.host,
            self.port,
            self.transport,
            ", tls" if self.tls else "",
        )
        self._client.connect(self.host, self.port, self.keepalive)
        self._client.loop_start()

        if not self._connack.wait(CONNECT_TIMEOUT_S):
            self._connect_error = f"no answer from broker within {CONNECT_TIMEOUT_S:.0f}s"
        if self._connect_error:
            self._client.disconnect()
            self._client.loop_stop()
            raise ConnectionError(self._connect_error)

    def set_availability(self, topic: str | None = None) -> None:
        """Configure a Last-Will message so HA can see the bridge as online/offline."""
        self._status_topic = topic or f"{self.base_topic}/status"
        # publish 'offline' on unexpected disconnect
        self._client.will_set(self._status_topic, payload="offline", qos=0, retain=True)
        # If already connected, publish 'online' retained
        # (connect will call this before connect, so generally not needed until after connect)
        if getattr(self._client, 'is_connected', lambda: False)():
            try:
                self._client.publish(self._status_topic, payload="online", qos=0, retain=True)
            except Exception:
                log.exception("Failed to publish online status")

    def publish_raw(self, topic: str, payload: Any, retain: bool = False, qos: int = 0) -> None:
        """Publish a raw payload (dict -> JSON, other -> str) to an explicit topic."""
        if isinstance(payload, (dict, list)):
            data = json.dumps(payload)
        else:
            data = str(payload)
        self._client.publish(topic, data, qos=qos, retain=retain)

    def disconnect(self) -> None:
        log.info("Disconnecting from MQTT broker")
        self._client.disconnect()
        self._client.loop_stop()

    # ------------------------------------------------------------------

    def publish(
        self,
        sensor_key: str,
        value,
        unit: str | None = None,
        retain: bool = False,
        json_payload: bool = False,
        qos: int = 1,
    ) -> None:
        """
        Publish a single sensor value.

        Topic:
            <base_topic>/<sensor_key>

        Payload (JSON or plain value):
            {
              "value": <value>,
              "unit": "<unit>"
            }
            or just <value>
        """
        topic = f"{self.base_topic}/{sensor_key}"

        # Don't queue values while offline, they would arrive outdated after a reconnect.
        if not self._client.is_connected():
            log.debug("MQTT not connected, dropped %s", topic)
            return

        # Home Assistant MQTT sensors typically prefer a plain value payload.
        # JSON is optional for extensibility.
        if json_payload:
            payload: dict[str, Any] = {"value": value}
            if unit is not None:
                payload["unit"] = unit
            data = json.dumps(payload)
        else:
            data = str(value)

        self._client.publish(
            topic,
            data,
            qos=qos,
            retain=retain,
        )

        log.debug("MQTT publish %s -> %s", topic, data)

    # ------------------------------------------------------------------

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            self._connect_error = f"broker refused the connection: {reason_code} (user: {self.username or 'none'})"
            if self._connack.is_set():  # refused during an automatic reconnect
                log.error("MQTT connect failed: %s", self._connect_error)
            self._connack.set()
            return

        log.info("MQTT connected successfully")
        self._connect_error = None
        self._accepted_logged = False
        self._rejected = 0
        self._reject_logged_at = None

        # Mark bridge online (retained) if availability is configured.
        status_topic = getattr(self, "_status_topic", None)
        if status_topic:
            try:
                client.publish(status_topic, payload="online", qos=1, retain=True)
            except Exception:
                log.exception("Failed to publish online status")
        self._connack.set()

    def _on_connect_fail(self, client, userdata):
        log.warning("MQTT reconnect to %s:%s failed, retrying", self.host, self.port)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        if self._connect_error:
            return  # already reported
        if reason_code.is_failure:
            log.warning("MQTT disconnected unexpectedly: %s", reason_code)
        else:
            log.info("MQTT disconnected cleanly")

    def _on_publish(self, client, userdata, mid, reason_code, properties):
        """Broker's answer to a published message."""
        if not reason_code.is_failure:
            if not self._accepted_logged:
                self._accepted_logged = True
                log.info("MQTT broker accepts published messages")
            return

        self._rejected += 1
        now = time.monotonic()
        if self._reject_logged_at is None or now - self._reject_logged_at >= REJECT_LOG_INTERVAL_S:
            log.error(
                "MQTT broker rejected %s message(s): %s. Does user '%s' have write permission for '%s/#'?",
                self._rejected,
                reason_code,
                self.username or "none",
                self.base_topic,
            )
            self._reject_logged_at = now
            self._rejected = 0
