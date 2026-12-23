"""MQTT mirror: discovery, states, commands, registry changes, reconnects."""
from __future__ import annotations

import asyncio
import json
import ssl
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.waveshare_modbus_relay import cloud_mqtt
from custom_components.waveshare_modbus_relay.const import DOMAIN

from .conftest import MQTT_OPTIONS, Broker, FakeModbus, make_entry, settle


def _base(entry: Any) -> str:
    return f"ha_bridge/{DOMAIN}_{entry.entry_id}"


def _config(broker: Broker, entity_id: str) -> dict[str, Any]:
    domain = entity_id.split(".")[0]
    unique = "ha_bridge_" + entity_id.replace(".", "_")
    return json.loads(broker.retained[f"homeassistant/{domain}/{unique}/config"])


def _state(broker: Broker, entry: Any, reg_id: str) -> dict[str, Any]:
    return json.loads(broker.retained[f"{_base(entry)}/{reg_id}/state"])


async def _setup(hass: HomeAssistant, options: dict[str, Any] | None = None) -> Any:
    entry = make_entry(hass, options={**MQTT_OPTIONS, **(options or {})})
    await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    return entry


async def test_board_is_announced_with_bridge_ids(hass: HomeAssistant, modbus: FakeModbus, broker: Broker) -> None:
    entry = await _setup(hass)
    base = _base(entry)
    assert broker.retained[f"{base}/availability"] == "online"
    assert broker.last.kwargs["will"].topic == f"{base}/availability"
    assert f"{base}/+/set/+" in broker.subscriptions
    # Control modes are configuration: they stay local.
    assert not broker.config("/select/")
    assert len(broker.config("/switch/")) == 8 and len(broker.config("/binary_sensor/")) == 8
    config = _config(broker, "binary_sensor.board_input_1")
    assert config["unique_id"] == "ha_bridge_binary_sensor_board_input_1"
    assert config["default_entity_id"] == "binary_sensor.board_input_1"
    assert config["device"]["manufacturer"] == "Waveshare"
    reg = er.async_get(hass).async_get("binary_sensor.board_input_1")
    assert _state(broker, entry, reg.id)["state"] == "on"
    assert broker.retained[f"{base}/{reg.id}/availability"] == "online"

    modbus.inputs[0] = False
    await entry.runtime_data.async_refresh()
    await settle(hass)
    assert _state(broker, entry, reg.id)["state"] == "off"

    relay = er.async_get(hass).async_get("switch.board_relay_1")
    await broker.send(f"{base}/{relay.id}/set/power", b"ON")
    await settle(hass)
    assert modbus.coils[0] and _state(broker, entry, relay.id)["state"] == "on"
    mode = er.async_get(hass).async_get("select.board_output_1_mode")
    await broker.send(f"{base}/{mode.id}/set/option", b"linkage")
    await settle(hass)
    assert modbus.holding[0x1000] == 0  # excluded from the mirror: refused

    modbus.mode = "raise"
    await entry.runtime_data.async_refresh()
    await settle(hass)
    assert broker.retained[f"{base}/{reg.id}/availability"] == "offline"
    assert _state(broker, entry, reg.id) == {"state": None, "attrs": {}}


async def test_custom_prefixes(hass: HomeAssistant, modbus: FakeModbus, broker: Broker) -> None:
    entry = await _setup(hass, {"mqtt_prefix": "/site1/", "mqtt_discovery_prefix": "cloud"})
    assert f"site1/{DOMAIN}_{entry.entry_id}/availability" in broker.retained
    assert any(t.startswith("cloud/switch/") for t in broker.retained)


async def _add(hass: HomeAssistant, entry: Any, domain: str, key: str, state: str,
               attrs: dict[str, Any] | None = None, **kwargs: Any) -> er.RegistryEntry:
    reg = er.async_get(hass).async_get_or_create(
        domain, DOMAIN, key, config_entry=entry, suggested_object_id=key, **kwargs
    )
    hass.states.async_set(reg.entity_id, state, attrs or {})
    await settle(hass)
    return reg


