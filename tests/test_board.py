"""Setup, outputs, inputs, pulse, control modes, repair issues, diagnostics, bus."""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import probatio as vol
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from custom_components.waveshare_modbus_relay import bus as bus_module
from custom_components.waveshare_modbus_relay.bus import (
    BusError,
    BusResponseError,
    ModbusBus,
    RawCoilWriteRequest,
)
from custom_components.waveshare_modbus_relay.const import DOMAIN
from custom_components.waveshare_modbus_relay.modbus_line import (
    REGISTRY_KEY,
    ModbusLine,
    acquire_line,
    line_key,
    release_line,
)
from custom_components.waveshare_modbus_relay.models import (
    MODELS,
    firmware_version,
    model_label,
    pulse_steps,
)

from .conftest import FakeModbus, make_entry

RELAY = "switch.board_relay_1"


async def _call(hass: HomeAssistant, domain: str, service: str, entity_id: str, **data: object) -> None:
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)


def test_models() -> None:
    assert model_label(MODELS["relay_d"]) == "Modbus RTU Relay (D) (8 relays + 8 DI)"
    assert model_label(MODELS["relay"]) == "Modbus RTU Relay (8 relays)"
    assert model_label(MODELS["io_8ch"]) == "Modbus RTU IO 8CH (8 DO + 8 DI)"
    assert firmware_version(100) == "1.00" and firmware_version(203) == "2.03"
    assert pulse_steps(0.7) == 7
    with pytest.raises(ValueError):
        pulse_steps(0.04)
    assert RawCoilWriteRequest(0x0201, 8, 1).encode() == bytes.fromhex("02010008")


async def test_relay_d_entities(hass: HomeAssistant, modbus: FakeModbus) -> None:
    modbus.holding[0x1002] = 1  # relay 3 follows input 3
    entry = make_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert len(hass.states.async_all("switch")) == 8
    assert hass.states.get("binary_sensor.board_input_1").state == "on"
    assert hass.states.get("binary_sensor.board_input_2").state == "off"
    assert hass.states.get("select.board_output_3_mode").state == "linkage"
    assert hass.states.get("switch.board_relay_3").attributes["control_mode"] == "linkage"
    mode = er.async_get(hass).async_get("select.board_output_1_mode")
    assert mode.entity_category is EntityCategory.CONFIG
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, entry.entry_id), entry.entry_id)
    assert device.sw_version == "1.00" and device.manufacturer == "Waveshare"


async def test_models_without_inputs_or_named_outputs(hass: HomeAssistant, modbus: FakeModbus) -> None:
    relay = make_entry(hass, model="relay", slave=1, name="R")
    io = make_entry(hass, model="io_8ch", slave=2, name="IO")
    await hass.config_entries.async_setup(relay.entry_id)
    await hass.async_block_till_done()
    assert io.state is ConfigEntryState.LOADED
    assert hass.states.get("switch.r_relay_1") is not None
    assert not [s for s in hass.states.async_all("binary_sensor") if s.entity_id.startswith("binary_sensor.r_")]
    assert not [s for s in hass.states.async_all("select") if s.entity_id.startswith("select.r_")]
    assert hass.states.get("switch.io_output_1") is not None
    assert ("inputs", 0, 8) in modbus.calls


async def test_switch_commands_are_read_back(hass: HomeAssistant, modbus: FakeModbus) -> None:
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await _call(hass, "switch", "turn_on", RELAY)
    assert modbus.coils[0] and hass.states.get(RELAY).state == "on"
    await _call(hass, "switch", "turn_off", RELAY)
    assert not modbus.coils[0] and hass.states.get(RELAY).state == "off"

    # The board reports the new state only after a few reads: no error.
    modbus.lag_reads = 3
    await _call(hass, "switch", "turn_on", RELAY)
    assert hass.states.get(RELAY).state == "on"
    # Still old after every read-back: reported.
    modbus.lag_reads = 10
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "switch", "turn_off", RELAY)
    assert err.value.translation_key == "not_confirmed"
    modbus.lag_reads = 0
    modbus.ignore_writes = True
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "switch", "turn_off", RELAY)
    assert err.value.translation_key == "not_confirmed"
    modbus.ignore_writes = False
    modbus.mode = "raise"
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "switch", "turn_on", RELAY)
    assert err.value.translation_key == "write_failed"


