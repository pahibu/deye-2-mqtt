"""Validate YAML modes before creating clients or accessing a Modbus bus."""

from unittest.mock import Mock

import pytest

from deye2mqtt.runner import Runner
from deye2mqtt.settings import Settings


@pytest.fixture
def clients(monkeypatch):
    modbus = Mock()
    mqtt = Mock()
    monkeypatch.setattr("deye2mqtt.runner.ModbusClient", modbus)
    monkeypatch.setattr("deye2mqtt.runner.MqttClient", mqtt)
    return modbus, mqtt


def load_settings(tmp_path, yaml_text):
    path = tmp_path / "config.yaml"
    path.write_text(yaml_text, encoding="utf-8")
    return Settings.load(str(path))


@pytest.mark.parametrize("yaml_text, expected", [
    ("", "ivg_reader"),
    ("mode: null", "ivg_reader"),
    ('mode: ""', "ivg_reader"),
    ('mode: "  "', "ivg_reader"),
    ("mode: ivg_reader", "ivg_reader"),
    ('mode: " IVG_READER "', "ivg_reader"),
    ("mode: reader", "reader"),
    ("mode: {type: ivg_reader}", "ivg_reader"),
    ('mode: {type: " READER "}', "reader"),
])
def test_passive_yaml_modes_do_not_create_modbus_client(yaml_text, expected, tmp_path, clients):
    modbus, _ = clients
    runner = Runner(load_settings(tmp_path, yaml_text))
    assert runner.mode == expected
    assert runner.modbus is None
    modbus.assert_not_called()


@pytest.mark.parametrize("yaml_text", [
    "mode: polling",
    'mode: " POLLING "',
    "mode: {type: polling}",
    'mode: {type: " POLLING "}',
])
def test_explicit_polling_yaml_mode_creates_modbus_client(yaml_text, tmp_path, clients):
    modbus, _ = clients
    runner = Runner(load_settings(tmp_path, yaml_text))
    assert runner.mode == "polling"
    assert runner.modbus is modbus.return_value
    modbus.assert_called_once()


@pytest.mark.parametrize("yaml_text", [
    "mode: ivg_reder",
    "mode: poll",
    "mode: master",
    "mode: false",
    "mode: true",
    "mode: 0",
    "mode: []",
    "mode: [polling]",
    "mode: {}",
    "mode: {type: ivg_reder}",
    "mode: {type: null}",
    "mode: {type: false}",
    "mode: {type: [polling]}",
    "mode: {unexpected: polling}",
])
def test_invalid_yaml_mode_is_rejected_before_client_creation(yaml_text, tmp_path, clients):
    modbus, mqtt = clients
    with pytest.raises(ValueError, match="Unknown operating mode"):
        Runner(load_settings(tmp_path, yaml_text))
    modbus.assert_not_called()
    mqtt.assert_not_called()
