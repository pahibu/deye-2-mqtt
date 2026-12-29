"""MQTT connection: WebSockets (e.g. behind a Gateway API HTTPRoute), TLS and error reporting."""

import base64
import hashlib
import socket
import ssl
import threading
import time

import pytest

from deye2mqtt.mqtt_client import MqttClient

NOT_AUTHORIZED = 0x87
SOCKET_TIMEOUT_S = 5


@pytest.fixture
def listen():
    """Handle one local connection in a thread. Closes all server sockets after the test."""
    running = []

    def start(handler) -> int:
        server = socket.create_server(("127.0.0.1", 0))
        server.settimeout(SOCKET_TIMEOUT_S)

        def serve():
            conn, _ = server.accept()
            conn.settimeout(SOCKET_TIMEOUT_S)
            with conn, conn.makefile("rwb") as stream:
                handler(stream)

        thread = threading.Thread(target=serve, daemon=True)
        running.append((server, thread))
        thread.start()
        return server.getsockname()[1]

    yield start

    for server, thread in running:
        thread.join(2 * SOCKET_TIMEOUT_S)
        server.close()


@pytest.fixture
def fake_broker(listen):
    """MQTT 5 broker that answers with the given reason codes. Returns its port."""

    def start(connack: int = 0, puback: int = 0) -> int:
        def handler(stream):
            while head := stream.read(2):  # all packets in these tests are shorter than 128 bytes
                body = stream.read(head[1])
                if head[0] >> 4 == 1:  # CONNECT
                    stream.write(bytes([0x20, 3, 0, connack, 0]))
                elif head[0] >> 4 == 3:  # PUBLISH with QoS 1
                    topic_len = int.from_bytes(body[:2], "big")
                    stream.write(bytes([0x40, 3]) + body[2 + topic_len : 4 + topic_len] + bytes([puback]))
                stream.flush()

        return listen(handler)

    return start


def test_mqtt_over_websockets(listen):
    """The client must do the HTTP upgrade first and then speak MQTT in WebSocket frames."""
    request_lines = []

    def handler(stream):
        headers = {}
        request_lines.append(stream.readline().decode().strip())
        while line := stream.readline().decode().strip():
            name, value = line.split(":", 1)
            headers[name.lower()] = value.strip()
        key = headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
        stream.write(
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Protocol: mqtt\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode()
        )
        stream.write(b"\x82\x05" + b"\x20\x03\x00\x00\x00")  # binary frame with MQTT CONNACK
        stream.flush()
        stream.read()

    client = MqttClient({"host": "127.0.0.1", "port": listen(handler), "transport": "websockets", "ws_path": "broker"})
    client.connect()  # raises if the broker doesn't confirm the connection
    client.disconnect()
    assert request_lines == ["GET /broker HTTP/1.1"]


def test_tls_verifies_certificates():
    context = MqttClient({"host": "localhost", "tls": True})._client._ssl_context
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname


def test_defaults_stay_plain_tcp():
    client = MqttClient({"host": "localhost"})
    assert (client.transport, client.tls) == ("tcp", False)


def test_unknown_transport_is_rejected():
    with pytest.raises(ValueError, match="mqtt.transport"):
        MqttClient({"host": "localhost", "transport": "wss"})


def connect_and_publish(port: int) -> None:
    client = MqttClient({"host": "127.0.0.1", "port": port, "username": "readonly", "password": "x"})
    client.connect()
    try:
        client.publish("deye/soc", 80)
        time.sleep(0.5)
    finally:
        client.disconnect()


def test_missing_write_permission_is_logged(fake_broker, caplog):
    connect_and_publish(fake_broker(puback=NOT_AUTHORIZED))
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1  # throttled, not one line per message
    assert "Not authorized" in errors[0] and "'readonly'" in errors[0] and "'deye/#'" in errors[0]


def test_accepted_messages_cause_no_errors(fake_broker, caplog):
    caplog.set_level("INFO")
    connect_and_publish(fake_broker())
    assert "accepts published messages" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= 30]


def test_wrong_login_raises(fake_broker):
    client = MqttClient({"host": "127.0.0.1", "port": fake_broker(connack=NOT_AUTHORIZED), "username": "nobody"})
    with pytest.raises(ConnectionError, match="Not authorized.*nobody"):
        client.connect()