async def test_other_domains_and_commands(hass: HomeAssistant, modbus: FakeModbus, broker: Broker) -> None:
    entry = await _setup(hass)
    base = _base(entry)
    devices = dr.async_get(hass)
    parent = devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, "parent")}, name="Parent")
    child = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "child")}, name="Child",
        manufacturer="Aermec", model="Indoor", via_device_id=parent.id,
    )
    assert parent.id

    climate = await _add(hass, entry, "climate", "ac", "cool", {
        "hvac_modes": ["off", "cool"], "fan_modes": ["low", "high"], "min_temp": 16, "max_temp": 30,
        "target_temp_step": 0.5, "temperature": 22, "current_temperature": 24, "hvac_action": "cooling",
        "preset_modes": ["none", "eco"], "preset_mode": "none",
    }, device_id=child.id)
    switch = await _add(hass, entry, "switch", "lock", "off", entity_category=EntityCategory.CONFIG)
    number = await _add(hass, entry, "number", "limit", "50", {"min": 30, "max": 100, "step": 1, "unit_of_measurement": "%"})
    select = await _add(hass, entry, "select", "mode", "a", {"options": ["a", "b"]})
    button = await _add(hass, entry, "button", "off_all", "unknown")
    binary = await _add(hass, entry, "binary_sensor", "fault", "on", original_device_class="problem")
    plain = await _add(hass, entry, "sensor", "code", "unknown")

    config = _config(broker, climate.entity_id)
    assert config["modes"] == ["off", "cool"] and config["fan_modes"] == ["low", "high"]
    assert config["preset_modes"] == ["eco"] and config["preset_mode_command_topic"].endswith("/set/preset_mode")
    assert config["temp_step"] == 0.5 and config["device"]["via_device"].endswith("_parent")
    assert config["device"]["model"] == "Indoor"
    assert _state(broker, entry, climate.id)["attrs"]["temperature"] == 22
    assert _config(broker, switch.entity_id)["entity_category"] == "config"
    assert _config(broker, number.entity_id)["max"] == 100
    assert _config(broker, select.entity_id)["options"] == ["a", "b"]
    assert _config(broker, button.entity_id)["payload_press"] == "PRESS"
    assert f"{base}/{button.id}/state" not in broker.retained
    assert _config(broker, binary.entity_id)["device_class"] == "problem"
    assert _state(broker, entry, plain.id)["state"] is None

    mocks = {
        (domain, service): async_mock_service(hass, domain, service)
        for domain, service in (
            ("climate", "set_temperature"), ("climate", "set_hvac_mode"), ("climate", "set_fan_mode"), ("climate", "set_preset_mode"),
            ("switch", "turn_on"), ("switch", "turn_off"), ("number", "set_value"),
            ("select", "select_option"), ("button", "press"),
        )
    }

    async def send(reg: er.RegistryEntry, field: str, payload: str, retain: bool = False) -> None:
        await broker.send(f"{base}/{reg.id}/set/{field}", payload.encode(), retain)
        await settle(hass)

    await send(climate, "temperature", "21.5")
    await send(climate, "hvac_mode", "off")
    await send(climate, "fan_mode", "high")
    await send(climate, "preset_mode", "eco")
    await send(switch, "power", "ON")
    await send(switch, "power", "OFF")
    await send(number, "value", "40")
    await send(select, "option", "b")
    await send(button, "press", "PRESS")
    # rejected: bad value, wrong field, retained, foreign entity, malformed topic
    await send(number, "value", "lots")
    await send(switch, "power", "maybe")
    await send(switch, "power", "ON", retain=True)
    await broker.send(f"{base}/not-an-id/set/power", b"ON")
    await broker.send(f"{base}/garbage", b"x")
    await broker.send(f"{base}/{climate.id}/set/temperature", 23)  # non-bytes payload
    await settle(hass)

    def count(domain: str, service: str) -> list[ServiceCall]:
        return mocks[(domain, service)]

    assert [c.data["temperature"] for c in count("climate", "set_temperature")] == [21.5, 23.0]
    assert count("climate", "set_hvac_mode")[0].data["hvac_mode"] == "off"
    assert count("climate", "set_fan_mode")[0].data["fan_mode"] == "high"
    assert count("climate", "set_preset_mode")[0].data["preset_mode"] == "eco"
    assert len(count("switch", "turn_on")) == 1 and len(count("switch", "turn_off")) == 1
    assert [c.data["value"] for c in count("number", "set_value")] == [40.0]
    assert count("select", "select_option")[0].data["option"] == "b"
    assert len(count("button", "press")) == 1


