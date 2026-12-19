"""Diagnostics with connection details redacted."""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .coordinator import BoardConfigEntry

TO_REDACT = {
    "host", "serial_port", "unique_id", "title", "name",
    "mqtt_host", "mqtt_username", "mqtt_password", "mqtt_ca", "mqtt_cert", "mqtt_key",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BoardConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "options": async_redact_data(dict(entry.options), TO_REDACT),
        "model": coordinator.model.name,
        "firmware": coordinator.firmware,
        "last_update_success": coordinator.last_update_success,
        "consecutive_failures": coordinator.failures,
        "outputs": coordinator.data.outputs,
        "inputs": coordinator.data.inputs,
        "modes": {str(ch): mode.name.lower() for ch, mode in coordinator.modes.items()},
    }
