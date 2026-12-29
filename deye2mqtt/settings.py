from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


def _expand(p: str) -> str:
    return os.path.expanduser(os.path.expandvars(p))


@dataclass
class Settings:
    raw: dict[str, Any]
    config_path: str

    @classmethod
    def load(cls, path: str | None = None) -> "Settings":
        # Priority: explicit path -> env var -> default path
        cfg_path = path or os.getenv("DEYE2MQTT_CONFIG", "~/.config/deye2mqtt/config.yaml")
        cfg_path = _expand(cfg_path)

        p = Path(cfg_path)
        if not p.exists():
            raise FileNotFoundError(
                f"Config not found: {cfg_path}\n"
                f"Set DEYE2MQTT_CONFIG or create ~/.config/deye2mqtt/config.yaml"
            )

        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ValueError("Config root must be a YAML mapping/dict.")

        return cls(raw=data, config_path=str(p))

    @property
    def mode(self) -> Any:
        """Operating mode, e.g. {"type": "polling"} or just "polling"."""
        return self.raw.get("mode")

    @property
    def mqtt(self) -> dict[str, Any]:
        return self.raw.get("mqtt", {})

    @property
    def modbus(self) -> dict[str, Any]:
        return self.raw.get("modbus", {})

    @property
    def poll(self) -> dict[str, Any]:
        return self.raw.get("poll", {})

    @property
    def sensors(self) -> list[dict[str, Any]]:
        return self.raw.get("sensors", []) or []

    @property
    def poll_interval(self) -> float:
        """Poll interval in seconds.

        Supported config:
          poll:
            interval: 5

        Also accepts `interval_s`.
        """
        poll = self.poll or {}
        val = poll.get("interval_s", poll.get("interval", 5))
        return float(val)