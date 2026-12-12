"""RF Ceiling Fan: control non-smart RF fans through an ESPHome CC1101 bridge."""

from __future__ import annotations

import asyncio
from collections import Counter, deque
from dataclasses import dataclass
import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_SERVICE_REGISTERED, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.util.hass_dict import HassKey

from .const import (
    BRIDGE_GRACE,
    CONF_BRIDGE,
    CONF_COMMANDS,
    CONF_FREQUENCY,
    CONF_TX_POWER,
    DOMAIN,
    ISSUE_BRIDGE_MISSING,
    ISSUE_TX_POWER,
    LISTEN_SUFFIX,
    MAX_QUEUE,
    RAW_EVENT,
    SEND_POWER_SUFFIX,
    SEND_SETTLE,
    SEND_SUFFIX,
    SPEED_COMMANDS,
    SYNC_DEDUPE,
    signal_fan,
    signal_light,
    signal_remote,
)
from .rf import frames_match, normalize, parse_timings, transmission

PLATFORMS = [Platform.FAN, Platform.LIGHT, Platform.SWITCH, Platform.BUTTON]
_LOGGER = logging.getLogger(__name__)

# Commands that set a state: a newer one makes an older one pointless.
# "on" is here too - if a speed or off is queued behind it, that wins.
STATE_COMMANDS = {"off", "on", *SPEED_COMMANDS}

DATA_HUB: HassKey[Hub] = HassKey(DOMAIN)


@dataclass
class RFCeilingFanData:
    """Per-fan runtime state, kept on the config entry."""

    sender: Sender
    # Assumed on/off of the fan's light. The light is a single toggle with no
    # feedback, so this is the shared belief the light entity and the
    # light-sync switch both render from.
    light_on: bool = False
    # Current speed command ("low"/"medium"/"high") or None when off.
    # Published by the fan entity so the per-speed switches can mirror it.
    fan_speed: str | None = None


type RFCeilingFanConfigEntry = ConfigEntry[RFCeilingFanData]


def bridge_service(entry: ConfigEntry, suffix: str) -> str:
    """ESPHome action name for this fan's bridge, e.g. kitchen_send_raw."""
    return entry.data[CONF_BRIDGE] + suffix


