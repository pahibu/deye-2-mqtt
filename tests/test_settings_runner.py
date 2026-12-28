"""Configuration compatibility and runner mode safety without external services."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from deye2mqtt.runner import Runner, main
from deye2mqtt.modbus_ivg_reader import ModbusIVGReader
from deye2mqtt.sensors import SENSORS
from deye2mqtt.settings import Settings


@pytest.fixture
def clients(monkeypatch):
    active = Mock()
    mqtt = Mock()
    monkeypatch.setattr("deye2mqtt.runner.ModbusClient", active)
    monkeypatch.setattr("deye2mqtt.runner.MqttClient", mqtt)
    return active, mqtt


def test_empty_configuration_defaults(tmp_path):
    path = tmp_path / "empty.yaml"
    path.write_text("", encoding="utf-8")
    settings = Settings.load(str(path))
    assert settings.mqtt == {}
    assert settings.modbus == {}
    assert settings.sensors == []
    assert settings.poll_interval == 5


@pytest.mark.parametrize("key", ["interval", "interval_s"])
def test_legacy_and_current_poll_interval(key):
    assert Settings({"poll": {key: "2.5"}}, "").poll_interval == 2.5


def test_interval_s_has_priority():
    assert Settings({"poll": {"interval": 9, "interval_s": 3}}, "").poll_interval == 3


def test_config_path_priority_and_expansion(tmp_path, monkeypatch):
    default = tmp_path / ".config/deye2mqtt/config.yaml"
    default.parent.mkdir(parents=True)
    default.write_text("poll: {interval: 1}", encoding="utf-8")
    env_path = tmp_path / "env.yaml"
    env_path.write_text("poll: {interval: 2}", encoding="utf-8")
    explicit = tmp_path / "explicit.yaml"
    explicit.write_text("poll: {interval: 3}", encoding="utf-8")
    monkeypatch.setattr("deye2mqtt.settings.os.path.expanduser", lambda path: (
        str(tmp_path / path[2:]) if path.startswith("~/") else path
    ))
    monkeypatch.delenv("DEYE2MQTT_CONFIG", raising=False)
    assert Settings.load().poll_interval == 1
    monkeypatch.setenv("TEST_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("DEYE2MQTT_CONFIG", "$TEST_CONFIG_DIR/env.yaml")
    assert Settings.load().poll_interval == 2
    assert Settings.load(str(explicit)).poll_interval == 3


def test_missing_configuration_raises(tmp_path):
    with pytest.raises(FileNotFoundError, match="Config not found"):
        Settings.load(str(tmp_path / "missing.yaml"))


def test_non_mapping_configuration_rejected(tmp_path):
    path = tmp_path / "invalid.yaml"
    path.write_text("- invalid", encoding="utf-8")
    with pytest.raises(ValueError, match="mapping"):
        Settings.load(str(path))


def test_default_runner_is_passive_and_uses_builtin_sensors(clients):
    active, _ = clients
    runner = Runner(Settings({}, ""))
    assert runner.mode == "ivg_reader"
    assert runner.modbus is None
    assert tuple(runner._iter_sensors()) == tuple(SENSORS)
    runner.shutdown()
    active.assert_not_called()


@pytest.mark.parametrize("mode", ["ivg_reader", "reader", {"type": "ivg_reader"}])
def test_passive_mode_lifecycle_cannot_create_an_active_client(mode, clients, monkeypatch):
    active, mqtt = clients
    active.side_effect = AssertionError("Passive mode created an active Modbus client")
    settings = SimpleNamespace(mode=mode, modbus={"port": "synthetic-port"}, mqtt={}, sensors=[])
    runner = Runner(settings)
    reader = Mock(spec=ModbusIVGReader)
    # End after one reader iteration, without a real serial device or background loop.
    reader.start.side_effect = lambda **kwargs: runner.request_stop()
    reader.read_sensor.return_value = None
    monkeypatch.setattr("deye2mqtt.modbus_ivg_reader.ModbusIVGReader", Mock(return_value=reader))
    runner.start()
    assert runner.modbus is None
    reader.start.assert_called_once()
    reader.close.assert_called_once()
    active.assert_not_called()
    mqtt.return_value.close.assert_called_once()


def test_explicit_polling_mode_remains_available(clients):
    active, _ = clients
    settings = SimpleNamespace(mode="polling", modbus={"port": "synthetic-port"}, mqtt={}, sensors=[])
    runner = Runner(settings)
    assert runner.mode == "polling"
    assert runner.modbus is active.return_value
    runner.shutdown()
    active.return_value.close.assert_called_once()


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="PR #2: Settings does not expose YAML mode")
def test_yaml_polling_mode_is_selected(tmp_path, clients):
    path = tmp_path / "polling.yaml"
    path.write_text("mode: {type: polling}", encoding="utf-8")
    assert Runner(Settings.load(str(path))).mode == "polling"


@pytest.mark.xfail(strict=True, raises=pytest.fail.Exception, reason="Unknown modes currently select the active client")
def test_unknown_mode_is_rejected_before_active_client_initialization(clients):
    active, _ = clients
    settings = SimpleNamespace(mode="ivg_reder", modbus={}, mqtt={}, sensors=[])
    with pytest.raises(ValueError):
        Runner(settings)
    active.assert_not_called()


@pytest.mark.parametrize("definition", [
    {"register": 100}, {"register": "holding", "address": 100},
    {"table": "holding", "address": 100}, {"reg": 100},
])
def test_sensor_configuration_compatibility(definition, clients):
    runner = Runner(Settings({"sensors": [{"key": "test", "type": "s16", **definition}]}, ""))
    sensor, = runner._iter_sensors()
    assert (sensor["register"], sensor["table"], sensor["dtype"]) == (100, "holding", "s16")


def test_cli_config_argument_overrides_environment(tmp_path, monkeypatch):
    explicit = tmp_path / "cli.yaml"
    explicit.write_text("poll: {interval: 3}", encoding="utf-8")
    monkeypatch.setenv("DEYE2MQTT_CONFIG", str(tmp_path / "missing.yaml"))
    factory = Mock()
    monkeypatch.setattr("deye2mqtt.runner.Runner", factory)
    main(["--config", str(explicit), "--log-level", "WARNING"])
    assert factory.call_args.args[0].poll_interval == 3
    factory.return_value.start.assert_called_once()