async def test_failed_command_republishes_state(hass: HomeAssistant, modbus: FakeModbus, broker: Broker) -> None:
    entry = await _setup(hass)
    switch = await _add(hass, entry, "switch", "lock", "off")

    async def refuse(call: ServiceCall) -> None:
        raise HomeAssistantError("writes disabled")

    hass.services.async_register("switch", "turn_on", refuse)
    before = len(broker.published)
    await broker.send(f"{_base(entry)}/{switch.id}/set/power", b"ON")
    await settle(hass)
    republished = [t for t, _, _ in broker.published[before:]]
    assert f"{_base(entry)}/{switch.id}/state" in republished


async def test_registry_changes(hass: HomeAssistant, modbus: FakeModbus, broker: Broker) -> None:
    entry = await _setup(hass)
    registry = er.async_get(hass)
    switch = await _add(hass, entry, "switch", "lock", "off")
    old_topic = f"homeassistant/switch/ha_bridge_{switch.entity_id.replace('.', '_')}/config"
    assert old_topic in broker.retained

    registry.async_update_entity(switch.entity_id, new_entity_id="switch.renamed")
    hass.states.async_set("switch.renamed", "on")
    await settle(hass)
    assert old_topic not in broker.retained
    assert "homeassistant/switch/ha_bridge_switch_renamed/config" in broker.retained

    registry.async_update_entity("switch.renamed", disabled_by=er.RegistryEntryDisabler.USER)
    await settle(hass)
    assert "homeassistant/switch/ha_bridge_switch_renamed/config" not in broker.retained

    sensor = registry.async_get("binary_sensor.board_input_4")
    registry.async_remove(sensor.entity_id)
    await settle(hass)
    assert "homeassistant/binary_sensor/ha_bridge_binary_sensor_board_input_4/config" not in broker.retained
    # events of other config entries are ignored
    registry.async_get_or_create("switch", "other", "x", suggested_object_id="foreign")
    hass.states.async_set("switch.foreign", "on")
    await settle(hass)
    assert not broker.config("foreign")


async def test_reconnect_and_resync(hass: HomeAssistant, modbus: FakeModbus, broker: Broker, caplog: Any) -> None:
    entry = await _setup(hass)
    first = broker.last
    broker.down = True
    first.drop()
    await settle(hass)
    await asyncio.sleep(0.05)
    assert "unreachable" in caplog.text
    broker.retained.clear()
    broker.down = False
    for _ in range(20):
        await asyncio.sleep(0.02)
        await settle(hass)
        if broker.last is not first and broker.last.open:
            break
    await settle(hass)
    assert "connected again" in caplog.text
    assert len(broker.config("/binary_sensor/")) == 8
    assert broker.retained[f"{_base(entry)}/availability"] == "online"


