"""One binary sensor per digital input."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import BoardConfigEntry, BoardCoordinator
from .entity import BoardEntity

# Read-only: the coordinator reads every input with one request.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: BoardConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        InputSensor(coordinator, channel) for channel in range(1, coordinator.model.inputs + 1)
    )


class InputSensor(BoardEntity, BinarySensorEntity):
    _attr_translation_key = "input"

    def __init__(self, coordinator: BoardCoordinator, channel: int) -> None:
        super().__init__(coordinator, channel, "input")

    @property
    def is_on(self) -> bool:
        return self.coordinator.data.inputs[self.channel - 1]