async def test_readback_failure_after_write(hass: HomeAssistant, modbus: FakeModbus) -> None:
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    original = modbus.write_coil

    async def write_then_break(address: int, value: bool, *, device_id: int) -> object:
        result = await original(address, value, device_id=device_id)
        modbus.mode = "raise"
        return result

    modbus.write_coil = write_then_break  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "switch", "turn_on", RELAY)
    assert err.value.translation_key == "write_failed"


async def test_linked_output_refuses_commands(hass: HomeAssistant, modbus: FakeModbus) -> None:
    modbus.holding[0x1000] = 1
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "switch", "turn_on", RELAY)
    assert err.value.translation_key == "output_linked"
    assert not [c for c in modbus.calls if c[0] == "write_coil"]
    with pytest.raises(HomeAssistantError):
        await _call(hass, DOMAIN, "pulse", RELAY, duration=1)


async def test_pulse(hass: HomeAssistant, modbus: FakeModbus) -> None:
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await _call(hass, DOMAIN, "pulse", "switch.board_relay_2", duration=1.5)
    assert modbus.pulses == [(0x0201, 15)]
    assert hass.states.get("switch.board_relay_2").state == "on"
    with pytest.raises(vol.Invalid):
        await _call(hass, DOMAIN, "pulse", RELAY, duration=0)
    with pytest.raises(HomeAssistantError) as err:
        await entry.runtime_data.async_pulse(1, 0.01)
    assert err.value.translation_key == "pulse_out_of_range"
    modbus.mode = "refuse"
    with pytest.raises(HomeAssistantError) as err:
        await entry.runtime_data.async_pulse(1, 1)
    assert err.value.translation_key == "write_failed"


async def test_control_mode(hass: HomeAssistant, modbus: FakeModbus) -> None:
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    select = "select.board_output_1_mode"
    await _call(hass, "select", "select_option", select, option="toggle")
    assert modbus.holding[0x1000] == 2 and hass.states.get(select).state == "toggle"
    modbus.ignore_writes = True
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "select", "select_option", select, option="edge")
    assert err.value.translation_key == "not_confirmed"
    modbus.ignore_writes = False
    modbus.refuse_settings = True
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "select", "select_option", select, option="edge")
    assert err.value.translation_key == "write_failed"


async def test_unreadable_settings_keep_outputs_working(hass: HomeAssistant, modbus: FakeModbus) -> None:
    modbus.refuse_settings = True
    modbus.holding[0x1001] = 9  # unknown value is ignored
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("select.board_output_1_mode").state == "unavailable"
    assert hass.states.get(RELAY).state == "off"
    assert entry.runtime_data.firmware is None


async def test_settings_are_reread_periodically(hass: HomeAssistant, modbus: FakeModbus) -> None:
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    coordinator = entry.runtime_data
    modbus.holding[0x1000] = 3
    for _ in range(29):
        await coordinator.async_refresh()
    assert coordinator.modes[1].name == "NORMAL"
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("select.board_output_1_mode").state == "edge"


async def test_setup_retry_and_repair_issues(hass: HomeAssistant, modbus: FakeModbus) -> None:
    modbus.mode = "down"
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not hass.data[REGISTRY_KEY]

    modbus.mode = "ok"
    await hass.config_entries.async_reload(entry.entry_id)
    coordinator = entry.runtime_data
    issues = ir.async_get(hass)
    modbus.mode = "raise"
    for _ in range(5):
        await coordinator.async_refresh()
    assert issues.async_get_issue(DOMAIN, f"not_responding_{entry.entry_id}") is not None
    assert hass.states.get(RELAY).state == "unavailable"
    modbus.mode = "refuse"
    await coordinator.async_refresh()
    assert issues.async_get_issue(DOMAIN, f"read_refused_{entry.entry_id}") is not None
    modbus.mode = "ok"
    await coordinator.async_refresh()
    assert issues.async_get_issue(DOMAIN, f"read_refused_{entry.entry_id}") is None
    assert coordinator.failures == 0


