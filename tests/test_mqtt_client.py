"""MQTT over WebSockets, as needed behind an HTTP proxy (e.g. Gateway API HTTPRoute)."""

import base64
import hashlib
import socket
import ssl
import threading

import pytest

from deye2mqtt.mqtt_client import MqttClient


def test_mqtt_over_websockets():
    """The client must do the HTTP upgrade first and then speak MQTT in WebSocket frames."""
    server = socket.create_server(("127.0.0.1", 0))
    request_lines = []

    def serve():
        conn, _ = server.accept()
        stream = conn.makefile("rwb")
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
        stream.write(b"\x82\x04" + b"\x20\x02\x00\x00")  # binary frame with MQTT CONNACK
        stream.flush()
        stream.read()

    threading.Thread(target=serve, daemon=True).start()

    port = server.getsockname()[1]
    client = MqttClient({"host": "127.0.0.1", "port": port, "transport": "websockets", "ws_path": "broker"})
    connected = threading.Event()
    on_connect = client._client.on_connect

    def signal(*args):
        on_connect(*args)
        if args[3] == 0:
            connected.set()

    client._client.on_connect = signal
    client.connect()
    try:
        assert connected.wait(5)
    finally:
        client.disconnect()
        server.close()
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
