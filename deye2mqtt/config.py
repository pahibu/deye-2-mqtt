"""
Global configuration defaults for deye2mqtt.

Security note:
- Keep this file free of real credentials and local identifiers.
- Use YAML config outside the repository for production values.

This module is intentionally simple:
- no I/O
- no environment parsing
- no business logic

Other parts of the application may import this and override values
(e.g. via env vars, CLI args, or YAML later).
"""

# -------------------------
# Modbus / Deye connection
# -------------------------

MODBUS = {
    # Keep as placeholder in repo; set real adapter path in local config.
    "port": "/dev/serial/by-id/usb-REPLACE_WITH_YOUR_ADAPTER",
    "baudrate": 9600,
    "parity": "N",          # N or E are common for Deye
    "stopbits": 1,
    "bytesize": 8,
    "timeout": 2.0,
    "unit_id": 1,           # Deye Modbus ID
}

# -------------------------
# MQTT settings
# -------------------------

MQTT = {
    "host": "127.0.0.1",
    "port": 1883,
    "username": None,       # set to string if needed
    "password": None,       # set to string if needed
    "base_topic": "deye",
    "retain": True,
    "qos": 0,
}

# -------------------------
# Runtime behaviour
# -------------------------

RUNTIME = {
    "poll_interval_seconds": 5,
    "log_level": "INFO",    # DEBUG, INFO, WARNING, ERROR
}

# -------------------------
# Safety / sanity limits
# (optional, used later)
# -------------------------

LIMITS = {
    "grid_power_w": (-30000, 30000),
    "battery_soc_pct": (0, 100),
}