async def test_unload_marks_offline(hass: HomeAssistant, modbus: FakeModbus, broker: Broker) -> None:
    entry = await _setup(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    assert broker.retained[f"{_base(entry)}/availability"] == "offline"
    assert not broker.last.open


async def test_start_while_broker_down_then_stop(hass: HomeAssistant, modbus: FakeModbus, broker: Broker) -> None:
    broker.down = True
    entry = await _setup(hass)
    assert entry.runtime_data is not None
    assert await hass.config_entries.async_unload(entry.entry_id)


def test_settings_from_options() -> None:
    assert cloud_mqtt.settings_from_options({}) is None
    assert cloud_mqtt.settings_from_options({"mqtt_enabled": True}) is None
    settings = cloud_mqtt.settings_from_options({**MQTT_OPTIONS, "mqtt_prefix": "", "mqtt_port": "1883"})
    assert settings is not None and settings.prefix == "ha_bridge" and settings.port == 1883


def test_ssl_context_verification_switch() -> None:
    strict = cloud_mqtt._build_ssl_context(cloud_mqtt.MqttSettings(host="b"))
    assert strict.check_hostname and strict.verify_mode == ssl.CERT_REQUIRED
    relaxed = cloud_mqtt._build_ssl_context(cloud_mqtt.MqttSettings(host="b", verify=False))
    assert not relaxed.check_hostname and relaxed.verify_mode == ssl.CERT_NONE
    settings = cloud_mqtt.settings_from_options({**MQTT_OPTIONS, "mqtt_verify_server": False})
    assert settings is not None and settings.verify is False


async def test_names_propagate_live(hass: HomeAssistant, modbus: FakeModbus, broker: Broker) -> None:
    entry = await _setup(hass)
    registry = er.async_get(hass)
    entity_id = "binary_sensor.board_input_1"
    registry.async_update_entity(entity_id, name="Mandata UTA")
    await settle(hass)
    assert _config(broker, entity_id)["name"] == "Mandata UTA"

    devices = dr.async_get(hass)
    device = devices.async_get_device_by_identifier((DOMAIN, entry.entry_id), entry.entry_id)
    devices.async_update_device(device.id, name_by_user="Quadro UTA")
    await settle(hass)
    assert _config(broker, entity_id)["device"]["name"] == "Quadro UTA"
    assert _config(broker, "binary_sensor.board_input_2")["device"]["name"] == "Quadro UTA"


async def test_changes_while_stopped_are_cleaned_at_start(hass: HomeAssistant, modbus: FakeModbus, broker: Broker) -> None:
    entry = await _setup(hass)
    registry = er.async_get(hass)
    reg = registry.async_get("binary_sensor.board_input_4")
    assert await hass.config_entries.async_unload(entry.entry_id)
    registry.async_update_entity(reg.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    registry.async_update_entity("binary_sensor.board_input_2", new_entity_id="binary_sensor.allarme")
    assert broker.config("board_input_4") and broker.config("board_input_2")

    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert not broker.config("board_input_4")
    assert f"{_base(entry)}/{reg.id}/state" not in broker.retained
    assert not broker.config("board_input_2") and broker.config("binary_sensor_allarme")
    assert len(broker.config("/binary_sensor/")) == 7


async def test_diagnostic_entities_follow_the_option(hass: HomeAssistant, modbus: FakeModbus, broker: Broker) -> None:
    entry = await _setup(hass)
    diag = await _add(hass, entry, "binary_sensor", "alarm", "on", entity_category=EntityCategory.DIAGNOSTIC)
    topic = f"homeassistant/binary_sensor/ha_bridge_{diag.entity_id.replace('.', '_')}/config"
    assert topic not in broker.retained  # off by default
    await broker.send(f"{_base(entry)}/{diag.id}/set/power", b"ON")  # not mirrored: ignored
    await settle(hass)

    async def set_options(**changes: Any) -> None:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "mqtt"})
        done = await hass.config_entries.options.async_configure(
            result["flow_id"], {**MQTT_OPTIONS, "mqtt_ca": "", "mqtt_cert": "", **changes}
        )
        assert done["type"].name == "CREATE_ENTRY"
        await settle(hass)

    await set_options(mqtt_diagnostics=True)
    assert topic in broker.retained
    others = {t for t in broker.retained if t.endswith("/config")} - {topic}
    published_before = len(broker.published)

    # Turning it off removes only the diagnostic entities; the others stay in place.
    await set_options(mqtt_diagnostics=False)
    assert topic not in broker.retained
    assert others <= set(broker.retained)
    cleared = {t for t, p, r in broker.published[published_before:] if r and p in (b"", "")}
    assert not cleared & others

    # Changing the login does not withdraw and recreate the remote entities.
    published_before = len(broker.published)
    await set_options(mqtt_username="someone")
    cleared = {t for t, p, r in broker.published[published_before:] if r and p in (b"", "")}
    assert not cleared & others