async def test_unload_shared_line_and_diagnostics(hass: HomeAssistant, hass_client, modbus: FakeModbus) -> None:
    first = make_entry(hass, slave=1, name="A")
    second = make_entry(hass, slave=2, name="B")
    await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done()
    lines = hass.data[REGISTRY_KEY]
    assert len(lines) == 1 and next(iter(lines.values())).refs == 2
    diag = await get_diagnostics_for_config_entry(hass, hass_client, first)
    assert diag["entry"]["host"] == "**REDACTED**" and diag["firmware"] == "1.00"
    assert diag["inputs"][0] is True and diag["modes"]["1"] == "normal"
    assert await hass.config_entries.async_unload(first.entry_id)
    assert await hass.config_entries.async_unload(second.entry_id)
    assert not lines and modbus.closed
    await hass.config_entries.async_remove(first.entry_id)


async def test_line_is_shared_across_integrations(hass: HomeAssistant) -> None:
    data = {"transport": "serial", "serial_port": "/dev/ttyUSB0"}
    first = acquire_line(hass, "temperature_collector", data, lambda: None)
    second = acquire_line(hass, DOMAIN, {**data, "baudrate": 19200}, lambda: None)
    assert first is second and first.refs == 2
    release_line(hass, "temperature_collector", data)
    release_line(hass, DOMAIN, data)
    assert not hass.data[REGISTRY_KEY]
    release_line(hass, DOMAIN, data)  # unknown: no error
    assert line_key({"transport": "tcp", "host": "H", "port": 5}) == ("tcp", "h", 5)

    class Broken:
        def close(self) -> None:
            raise OSError("boom")

    line = ModbusLine(Broken())
    assert line.get_client() is not None
    line.discard()
    ModbusLine(lambda: None).discard()


async def test_bus_errors(modbus: FakeModbus) -> None:
    bus = ModbusBus.standalone({"transport": "rtu_tcp", "host": "h", "port": 4196})
    assert await bus.read_bits(1, 2, 8) == modbus.inputs
    for mode, error in (("raise", BusError), ("none", BusError), ("down", BusError),
                        ("refuse", BusResponseError), ("short", BusResponseError)):
        modbus.mode = mode
        with pytest.raises(error):
            await bus.read_bits(1, 1, 8)
    modbus.mode = "short"
    with pytest.raises(BusResponseError):
        await bus.read_registers(1, 0x8000, 1)
    bus.close()


async def test_bus_client_parameters() -> None:
    with patch.object(bus_module, "AsyncModbusSerialClient") as serial:
        bus_module._make_client({"transport": "serial", "serial_port": "/dev/ttyUSB0", "baudrate": 19200})
    assert serial.call_args.kwargs["baudrate"] == 19200 and serial.call_args.kwargs["retries"] == 0
    with patch.object(bus_module, "AsyncModbusTcpClient") as tcp:
        bus_module._make_client({"transport": "rtu_tcp", "host": "h", "port": 1})
    assert "framer" in tcp.call_args.kwargs


async def test_cancelled_request_discards_client(modbus: FakeModbus) -> None:
    started = asyncio.Event()

    async def hang(*args: object, **kwargs: object) -> None:
        started.set()
        await asyncio.Event().wait()

    modbus.read_coils = hang  # type: ignore[method-assign]
    bus = ModbusBus.standalone({"transport": "tcp", "host": "h", "port": 502})
    task = asyncio.create_task(bus.read_bits(1, 1, 8))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bus.line.client is None


def test_apply_timeout() -> None:
    from custom_components.waveshare_modbus_relay.modbus_line import apply_timeout

    class Params:
        timeout_connect = 1.0

    class Ctx:
        comm_params = Params()

    class Client:
        ctx = Ctx()

    client = Client()
    apply_timeout(client, 3.0)
    assert client.ctx.comm_params.timeout_connect == 3.0
    apply_timeout(object(), 3.0)  # clients without those attributes are left alone
