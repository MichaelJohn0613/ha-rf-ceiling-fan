"""The add-a-fan flow, options, reconfigure and diagnostics."""

from __future__ import annotations

from typing import Any

from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.rf_ceiling_fan import get_hub
from custom_components.rf_ceiling_fan.const import (
    CONF_BRIDGE,
    CONF_COMMANDS,
    CONF_TX_POWER,
    DOMAIN,
)
from custom_components.rf_ceiling_fan.rf import CHUNGEAR_FREQUENCY, chungear_commands

from .conftest import BRIDGE, FakeBridge, custom_frame, setup_entry

HELD = 6  # frames heard while a button is held


def held(timings: list[int]) -> list[list[int]]:
    return [timings] * HELD


async def start(hass: HomeAssistant, name: str = "Kitchen") -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": name}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "ready"
    return result


async def go(hass: HomeAssistant, result: dict[str, Any], data: Any = None) -> dict[str, Any]:
    """Advance a flow, waiting out any progress step."""
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    while result["type"] is FlowResultType.SHOW_PROGRESS:
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    return result


async def menu(hass: HomeAssistant, result: dict[str, Any], option: str) -> dict[str, Any]:
    return await go(hass, result, {"next_step_id": option})


async def test_no_bridge(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_bridge"


async def test_choose_between_bridges(hass: HomeAssistant, bridge: FakeBridge) -> None:
    FakeBridge(hass, "attic").register()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": " Den ", CONF_BRIDGE: BRIDGE}
    )
    assert result["step_id"] == "ready"
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_identify_known_remote(hass: HomeAssistant, bridge: FakeBridge) -> None:
    bridge.remote[CHUNGEAR_FREQUENCY] = held(chungear_commands(9)["low"]["timings"])
    result = await start(hass)
    result = await menu(hass, result, "identify")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kitchen"
    assert result["data"]["dip"] == 9
    assert result["data"]["preset"] == "Chungear E01BT-S"
    assert result["data"][CONF_BRIDGE] == BRIDGE
    await hass.async_block_till_done(wait_background_tasks=True)
    # The bridge is put back to normal listening afterwards
    assert bridge.listens[-1]["learning"] is False
    assert get_hub(hass).learning == 0


