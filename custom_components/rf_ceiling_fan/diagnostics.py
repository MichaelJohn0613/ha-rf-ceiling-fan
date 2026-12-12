"""Diagnostics: what the fan learned and what the bridge currently offers.

The raw RF timings (and the DIP code they are built from) are left out: with
them anyone could replay this fan's remote. Pulse counts and gaps are enough
to debug a capture.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import RFCeilingFanConfigEntry, bridge_service, get_hub
from .const import (
    CONF_BRIDGE,
    CONF_COMMANDS,
    CONF_DIP,
    CONF_FREQUENCY,
    CONF_LABELS,
    CONF_PRESET,
    LISTEN_SUFFIX,
    SEND_POWER_SUFFIX,
    SEND_SUFFIX,
)

REDACTED = "**REDACTED**"


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: RFCeilingFanConfigEntry
) -> dict[str, Any]:
    data = entry.runtime_data
    actions = {
        "send_raw": SEND_SUFFIX,
        "send_raw_power": SEND_POWER_SUFFIX,
        "listen": LISTEN_SUFFIX,
    }
    return {
        "entry": {
            "title": entry.title,
            "version": entry.version,
            "bridge": entry.data[CONF_BRIDGE],
            "frequency": entry.data[CONF_FREQUENCY],
            "preset": entry.data.get(CONF_PRESET),
            "dip": REDACTED if CONF_DIP in entry.data else None,
            "labels": entry.data.get(CONF_LABELS, {}),
            "options": dict(entry.options),
        },
        "commands": {
            command: {"pulses": len(template["timings"]), "gap_us": template["gap"]}
            for command, template in entry.data[CONF_COMMANDS].items()
        },
        "bridge_actions": {
            name: hass.services.has_service("esphome", bridge_service(entry, suffix))
            for name, suffix in actions.items()
        },
        "state": {
            "light_on": data.light_on,
            "fan_speed": data.fan_speed,
            "queued": list(data.sender.queue),
            "send_failing": data.sender.failing,
            "receiver_frequency": get_hub(hass).home_frequency(),
        },
    }
