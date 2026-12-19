"""Control mode of each output: commands only, or driven by its input."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import MODE_KEY
from .coordinator import BoardConfigEntry, BoardCoordinator
from .entity import BoardEntity
from .models import MODE_OPTIONS

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: BoardConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    if coordinator.model.has_modes:
        async_add_entities(
            ModeSelect(coordinator, channel) for channel in range(1, coordinator.model.outputs + 1)
        )


class ModeSelect(BoardEntity, SelectEntity):
    _attr_translation_key = MODE_KEY
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(MODE_OPTIONS)

    def __init__(self, coordinator: BoardCoordinator, channel: int) -> None:
        super().__init__(coordinator, channel, MODE_KEY)

    @property
    def available(self) -> bool:
        return super().available and self.channel in self.coordinator.modes

    @property
    def current_option(self) -> str | None:
        mode = self.coordinator.modes.get(self.channel)
        return None if mode is None else mode.name.lower()

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_mode(self.channel, MODE_OPTIONS[option])
