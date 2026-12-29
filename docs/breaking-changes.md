# Breaking Changes

## MQTT Topic Structure

Previous versions accidentally applied `mqtt.base_topic` twice to messages
published through the runner. [PR #3: fix: topic path in mqtt](https://github.com/pahibu/deye-2-mqtt/pull/3)
corrects this: the base topic is now applied exactly once.

With the default `base_topic: "deye"`:

| Previous topic | New topic |
|---|---|
| `deye/deye/battery_soc_pct` | `deye/battery_soc_pct` |
| `deye/deye/status` | `deye/status` |
| `deye/deye/last_poll_epoch` | `deye/last_poll_epoch` |

Sensor keys, register mappings and payload formats remain unchanged. Custom base
topics are affected too: with `base_topic: "solar"`, for example,
`solar/solar/battery_soc_pct` becomes `solar/battery_soc_pct`.
**New installations require no migration.**

For existing installations:

1. **Recommended:** Update existing MQTT subscriptions, Home Assistant sensors,
   Node-RED flows, dashboards and automations to use the corrected topic structure.
2. **Backward compatibility:** To preserve previous sensor topics after upgrading,
   change your MQTT configuration to:

   ```yaml
   mqtt:
     base_topic: "deye/deye"
   ```

   This workaround also changes the **Last Will and Testament (LWT)** topic from
   `deye/status` to `deye/deye/status`. The LWT already used the base topic once;
   with the recommended migration, it stays at `deye/status`. **Review your
   availability configuration accordingly.** For custom base topics, repeat your
   original base topic in the same way.

[Back to README](../README.md)
