"""Coordinator: outputs and inputs every cycle, control modes and firmware now and then."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .bus import BusError, BusResponseError, ModbusBus
from .const import (
    CONF_MODEL,
    CONF_SLAVE,
    DEFAULT_INTERVAL,
    DOMAIN,
    FAILURES_BEFORE_ISSUE,
    ISSUE_NOT_RESPONDING,
    ISSUE_REFUSED,
    OPT_INTERVAL,
    SETTINGS_REFRESH_EVERY,
)
from .models import (
    FIRMWARE_REGISTER,
    MODE_REGISTER,
    MODELS,
    PULSE_COIL,
    ControlMode,
    firmware_version,
    pulse_steps,
)

_LOGGER = logging.getLogger(__name__)

# Seconds to wait before each read-back of a command (about 1 s in total).
CONFIRM_DELAYS = (0.05, 0.1, 0.2, 0.3, 0.4)

type BoardConfigEntry = ConfigEntry[BoardCoordinator]


@dataclass
class BoardState:
    outputs: list[bool]
    inputs: list[bool] = field(default_factory=list)


class BoardCoordinator(DataUpdateCoordinator[BoardState]):
    config_entry: BoardConfigEntry

    def __init__(self, hass: HomeAssistant, entry: BoardConfigEntry, bus: ModbusBus) -> None:
        super().__init__(
            hass, _LOGGER, name=entry.title, config_entry=entry,
            update_interval=timedelta(seconds=entry.options.get(OPT_INTERVAL, DEFAULT_INTERVAL)),
        )
        self.bus = bus
        self.model = MODELS[entry.data[CONF_MODEL]]
        self.slave = int(entry.data[CONF_SLAVE])
        self.failures = 0
        # Output (1-based) -> control mode; empty when not readable or not supported.
        self.modes: dict[int, ControlMode] = {}
        self.firmware: str | None = None
        self._cycle = 0

    # --- repair issues -------------------------------------------------------------

    def _issue_id(self, kind: str) -> str:
        return f"{kind}_{self.config_entry.entry_id}"

    def _set_issue(self, kind: str | None) -> None:
        for other in (ISSUE_NOT_RESPONDING, ISSUE_REFUSED):
            if other != kind:
                ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(other))
        if kind is not None:
            ir.async_create_issue(
                self.hass, DOMAIN, self._issue_id(kind),
                is_fixable=False, severity=ir.IssueSeverity.WARNING,
                translation_key=kind,
                translation_placeholders={
                    "name": self.config_entry.title,
                    "model": self.model.name,
                    "slave": str(self.slave),
                },
            )

    # --- reading -------------------------------------------------------------------

    async def async_read_state(self) -> BoardState:
        outputs = await self.bus.read_bits(self.slave, 1, self.model.outputs)
        inputs = (
            await self.bus.read_bits(self.slave, 2, self.model.inputs) if self.model.inputs else []
        )
        return BoardState(outputs, inputs)

    async def _async_update_data(self) -> BoardState:
        try:
            state = await self.async_read_state()
        except BusError as err:
            self.failures += 1
            if self.failures >= FAILURES_BEFORE_ISSUE:
                refused = isinstance(err, BusResponseError)
                self._set_issue(ISSUE_REFUSED if refused else ISSUE_NOT_RESPONDING)
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="read_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        if self.failures:
            self.failures = 0
            self._set_issue(None)
        if self._cycle % SETTINGS_REFRESH_EVERY == 0:
            await self._async_read_settings()
        self._cycle += 1
        return state

    async def _async_read_settings(self) -> None:
        """Firmware and control modes; a failure only leaves them unknown."""
        try:
            self.firmware = firmware_version(
                (await self.bus.read_registers(self.slave, FIRMWARE_REGISTER, 1))[0]
            )
        except BusError as err:
            _LOGGER.debug("%s: firmware version not readable: %s", self.config_entry.title, err)
        if not self.model.has_modes:
            return
        try:
            raw = await self.bus.read_registers(self.slave, MODE_REGISTER, self.model.outputs)
            self.modes = {
                channel: ControlMode(value)
                for channel, value in enumerate(raw, start=1)
                if value in ControlMode._value2member_map_
            }
        except BusError as err:
            _LOGGER.debug("%s: control modes not readable: %s", self.config_entry.title, err)
            self.modes = {}

    # --- commands ------------------------------------------------------------------

    def _error(self, key: str, channel: int, err: Exception | None = None) -> HomeAssistantError:
        placeholders = {"channel": str(channel), "error": str(err) if err else ""}
        return HomeAssistantError(
            translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders,
        )

    def _check_commandable(self, channel: int) -> None:
        if self.modes.get(channel) is ControlMode.LINKAGE:
            raise self._error("output_linked", channel)

    async def _async_confirm_output(self, channel: int, expected: bool | None) -> None:
        """Read the outputs back and publish them; check the channel if `expected` is set.

        The board acknowledges the write at once but reports the new coil state
        only after the relay has switched, so the read-back is retried a few times.
        """
        for delay in CONFIRM_DELAYS:
            await asyncio.sleep(delay)
            try:
                state = await self.async_read_state()
            except BusError as err:
                raise self._error("write_failed", channel, err) from err
            if expected is None or state.outputs[channel - 1] is expected:
                break
        self.async_set_updated_data(state)
        if expected is not None and state.outputs[channel - 1] is not expected:
            raise self._error("not_confirmed", channel)

    async def async_set_output(self, channel: int, on: bool) -> None:
        self._check_commandable(channel)
        try:
            await self.bus.write_coil(self.slave, channel - 1, on)
        except BusError as err:
            raise self._error("write_failed", channel, err) from err
        await self._async_confirm_output(channel, on)

    async def async_pulse(self, channel: int, seconds: float) -> None:
        """Switch the output on for `seconds`; the board switches it off by itself."""
        self._check_commandable(channel)
        try:
            steps = pulse_steps(seconds)
        except ValueError as err:
            raise self._error("pulse_out_of_range", channel) from err
        try:
            await self.bus.write_raw_coil(self.slave, PULSE_COIL + channel - 1, steps)
        except BusError as err:
            raise self._error("write_failed", channel, err) from err
        await self._async_confirm_output(channel, None)

    async def async_set_mode(self, channel: int, mode: ControlMode) -> None:
        try:
            await self.bus.write_register(self.slave, MODE_REGISTER + channel - 1, int(mode))
            readback = await self.bus.read_registers(self.slave, MODE_REGISTER + channel - 1, 1)
        except BusError as err:
            raise self._error("write_failed", channel, err) from err
        if readback[0] != mode:
            raise self._error("not_confirmed", channel)
        self.modes[channel] = mode
        self.async_update_listeners()
