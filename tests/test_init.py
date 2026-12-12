"""Setup, sending, remote-follow, repairs and unloading."""

from __future__ import annotations

from datetime import timedelta
import logging
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_SERVICE_REGISTERED
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.rf_ceiling_fan import DATA_HUB, get_hub
from custom_components.rf_ceiling_fan.const import (
    BRIDGE_GRACE,
    CONF_TX_POWER,
    DOMAIN,
    RAW_EVENT,
)
from custom_components.rf_ceiling_fan.rf import CHUNGEAR_FREQUENCY

from .conftest import BRIDGE, FakeBridge, chungear_data, remote_press, setup_entry

FAN = "fan.kitchen"


async def test_setup_and_unload(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(FAN).state == "off"
    # Receiver pointed at the fan's frequency, not in learning mode
    assert bridge.listens[-1] == {"frequency": CHUNGEAR_FREQUENCY, "learning": False}

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert DATA_HUB not in hass.data


async def test_hub_kept_while_another_fan_loaded(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    other = MockConfigEntry(domain=DOMAIN, title="Den", data=chungear_data(6), unique_id="den", version=2)
    other.add_to_hass(hass)
    await setup_entry(hass, entry)  # sets up every fan of the domain
    assert other.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert DATA_HUB in hass.data
    assert list(get_hub(hass).entries) == [other.entry_id]


async def test_fan_commands(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)

    await hass.services.async_call("fan", "turn_on", {"entity_id": FAN}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    state = hass.states.get(FAN)
    assert state.state == "on"
    assert state.attributes["percentage"] == 100  # last speed defaults to high
    assert bridge.sends[-1]["service"] == f"{BRIDGE}_send_raw"
    assert bridge.sends[-1]["frequency"] == CHUNGEAR_FREQUENCY

    await hass.services.async_call(
        "fan", "set_percentage", {"entity_id": FAN, "percentage": 33}, blocking=True
    )
    assert hass.states.get(FAN).attributes["percentage"] == 33
    assert hass.states.get("switch.kitchen_low").state == "on"
    assert hass.states.get("switch.kitchen_high").state == "off"

    await hass.services.async_call(
        "fan", "set_percentage", {"entity_id": FAN, "percentage": 0}, blocking=True
    )
    assert hass.states.get(FAN).state == "off"

    await hass.services.async_call(
        "fan", "turn_on", {"entity_id": FAN, "percentage": 66}, blocking=True
    )
    assert hass.states.get(FAN).attributes["percentage"] == 66

    await hass.services.async_call("fan", "turn_off", {"entity_id": FAN}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(FAN).state == "off"
    assert hass.states.get("switch.kitchen_medium").state == "off"


async def test_fan_with_on_key(hass: HomeAssistant, bridge: FakeBridge) -> None:
    data = chungear_data()
    data["commands"]["on"] = data["commands"].pop("dim")
    mock = MockConfigEntry(domain=DOMAIN, title="Kitchen", data=data, version=2)
    mock.add_to_hass(hass)
    await setup_entry(hass, mock)

    await hass.services.async_call("fan", "turn_on", {"entity_id": FAN}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(FAN).state == "on"
    assert bridge.sends[-1]["timings"][:-1] == data["commands"]["on"]["timings"]

    # The real remote's "on" key: assume the last speed
    await hass.services.async_call("fan", "turn_off", {"entity_id": FAN}, blocking=True)
    remote_press(hass, data["commands"]["on"]["timings"])
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "on"


async def test_queue_keeps_latest_state(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)
    sender = entry.runtime_data.sender
    busy = hass.loop.create_future()
    sender._worker = busy  # pretend a transmission is in progress
    sender.submit("low")
    sender.submit("medium")  # a newer speed replaces the waiting one
    sender.submit("high")
    for _ in range(5):
        sender.submit("dim")  # toggles are kept, but capped
    assert list(sender.queue) == ["high", "dim", "dim", "dim"]

    busy.cancel()
    sender.submit("off")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not sender.queue
    assert len(bridge.sends) == 4  # dim x3, then off


async def test_unknown_command_skipped(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)
    entry.runtime_data.sender.submit("reverse")  # not learned on this remote
    await hass.async_block_till_done(wait_background_tasks=True)
    assert bridge.sends == []


async def test_bridge_offline_raises(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)
    bridge.unregister()
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call("fan", "turn_on", {"entity_id": FAN}, blocking=True)
    assert err.value.translation_key == "bridge_unavailable"
    assert hass.states.get(FAN).state == "off"


async def test_send_failure_logged_once(
    hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    await setup_entry(hass, entry)
    sender = entry.runtime_data.sender
    bridge.fail_send = True
    caplog.set_level(logging.INFO)
    for _ in range(2):
        sender.submit("low")
        await hass.async_block_till_done(wait_background_tasks=True)
    assert caplog.text.count("RF bridge is unavailable") == 1
    assert sender.failing

    bridge.fail_send = False
    sender.submit("low")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "RF bridge is available again" in caplog.text
    assert not sender.failing


async def test_tx_power(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    hass.config_entries.async_update_entry(entry, options={CONF_TX_POWER: -10.0})
    await setup_entry(hass, entry)
    entry.runtime_data.sender.submit("low")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert bridge.sends[-1]["service"] == f"{BRIDGE}_send_raw_power"
    assert bridge.sends[-1]["power"] == -10.0


async def test_tx_power_old_firmware_repair(
    hass: HomeAssistant, entry: MockConfigEntry, issue_registry: ir.IssueRegistry
) -> None:
    old = FakeBridge(hass)
    old.register(power=False)
    hass.config_entries.async_update_entry(entry, options={CONF_TX_POWER: 0.0})
    await setup_entry(hass, entry)
    issue_id = f"tx_power_unsupported_{entry.entry_id}"
    assert issue_registry.async_get_issue(DOMAIN, issue_id)

    entry.runtime_data.sender.submit("low")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert old.sends[-1]["service"] == f"{BRIDGE}_send_raw"
    assert "power" not in old.sends[-1]

    # Clearing the option clears the repair
    hass.config_entries.async_update_entry(entry, options={})
    await hass.async_block_till_done()
    assert not issue_registry.async_get_issue(DOMAIN, issue_id)


async def test_bridge_missing_repair(
    hass: HomeAssistant, entry: MockConfigEntry, issue_registry: ir.IssueRegistry
) -> None:
    await setup_entry(hass, entry)
    assert hass.states.get(FAN) is not None  # entities exist without the bridge
    issue_id = f"bridge_missing_{entry.entry_id}"
    assert not issue_registry.async_get_issue(DOMAIN, issue_id)

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=BRIDGE_GRACE + 1))
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id)

    # The bridge connects: repair cleared, receiver pointed
    fake = FakeBridge(hass)
    fake.register()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not issue_registry.async_get_issue(DOMAIN, issue_id)
    assert fake.listens[-1]["learning"] is False

    # Removing the fan removes its repairs
    hass.bus.async_fire(EVENT_SERVICE_REGISTERED, {"domain": "other", "service": "x"})
    ir.async_create_issue(
        hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.ERROR,
        translation_key="bridge_missing",
    )
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not issue_registry.async_get_issue(DOMAIN, issue_id)


async def test_bridge_appears_before_grace(
    hass: HomeAssistant, entry: MockConfigEntry, issue_registry: ir.IssueRegistry
) -> None:
    await setup_entry(hass, entry)
    FakeBridge(hass).register()
    await hass.async_block_till_done(wait_background_tasks=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=BRIDGE_GRACE + 1))
    await hass.async_block_till_done()
    assert not issue_registry.async_get_issue(DOMAIN, f"bridge_missing_{entry.entry_id}")


async def test_point_receiver_retries(
    hass: HomeAssistant, entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeBridge(hass)
    fake.fail_listen = 2
    fake.register()
    with patch("custom_components.rf_ceiling_fan.asyncio.sleep") as sleep:
        await setup_entry(hass, entry)
    assert sleep.call_count >= 2
    assert fake.listens[-1]["learning"] is False

    fake.listens.clear()
    fake.fail_listen = 6
    with patch("custom_components.rf_ceiling_fan.asyncio.sleep"):
        hass.bus.async_fire(
            EVENT_SERVICE_REGISTERED, {"domain": "esphome", "service": f"{BRIDGE}_listen"}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
    assert "could not point the bridge receiver" in caplog.text
    assert fake.listens == []


async def test_remote_follow(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)
    commands = entry.data["commands"]

    remote_press(hass, commands["medium"]["timings"])
    await hass.async_block_till_done()
    assert hass.states.get(FAN).attributes["percentage"] == 66

    remote_press(hass, commands["light"]["timings"])
    await hass.async_block_till_done()
    assert hass.states.get("light.kitchen_light").state == "on"
    # A held key repeats; it still counts as one press
    remote_press(hass, commands["light"]["timings"])
    await hass.async_block_till_done()
    assert hass.states.get("light.kitchen_light").state == "on"

    remote_press(hass, commands["off"]["timings"])
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "off"

    # Wrong frequency, garbage frequency, and an unknown frame are ignored
    remote_press(hass, commands["high"]["timings"], freq=433.92)
    hass.bus.async_fire(RAW_EVENT, {"timings": "1,2", "frequency": "x"})
    remote_press(hass, [500] * 40)
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "off"
    assert bridge.sends == []  # following the remote never transmits

    # While a flow is learning, frames are not treated as presses
    get_hub(hass).learning = 1
    remote_press(hass, commands["high"]["timings"])
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "off"
    get_hub(hass).learning = 0


async def test_light_and_sync(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)
    light = "light.kitchen_light"
    sync = "switch.kitchen_light_sync"

    await hass.services.async_call("light", "turn_on", {"entity_id": light}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(light).state == "on"
    assert hass.states.get(sync).state == "on"
    assert len(bridge.sends) == 1

    # Already on: nothing sent
    await hass.services.async_call("light", "turn_on", {"entity_id": light}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(bridge.sends) == 1

    # Sync corrects the belief without transmitting
    await hass.services.async_call("switch", "turn_off", {"entity_id": sync}, blocking=True)
    assert hass.states.get(light).state == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": sync}, blocking=True)
    assert hass.states.get(light).state == "on"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(bridge.sends) == 1

    await hass.services.async_call("light", "turn_off", {"entity_id": light}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(light).state == "off"
    assert len(bridge.sends) == 2
    await hass.services.async_call("light", "turn_off", {"entity_id": light}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(bridge.sends) == 2


async def test_speed_switches(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.kitchen_medium"}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get("switch.kitchen_medium").state == "on"
    assert hass.states.get(FAN).attributes["percentage"] == 66

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.kitchen_medium"}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(FAN).state == "off"


async def test_buttons(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    await setup_entry(hass, entry)
    # Keys the fan entity covers start disabled
    assert hass.states.get("button.kitchen_fan_high") is None
    assert hass.states.get("button.kitchen_light_dim") is not None

    await hass.services.async_call(
        "button", "press", {"entity_id": "button.kitchen_breeze"}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert bridge.sends[-1]["timings"][:-1] == entry.data["commands"]["custom_breeze"]["timings"]


async def test_restore_state(hass: HomeAssistant, bridge: FakeBridge, entry: MockConfigEntry) -> None:
    from homeassistant.core import State
    from pytest_homeassistant_custom_component.common import mock_restore_cache

    mock_restore_cache(
        hass,
        [
            State(FAN, "on", {"percentage": 33}),
            State("light.kitchen_light", "on"),
        ],
    )
    await setup_entry(hass, entry)
    assert hass.states.get(FAN).attributes["percentage"] == 33
    assert hass.states.get("light.kitchen_light").state == "on"
    assert hass.states.get("switch.kitchen_low").state == "on"
    assert bridge.sends == []  # restoring never transmits
