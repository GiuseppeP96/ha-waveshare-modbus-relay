"""Base entity: every entity belongs to the device of its board."""
from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import BoardCoordinator


class BoardEntity(CoordinatorEntity[BoardCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: BoardCoordinator, channel: int, key: str) -> None:
        super().__init__(coordinator)
        self.channel = channel
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}_{channel}"
        self._attr_translation_placeholders = {"channel": str(channel)}
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="Waveshare",
            model=coordinator.model.name,
            model_id=coordinator.model.key,
            serial_number=f"Modbus {coordinator.slave}",
            sw_version=coordinator.firmware,
        )
