"""Waveshare Modbus RTU relay and IO boards."""
from __future__ import annotations

import probatio as vol

from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.config_entries import ConfigEntry, ConfigEntryNotReady
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, service
from homeassistant.helpers.typing import ConfigType

from .bus import acquire_bus, release_bus
from .cloud_mqtt import EntityMirror, async_withdraw, settings_from_options
from .const import ATTR_DURATION, DOMAIN, MODE_KEY, SERVICE_PULSE
from .coordinator import BoardConfigEntry, BoardCoordinator
from .models import PULSE_MAX_S, PULSE_STEP_S

PLATFORMS = [Platform.BINARY_SENSOR, Platform.SELECT, Platform.SWITCH]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    service.async_register_platform_entity_service(
        hass, DOMAIN, SERVICE_PULSE,
        entity_domain=SWITCH_DOMAIN,
        schema={
            vol.Required(ATTR_DURATION): vol.All(
                vol.Coerce(float), vol.Range(min=PULSE_STEP_S, max=PULSE_MAX_S)
            ),
        },
        func="async_pulse",
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BoardConfigEntry) -> bool:
    data = dict(entry.data)
    bus = acquire_bus(hass, data)
    coordinator = BoardCoordinator(hass, entry, bus)
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        release_bus(hass, data)
        raise
    entry.async_on_unload(lambda: release_bus(hass, data))
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if (mqtt_settings := settings_from_options(entry.options)) is not None:
        mirror = EntityMirror(
            hass, entry, DOMAIN, mqtt_settings, excluded_translation_keys=frozenset({MODE_KEY})
        )
        await mirror.async_start()
        entry.async_on_unload(mirror.async_stop)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BoardConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the mirrored entities from the remote Home Assistant."""
    if (settings := settings_from_options(entry.options)) is not None:
        await async_withdraw(hass, entry.entry_id, DOMAIN, settings)