async def test_identify_then_learn_each_button(
    hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry
) -> None:
    # A fan already exists on another frequency: never compared against
    freq = 433.92
    bridge.remote[freq] = held(custom_frame(0x1111))
    result = await start(hass)
    result = await menu(hass, result, "identify")
    assert result["step_id"] == "button"
    assert result["description_placeholders"]["frequency"] == "433.92"

    # off: learned, ignoring a too-short frame and a frame with a bad gap
    bridge.remote[freq] = [
        {"timings": "500,-500,500"},
        {"timings": ",".join(map(str, custom_frame(0x0001))), "gap": "?"},
        *held(custom_frame(0x0001)),
    ]
    result = await menu(hass, result, "capture")
    assert result["step_id"] == "button"
    # on: same signal as off
    result = await menu(hass, result, "capture")
    assert result["step_id"] == "capture_failed"
    assert "same signal" in result["description_placeholders"]["reason"]
    result = await menu(hass, result, "skip")
    # low: nothing heard, then retried successfully
    bridge.remote.clear()
    result = await menu(hass, result, "capture")
    assert result["step_id"] == "capture_failed"
    assert result["description_placeholders"]["reason"] == "Nothing was received."
    bridge.remote[freq] = held(custom_frame(0x0002))
    result = await menu(hass, result, "capture")
    assert result["step_id"] == "button"
    # medium: too noisy to use
    bridge.remote[freq] = [custom_frame(0x0003), custom_frame(0x0004)[:20]]
    result = await menu(hass, result, "capture")
    assert result["step_id"] == "capture_failed"
    assert "not clean" in result["description_placeholders"]["reason"]
    result = await menu(hass, result, "skip")
    # high, light, dim, reverse: skipped
    for _ in range(4):
        result = await menu(hass, result, "skip")
    assert result["step_id"] == "extras"

    # A custom button: first attempt fails and is cancelled, second works
    result = await menu(hass, result, "add_custom")
    assert result["step_id"] == "add_custom"
    bridge.remote.clear()
    result = await go(hass, result, {"label": "Breeze"})
    assert result["step_id"] == "custom_failed"
    result = await menu(hass, result, "extras")
    result = await menu(hass, result, "add_custom")
    bridge.remote[freq] = held(custom_frame(0x0005))
    result = await go(hass, result, {"label": "Breeze"})
    assert result["step_id"] == "extras"
    assert result["description_placeholders"]["added"] == "Breeze"

    result = await menu(hass, result, "finish")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert set(data[CONF_COMMANDS]) == {"off", "low", "custom_breeze"}
    assert data["labels"] == {"custom_breeze": "Breeze"}
    assert "dip" not in data
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_custom_names_are_unique(hass: HomeAssistant, bridge: FakeBridge) -> None:
    freq = 315.0
    result = await start(hass)
    result = await menu(hass, result, "frequency")
    result = await go(hass, result, {"frequency": "315"})
    for _ in range(8):
        result = await menu(hass, result, "skip")
    for code in (0x0010, 0x0020):
        result = await menu(hass, result, "add_custom")
        bridge.remote[freq] = held(custom_frame(code))
        result = await go(hass, result, {"label": "Timer"})
    result = await menu(hass, result, "finish")
    assert set(result["data"][CONF_COMMANDS]) == {"custom_timer", "custom_timer_2"}
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_identify_fails_then_dip_code(hass: HomeAssistant, bridge: FakeBridge) -> None:
    result = await start(hass)
    result = await menu(hass, result, "identify")
    assert result["step_id"] == "identify_failed"
    result = await menu(hass, result, "preset_manual")
    assert result["step_id"] == "preset_manual"
    result = await go(hass, result, {"dip": "0101"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["dip"] == 5
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_identify_bridge_error(hass: HomeAssistant, bridge: FakeBridge) -> None:
    result = await start(hass)
    bridge.fail_listen = 1
    result = await menu(hass, result, "identify")
    assert result["step_id"] == "identify_failed"
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_scan(hass: HomeAssistant, bridge: FakeBridge) -> None:
    result = await start(hass)
    result = await menu(hass, result, "frequency")
    assert result["step_id"] == "frequency"
    result = await go(hass, result, {"frequency": "scan"})
    assert result["step_id"] == "scan_failed"

    bridge.remote[315.0] = held(custom_frame(0x0F0F))
    result = await menu(hass, result, "scan")
    assert result["step_id"] == "button"
    assert result["description_placeholders"]["frequency"] == "315"
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_nothing_learned(hass: HomeAssistant, bridge: FakeBridge) -> None:
    result = await start(hass)
    result = await menu(hass, result, "frequency")
    result = await go(hass, result, {"frequency": "303.875"})
    for _ in range(8):
        result = await menu(hass, result, "skip")
    result = await menu(hass, result, "finish")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "nothing_learned"


async def test_remote_already_used(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    other = MockConfigEntry(
        domain=DOMAIN,
        title="Attic",
        data={**entry.data, "frequency": 433.92},
        version=2,
    )
    other.add_to_hass(hass)
    result = await start(hass, "Porch")
    result = await menu(hass, result, "preset_manual")
    result = await go(hass, result, {"dip": "0101"})  # the Kitchen remote
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert result["description_placeholders"] == {"other": "Kitchen"}


async def test_options_flow(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_TX_POWER: -10}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_TX_POWER: -10.0}

    # The current value is suggested; clearing it removes the option
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert entry.options == {}


async def test_reconfigure(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)
    FakeBridge(hass, "new_bridge").register()
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BRIDGE: "new_bridge"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_BRIDGE] == "new_bridge"
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_reconfigure_bridge_gone(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_bridge"

    # The old bridge is gone but another exists: it is offered by default
    FakeBridge(hass, "spare").register()
    result = await entry.start_reconfigure_flow(hass)
    assert result["data_schema"]({})[CONF_BRIDGE] == "spare"


async def test_diagnostics(hass: HomeAssistant, hass_client, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)
    diag = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert diag["entry"]["dip"] == "**REDACTED**"
    assert diag["commands"]["low"] == {"pulses": 25, "gap_us": 14832}
    assert "timings" not in str(diag)
    assert diag["bridge_actions"] == {"send_raw": True, "send_raw_power": True, "listen": True}
    assert diag["state"]["receiver_frequency"] == CHUNGEAR_FREQUENCY