def bridge_connected(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """True when the bridge's send action is registered (the device is up)."""
    return hass.services.has_service("esphome", bridge_service(entry, SEND_SUFFIX))


class Sender:
    """Sends one fan's commands in turn, dropping ones that no longer matter.

    Every transmission occupies the radio for about a second, so commands are
    queued. A new speed (or off) replaces any speed still waiting, which stops
    a dragged slider from playing out every step it passed through. Toggles
    like the light are each meaningful, so they are kept - but only a few, so
    impatient tapping cannot turn into a flashing light.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self._entry = entry
        self.queue: deque[str] = deque()
        self._worker: asyncio.Task | None = None
        # True after a send failed, until one succeeds again. Used to log the
        # outage once and the recovery once, rather than on every command.
        self.failing = False

    @callback
    def submit(self, command: str) -> None:
        if command in STATE_COMMANDS:
            self.queue = deque(c for c in self.queue if c not in STATE_COMMANDS)
        elif len(self.queue) >= MAX_QUEUE:
            _LOGGER.debug("%s: dropping %s, queue full", self._entry.title, command)
            return
        self.queue.append(command)
        if self._worker is None or self._worker.done():
            self._worker = self._entry.async_create_background_task(
                self._hass, self._run(), f"{DOMAIN} sender {self._entry.title}"
            )

    async def _run(self) -> None:
        while self.queue:
            command = self.queue.popleft()
            template = self._entry.data[CONF_COMMANDS].get(command)
            if template is None:
                continue
            frame, repeats = transmission(template, command)
            service, data = self._service(frame, repeats)
            try:
                await self._hass.services.async_call(
                    "esphome", service, data, blocking=True
                )
            except Exception as err:  # noqa: BLE001 - the bridge may drop mid-send
                if not self.failing:
                    self.failing = True
                    _LOGGER.warning(
                        "%s: the RF bridge is unavailable, sending %s failed: %s",
                        self._entry.title,
                        command,
                        err,
                    )
                self.queue.clear()
                return
            if self.failing:
                self.failing = False
                _LOGGER.info("%s: the RF bridge is available again", self._entry.title)
            # Hold the radio for as long as the transmission lasts
            await self._wait(sum(abs(v) for v in frame) * repeats / 1e6 + SEND_SETTLE)

    def _service(self, frame: list[int], repeats: int) -> tuple[str, dict]:
        """Pick the bridge action, adding this fan's transmit power if set.

        A fan close to the bridge can be overloaded by full power and ignore
        it, so each fan may have its own power. Older bridge firmware has no
        power action; then the bridge's own power is used and a repair issue
        asks for a firmware update.
        """
        data: dict = {
            "frequency": float(self._entry.data[CONF_FREQUENCY]),
            "timings": frame,
            "repeats": repeats,
        }
        power = self._entry.options.get(CONF_TX_POWER)
        if power is not None and self._hass.services.has_service(
            "esphome", bridge_service(self._entry, SEND_POWER_SUFFIX)
        ):
            async_update_tx_power_issue(self._hass, self._entry)
            data["power"] = float(power)
            return bridge_service(self._entry, SEND_POWER_SUFFIX), data
        async_update_tx_power_issue(self._hass, self._entry)
        return bridge_service(self._entry, SEND_SUFFIX), data

    async def _wait(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    def cancel(self) -> None:
        self.queue.clear()
        if self._worker is not None and not self._worker.done():
            self._worker.cancel()


class Hub:
    """Shared listener: matches real-remote frames to configured fans."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.entries: dict[str, ConfigEntry] = {}
        self.learning = 0  # >0 while a config flow is learning
        self._recent: dict[tuple[str, str], float] = {}
        self._unsub = hass.bus.async_listen(RAW_EVENT, self._on_frame)

    @callback
    def _on_frame(self, event: Event) -> None:
        if self.learning:
            return
        frame = normalize(parse_timings(event.data.get("timings", "")))
        try:
            freq = float(event.data.get("frequency", 0))
        except (TypeError, ValueError):
            return
        now = time.monotonic()
        for entry_id, entry in self.entries.items():
            if abs(entry.data[CONF_FREQUENCY] - freq) > 0.1:
                continue
            for command, template in entry.data[CONF_COMMANDS].items():
                if frames_match(frame, template["timings"]):
                    key = (entry_id, command)
                    if now - self._recent.get(key, 0) > SYNC_DEDUPE:
                        async_dispatcher_send(
                            self.hass, signal_remote(entry_id), command
                        )
                    self._recent[key] = now
                    return

    def home_frequency(self) -> float | None:
        freqs = [e.data[CONF_FREQUENCY] for e in self.entries.values()]
        return Counter(freqs).most_common(1)[0][0] if freqs else None

    async def async_listen_home(self, bridge: str) -> None:
        """Point the bridge's receiver at the most-used fan frequency."""
        freq = self.home_frequency()
        if freq is not None:
            await async_listen(self.hass, bridge, freq, learning=False)

    def close(self) -> None:
        self._unsub()


def get_hub(hass: HomeAssistant) -> Hub:
    if DATA_HUB not in hass.data:
        hass.data[DATA_HUB] = Hub(hass)
    return hass.data[DATA_HUB]


async def async_listen(
    hass: HomeAssistant, bridge: str, freq: float, learning: bool
) -> None:
    if hass.services.has_service("esphome", bridge + LISTEN_SUFFIX):
        await hass.services.async_call(
            "esphome",
            bridge + LISTEN_SUFFIX,
            {"frequency": float(freq), "learning": learning},
            blocking=True,
        )


@callback
def async_send(hass: HomeAssistant, entry: RFCeilingFanConfigEntry, command: str) -> None:
    """Queue one command for this fan. Returns at once; sending is serialised.

    Raises if the bridge is not connected, so an action (or automation) that
    cannot reach the fan fails visibly instead of silently doing nothing.
    """
    if not bridge_connected(hass, entry):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="bridge_unavailable",
            translation_placeholders={"bridge": entry.data[CONF_BRIDGE]},
        )
    entry.runtime_data.sender.submit(command)


@callback
def async_set_light(hass: HomeAssistant, entry: RFCeilingFanConfigEntry, value: bool) -> None:
    """Record the assumed light state and notify entities. Sends no RF."""
    entry.runtime_data.light_on = value
    async_dispatcher_send(hass, signal_light(entry.entry_id))


@callback
def async_set_fan_speed(
    hass: HomeAssistant, entry: RFCeilingFanConfigEntry, speed: str | None
) -> None:
    """Record the current speed (None = off) and notify the speed switches."""
    entry.runtime_data.fan_speed = speed
    async_dispatcher_send(hass, signal_fan(entry.entry_id))