async def test_icons_are_announced(hass: HomeAssistant, modbus: FakeModbus, broker: Broker, monkeypatch: Any) -> None:
    """icons.json icons never reach the state: the mirror announces them itself."""
    async def icons(hass: HomeAssistant, category: str, integrations: Any = None) -> dict[str, Any]:
        return {DOMAIN: {"switch": {"keyed": {"default": "mdi:leaf", "state": {"on": "mdi:leaf-circle"}}}}}

    monkeypatch.setattr(f"custom_components.{DOMAIN}.cloud_mqtt.async_get_icons", icons)
    entry = await _setup(hass)
    keyed = await _add(hass, entry, "switch", "keyed", "off", translation_key="keyed")
    assert _config(broker, keyed.entity_id)["icon"] == "mdi:leaf"
    hass.states.async_set(keyed.entity_id, "on")
    await settle(hass)
    assert _config(broker, keyed.entity_id)["icon"] == "mdi:leaf-circle"  # follows the state
    own = await _add(hass, entry, "sensor", "own", "1", {"icon": "mdi:fan"})
    assert _config(broker, own.entity_id)["icon"] == "mdi:fan"
    original = await _add(hass, entry, "sensor", "original", "1", original_icon="mdi:valve")
    assert _config(broker, original.entity_id)["icon"] == "mdi:valve"
    er.async_get(hass).async_update_entity(original.entity_id, icon="mdi:star")  # the user's choice wins
    await settle(hass)
    assert _config(broker, original.entity_id)["icon"] == "mdi:star"
    plain = await _add(hass, entry, "sensor", "plain", "1")
    assert "icon" not in _config(broker, plain.entity_id)


async def test_a_publish_that_times_out_restarts_the_session(hass: HomeAssistant, modbus: FakeModbus, broker: Broker, caplog: Any) -> None:
    """A lost acknowledgement must not leave a connection that looks alive and sends nothing."""
    entry = await _setup(hass)
    sensor = await _add(hass, entry, "sensor", "late", "1")
    first = broker.last
    assert _state(broker, entry, sensor.id)["state"] == "1"
    broker.fail_publishes = 1
    hass.states.async_set(sensor.entity_id, "2")
    for _ in range(100):
        await asyncio.sleep(0.02)
        await settle(hass)
        if broker.last is not first and broker.last.open:
            break
    assert broker.last is not first and "Operation timed out" in caplog.text
    assert _state(broker, entry, sensor.id)["state"] == "2"  # the resync republished it
    hass.states.async_set(sensor.entity_id, "3")
    await settle(hass)
    assert _state(broker, entry, sensor.id)["state"] == "3"


async def test_unexpected_error_does_not_stop_the_mirror(hass: HomeAssistant, modbus: FakeModbus, broker: Broker, caplog: Any) -> None:
    entry = await _setup(hass)
    first = broker.last
    link = hass.data[cloud_mqtt.MIRRORS_KEY][entry.entry_id].link
    original = link._on_connected
    calls: list[int] = []

    def flaky() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        assert original is not None
        original()

    link._on_connected = flaky
    first.drop()
    for _ in range(150):
        await asyncio.sleep(0.02)
        await settle(hass)
        if len(calls) >= 2 and broker.last.open:
            break
    assert "unexpected error" in caplog.text and len(calls) >= 2
    assert broker.retained[f"{_base(entry)}/availability"] == "online"
