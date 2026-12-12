"""One button per learned remote key, standard or custom."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import RFCeilingFanConfigEntry, async_send
from .const import COMMANDS, CONF_COMMANDS, CONF_LABELS, CUSTOM_PREFIX, signal_remote
from .entity import RFCeilingFanEntity

# Commands are queued and serialised per fan by the Sender.
PARALLEL_UPDATES = 0

# Keys the fan entity (and the per-speed switches) already cover. Their
# buttons are kept for anyone who wants the raw key, but start disabled so a
# new fan's device page isn't cluttered with duplicates.
DUPLICATE_KEYS = {"off", "on", "low", "medium", "high"}

# Translation key for user-named buttons: the name comes from the user, the
# icon from icons.json.
CUSTOM_KEY = "custom"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RFCeilingFanConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    learned = entry.data[CONF_COMMANDS]
    labels = entry.data.get(CONF_LABELS, {})
    entities: list[RFRemoteButton] = []
    # Standard keys first, in their canonical order, then any custom buttons.
    # "light" is exposed as a light entity instead of a button.
    for command in COMMANDS:
        if command in learned and command != "light":
            entities.append(RFRemoteButton(entry, command))
    for command in learned:
        if command.startswith(CUSTOM_PREFIX):
            entities.append(RFRemoteButton(entry, command, labels.get(command)))
    async_add_entities(entities)


class RFRemoteButton(RFCeilingFanEntity, ButtonEntity):
    """Sends exactly what the matching remote key sends."""

    def __init__(
        self, entry: RFCeilingFanConfigEntry, command: str, label: str | None = None
    ) -> None:
        super().__init__(entry, f"button_{command}")
        self._command = command
        if command.startswith(CUSTOM_PREFIX):
            # Custom buttons are named by the user, so the name is not
            # translated; the translation key only supplies the icon.
            self._attr_translation_key = CUSTOM_KEY
            self._attr_name = (
                label or command[len(CUSTOM_PREFIX) :].replace("_", " ").title()
            )
        else:
            self._attr_translation_key = command
            self._attr_entity_registry_enabled_default = command not in DUPLICATE_KEYS

    async def async_press(self) -> None:
        async_send(self.hass, self._entry, self._command)
        # keep the fan entity in step
        async_dispatcher_send(
            self.hass, signal_remote(self._entry.entry_id), self._command
        )
