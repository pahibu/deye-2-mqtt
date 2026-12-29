"""Published MQTT topics contain the base topic exactly once."""

from unittest.mock import Mock

from deye2mqtt.runner import Runner
from deye2mqtt.settings import Settings


def test_base_topic_is_not_duplicated():
    runner = Runner(Settings({
        "mqtt": {"host": "localhost", "base_topic": "deye"},
        "sensors": [{"key": "battery_soc", "register": 588}],
    }, ""))
    runner.mqtt._client = Mock()  # no broker needed
    runner.reader = Mock()
    runner.reader.read_sensor.return_value = 80

    runner.publish_reader_once(runner._iter_sensors())
    runner._publish_availability("online")

    topics = [call.args[0] for call in runner.mqtt._client.publish.call_args_list]
    assert topics == ["deye/battery_soc", "deye/status"]
