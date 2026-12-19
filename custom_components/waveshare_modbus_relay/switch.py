"""One switch per relay or digital output."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import BoardConfigEntry, BoardCoordinator
from .entity import BoardEntity

# Writes go one at a time on the RS485 line.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: BoardConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        OutputSwitch(coordinator, channel) for channel in range(1, coordinator.model.outputs + 1)
    )


class OutputSwitch(BoardEntity, SwitchEntity):
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(self, coordinator: BoardCoordinator, channel: int) -> None:
        super().__init__(coordinator, channel, "output")
        self._attr_translation_key = coordinator.model.output_kind

    @property
    def is_on(self) -> bool:
        return self.coordinator.data.outputs[self.channel - 1]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        mode = self.coordinator.modes.get(self.channel)
        return None if mode is None else {"control_mode": mode.name.lower()}

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_output(self.channel, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_output(self.channel, False)

    async def async_pulse(self, duration: float) -> None:
        """Entity action registered in __init__.async_setup."""
        await self.coordinator.async_pulse(self.channel, duration)
