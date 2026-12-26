import json
import logging
import socket
from typing import Any, Mapping

import paho.mqtt.client as mqtt


log = logging.getLogger(__name__)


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

        self._client = mqtt.Client(client_id=self.client_id, clean_session=True, transport=transport)

        if transport == "websockets":
            self._client.ws_set_options(path="/" + ws_path.lstrip("/"))
        if tls:
            # Verifies the server certificate against the system CA store.
            self._client.tls_set()

        if username:
            self._client.username_pw_set(username, password)

        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect

        log.debug("MQTT client initialized")

    # ------------------------------------------------------------------

    def connect(self) -> None:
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
        self._client.loop_stop()
        self._client.disconnect()

    # ------------------------------------------------------------------

    def publish(
        self,
        sensor_key: str,
        value,
        unit: str | None = None,
        retain: bool = False,
        json_payload: bool = False,
        qos: int = 0,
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

    def _on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            log.info("MQTT connected successfully")
            # Mark bridge online (retained) if availability is configured.
            status_topic = getattr(self, "_status_topic", None)
            if status_topic:
                try:
                    client.publish(status_topic, payload="online", qos=0, retain=True)
                except Exception:
                    log.exception("Failed to publish online status")
        else:
            log.error("MQTT connection failed (rc=%s)", rc)

    @staticmethod
    def _on_disconnect(client, userdata, rc):
        if rc != 0:
            log.warning("MQTT disconnected unexpectedly (rc=%s)", rc)
        else:
            log.info("MQTT disconnected cleanly")
