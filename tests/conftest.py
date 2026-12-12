"""Shared fixtures: a fake ESPHome RF bridge and a configured fan."""

from __future__ import annotations

from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant, ServiceCall

from custom_components.rf_ceiling_fan import const
from custom_components.rf_ceiling_fan.const import (
    CONF_BRIDGE,
    CONF_COMMANDS,
    CONF_DIP,
    CONF_FREQUENCY,
    CONF_LABELS,
    CONF_PRESET,
    DOMAIN,
    RAW_EVENT,
)
from custom_components.rf_ceiling_fan.rf import CHUNGEAR_FREQUENCY, chungear_commands

BRIDGE = "fan_bridge"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration from custom_components."""


@pytest.fixture(autouse=True)
def fast_timing(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Shrink every listen window and skip the radio hold time."""
    monkeypatch.setattr(const, "IDENTIFY_DWELL", 0.15)
    monkeypatch.setattr(const, "IDENTIFY_PASSES", 1)
    monkeypatch.setattr(const, "SCAN_DWELL", 0.15)
    monkeypatch.setattr(const, "LEARN_TIMEOUT", 0.3)
    monkeypatch.setattr(const, "LEARN_QUIET", 0.1)
    monkeypatch.setattr(const, "LEARN_MAX", 0.5)
    with patch(
        "custom_components.rf_ceiling_fan.Sender._wait", new=AsyncMock()
    ):
        yield


def frame_text(timings: list[int]) -> str:
    return ",".join(str(v) for v in timings)


def custom_frame(code: int, unit: int = 350) -> list[int]:
    """A made-up 16-bit remote frame, unlike any Chungear one."""
    t = [unit * 3]
    for b in range(15, -1, -1):
        t += [-unit * 2, unit] if (code >> b) & 1 else [-unit, unit * 2]
    return t


class FakeBridge:
    """Registers esphome.<bridge>_send_raw / _send_raw_power / _listen."""

    def __init__(self, hass: HomeAssistant, name: str = BRIDGE) -> None:
        self.hass = hass
        self.name = name
        self.sends: list[dict[str, Any]] = []
        self.listens: list[dict[str, Any]] = []
        # Frames the "remote" sends while the bridge listens for learning:
        # {frequency: [frame, ...]}; None as the key means any frequency.
        self.remote: dict[float | None, list[list[int]]] = {}
        self.fail_send = False
        self.fail_listen = 0  # listen calls left to fail

    def register(self, power: bool = True, listen: bool = True) -> None:
        reg = self.hass.services.async_register
        reg("esphome", f"{self.name}_send_raw", self._send)
        if power:
            reg("esphome", f"{self.name}_send_raw_power", self._send)
        if listen:
            reg("esphome", f"{self.name}_listen", self._listen)

    def unregister(self) -> None:
        for suffix in ("_send_raw", "_send_raw_power", "_listen"):
            self.hass.services.async_remove("esphome", self.name + suffix)

    async def _send(self, call: ServiceCall) -> None:
        if self.fail_send:
            raise ConnectionError("bridge offline")
        self.sends.append({"service": call.service, **call.data})

    async def _listen(self, call: ServiceCall) -> None:
        if self.fail_listen:
            self.fail_listen -= 1
            raise ConnectionError("not ready")
        self.listens.append(dict(call.data))
        if not call.data["learning"]:
            return
        freq = call.data["frequency"]
        frames = self.remote.get(freq, self.remote.get(None))
        if frames:
            self.hass.loop.call_later(0.02, self._play, frames, freq)

    def _play(self, frames: list[list[int]], freq: float) -> None:
        for frame in frames:
            if isinstance(frame, dict):  # raw event data, e.g. a malformed one
                self.hass.bus.async_fire(RAW_EVENT, {"frequency": freq, **frame})
                continue
            self.hass.bus.async_fire(
                RAW_EVENT,
                {"timings": frame_text(frame), "frequency": freq, "gap": 14832},
            )


@pytest.fixture
def bridge(hass: HomeAssistant) -> FakeBridge:
    fake = FakeBridge(hass)
    fake.register()
    return fake


def chungear_data(dip: int = 5) -> dict[str, Any]:
    commands = chungear_commands(dip)
    commands["custom_breeze"] = {"timings": custom_frame(0xA5A5), "gap": 12000}
    return {
        CONF_BRIDGE: BRIDGE,
        CONF_FREQUENCY: CHUNGEAR_FREQUENCY,
        CONF_DIP: dip,
        CONF_PRESET: "Chungear E01BT-S",
        CONF_COMMANDS: commands,
        CONF_LABELS: {"custom_breeze": "Breeze"},
    }


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    mock = MockConfigEntry(
        domain=DOMAIN,
        title="Kitchen",
        data=chungear_data(),
        unique_id="kitchen",
        version=2,
    )
    mock.add_to_hass(hass)
    return mock


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def remote_press(hass: HomeAssistant, timings: list[int], freq: float = CHUNGEAR_FREQUENCY) -> None:
    hass.bus.async_fire(RAW_EVENT, {"timings": frame_text(timings), "frequency": freq})
