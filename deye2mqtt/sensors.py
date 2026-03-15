"""Built-in fallback sensor map for Deye Modbus -> MQTT.

The entries below intentionally mirror `config/config.production.yaml` so
fallback behavior and debug labeling stay consistent with the documented YAML.
"""

from dataclasses import dataclass
from typing import Dict, List


@dataclass
class Sensor:
    key: str
    name: str
    register: int
    count: int = 1
    table: str = "holding"  # holding | input
    dtype: str = "u16"      # u16 | s16 | u32 | s32
    scale: float = 1.0
    unit: str = ""
    device_class: str | None = None
    state_class: str | None = None


SENSORS: List[Sensor] = [
    # Power
    Sensor("grid_power_w", "Grid power", 625, dtype="s16", scale=1, unit="W", device_class="power"),
    Sensor("load_total_power_w", "Load total power", 653, dtype="s16", scale=1, unit="W"),
    Sensor("ups_load_total_power_w", "UPS load total power", 643, dtype="u16", scale=1, unit="W"),
    Sensor("grid_inside_power_w", "Grid inside power", 608, dtype="s16", scale=1, unit="W"),
    Sensor("smart_load_total_power_w", "Smart load total power", 667, dtype="u16", scale=1, unit="W"),
    Sensor("pv1_power_w", "PV1 power", 672, dtype="u16", scale=1, unit="W"),
    Sensor("pv2_power_w", "PV2 power", 673, dtype="u16", scale=1, unit="W"),

    # Battery
    Sensor("battery_voltage_v", "Battery voltage", 587, dtype="u16", scale=0.01, unit="V"),
    Sensor("battery_soc_pct", "Battery SOC", 588, dtype="u16", scale=1, unit="%", device_class="battery"),
    Sensor("battery_power_w", "Battery power", 590, dtype="s16", scale=1, unit="W"),
    Sensor("battery_current_a", "Battery current", 591, dtype="s16", scale=0.01, unit="A"),

    # Grid meta
    Sensor("grid_voltage_l1_v", "Grid voltage L1", 598, dtype="u16", scale=0.1, unit="V"),
    Sensor("grid_voltage_l2_v", "Grid voltage L2", 599, dtype="u16", scale=0.1, unit="V"),
    Sensor("grid_voltage_l3_v", "Grid voltage L3", 600, dtype="u16", scale=0.1, unit="V"),
    Sensor("grid_frequency_hz", "Grid frequency", 609, dtype="u16", scale=0.01, unit="Hz"),

    # Smart load
    Sensor("smart_load_voltage_l1_v", "Smart load voltage L1", 640, dtype="u16", scale=0.1, unit="V"),
    Sensor("smart_load_voltage_l2_v", "Smart load voltage L2", 641, dtype="u16", scale=0.1, unit="V"),
    Sensor("smart_load_voltage_l3_v", "Smart load voltage L3", 642, dtype="u16", scale=0.1, unit="V"),
]


def sensors_by_key() -> Dict[str, Sensor]:
    """Helper lookup"""
    return {s.key: s for s in SENSORS}