@callback
def async_update_tx_power_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Raise or clear the "bridge firmware too old for per-fan power" repair."""
    issue_id = f"{ISSUE_TX_POWER}_{entry.entry_id}"
    needs_update = (
        entry.options.get(CONF_TX_POWER) is not None
        and bridge_connected(hass, entry)
        and not hass.services.has_service(
            "esphome", bridge_service(entry, SEND_POWER_SUFFIX)
        )
    )
    if needs_update:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_TX_POWER,
            translation_placeholders={"fan": entry.title},
            learn_more_url="https://github.com/MichaelJohn0613/ha-rf-ceiling-fan#1-flash-the-bridge",
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_setup_entry(hass: HomeAssistant, entry: RFCeilingFanConfigEntry) -> bool:
    hub = get_hub(hass)
    hub.entries[entry.entry_id] = entry
    entry.runtime_data = RFCeilingFanData(sender=Sender(hass, entry))
    # The fan, light and button entities are assumed-state and need nothing
    # from the bridge to exist, so set them up unconditionally - a restart must
    # never leave them unavailable waiting on the bridge. Forward exactly once
    # and never raise afterwards: a raise here would strand the forwarded
    # platforms and make the next setup attempt collide with "config entry ...
    # has already been set up".
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _watch_bridge(hass, entry, hub)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass: HomeAssistant, entry: RFCeilingFanConfigEntry) -> None:
    """Options are read on every send; only the repair needs refreshing."""
    async_update_tx_power_issue(hass, entry)


@callback
def _watch_bridge(hass: HomeAssistant, entry: RFCeilingFanConfigEntry, hub: Hub) -> None:
    """Follow the bridge coming online: aim its receiver, track the repair.

    The bridge's ESPHome actions (esphome.<bridge>_send_raw / _listen) only
    register once the device connects over the API, which lags HA startup.
    So point the receiver now if the bridge is already up, and otherwise as
    soon as its listen action appears. If the bridge has still not appeared
    after a grace period, raise a repair issue; clear it when it does.
    Best effort - never fails the entry.
    """
    bridge = entry.data[CONF_BRIDGE]
    listen = bridge + LISTEN_SUFFIX
    send = bridge + SEND_SUFFIX
    missing_issue = f"{ISSUE_BRIDGE_MISSING}_{entry.entry_id}"

    async def _point() -> None:
        # The listen action can register a moment before the ESPHome API
        # connection finishes authenticating ("connection not ready yet"), so
        # retry a few times with backoff before giving up. Best effort - a
        # failure here only means remote-follow waits for the next command.
        for attempt in range(6):
            try:
                await hub.async_listen_home(bridge)
            except Exception:  # noqa: BLE001 - the bridge may not be ready
                if attempt == 5:
                    _LOGGER.warning(
                        "%s: could not point the bridge receiver after retries",
                        entry.title,
                    )
                    return
                await asyncio.sleep(2 * (attempt + 1))
            else:
                return

    @callback
    def _on_registered(event: Event) -> None:
        if event.data.get("domain") != "esphome":
            return
        service = event.data.get("service")
        if service == send:
            ir.async_delete_issue(hass, DOMAIN, missing_issue)
            async_update_tx_power_issue(hass, entry)
        elif service == listen:
            entry.async_create_background_task(
                hass, _point(), f"{DOMAIN} point receiver {entry.title}"
            )

    @callback
    def _check_missing(_now: object) -> None:
        if not bridge_connected(hass, entry):
            ir.async_create_issue(
                hass,
                DOMAIN,
                missing_issue,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_BRIDGE_MISSING,
                translation_placeholders={"fan": entry.title, "bridge": bridge},
            )

    entry.async_on_unload(hass.bus.async_listen(EVENT_SERVICE_REGISTERED, _on_registered))
    if hass.services.has_service("esphome", listen):
        entry.async_create_background_task(
            hass, _point(), f"{DOMAIN} point receiver {entry.title}"
        )
    if bridge_connected(hass, entry):
        ir.async_delete_issue(hass, DOMAIN, missing_issue)
        async_update_tx_power_issue(hass, entry)
    else:
        entry.async_on_unload(async_call_later(hass, BRIDGE_GRACE, _check_missing))


async def async_unload_entry(hass: HomeAssistant, entry: RFCeilingFanConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    entry.runtime_data.sender.cancel()
    hub = get_hub(hass)
    hub.entries.pop(entry.entry_id, None)
    if not hub.entries and not hub.learning:
        hub.close()
        hass.data.pop(DATA_HUB, None)
    return ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The fan was deleted: drop any repair issues it raised."""
    for issue in (ISSUE_BRIDGE_MISSING, ISSUE_TX_POWER):
        ir.async_delete_issue(hass, DOMAIN, f"{issue}_{entry.entry_id}")
