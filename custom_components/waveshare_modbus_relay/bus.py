"""Board access on a Modbus line shared with every other device on the same port."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
import struct
from typing import Any

from pymodbus.client import AsyncModbusSerialClient, AsyncModbusTcpClient
from pymodbus.framer import FramerType
from pymodbus.pdu.bit_message import WriteSingleCoilRequest

from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant

from .const import (
    CONF_BAUDRATE,
    CONF_SERIAL_PORT,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_RTU_TCP,
    TRANSPORT_SERIAL,
)
from .modbus_line import ModbusLine, acquire_line, release_line

_LOGGER = logging.getLogger(__name__)

# Idle time between two requests on the line.
_MIN_GAP = 0.02


class BusError(Exception):
    """Communication failure: no connection or no answer."""


class BusResponseError(BusError):
    """The board answered with a Modbus exception (wrong address or model)."""


class RawCoilWriteRequest(WriteSingleCoilRequest):
    """FC05 with an arbitrary 16-bit value instead of 0xFF00/0x0000.

    Waveshare boards use it for timed pulses: the value is the duration in 100 ms.
    """

    def __init__(self, address: int, value: int, dev_id: int) -> None:
        super().__init__(address=address, bits=[bool(value)], dev_id=dev_id)
        self.raw_value = value

    def encode(self) -> bytes:
        self.verifyAddress()
        return struct.pack(">HH", self.address, self.raw_value)


def _make_client(data: Mapping[str, Any]) -> AsyncModbusSerialClient | AsyncModbusTcpClient:
    """Retries are disabled: a write is never repeated without the user knowing."""
    if data[CONF_TRANSPORT] == TRANSPORT_SERIAL:
        return AsyncModbusSerialClient(
            port=data[CONF_SERIAL_PORT], baudrate=data[CONF_BAUDRATE],
            bytesize=8, parity="N", stopbits=1, timeout=1, retries=0,
        )
    kwargs: dict[str, Any] = {
        "host": data[CONF_HOST], "port": data[CONF_PORT], "timeout": 1, "retries": 0,
    }
    if data[CONF_TRANSPORT] == TRANSPORT_RTU_TCP:
        kwargs["framer"] = FramerType.RTU
    return AsyncModbusTcpClient(**kwargs)


class ModbusBus:
    """Requests to one board; the shared line serializes them with other devices."""

    def __init__(self, line: ModbusLine) -> None:
        self.line = line

    @classmethod
    def standalone(cls, data: Mapping[str, Any]) -> ModbusBus:
        """A bus that is not shared, for the connection test of the config flow."""
        return cls(ModbusLine(lambda: _make_client(data)))

    async def _call(self, method: str, slave: int, *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        line = self.line
        async with line.lock:
            try:
                if line.last_end is not None:
                    delay = _MIN_GAP - (loop.time() - line.last_end)
                    if delay > 0:
                        await asyncio.sleep(delay)
                client = line.get_client()
                if not client.connected and not await client.connect():
                    raise BusError("Could not connect")
                if method == "execute":
                    response = await client.execute(False, *args)
                else:
                    response = await getattr(client, method)(*args, device_id=slave, **kwargs)
                if response is None:
                    raise BusError("no response")
            except asyncio.CancelledError:
                line.discard()
                raise
            except Exception as err:
                line.discard()
                raise BusError(f"{method}: {err}") from err
            finally:
                line.last_end = loop.time()
        if response.isError():
            raise BusResponseError(f"{method}: {response}")
        return response

    async def read_bits(self, slave: int, function: int, count: int) -> list[bool]:
        """Read `count` coils (FC01) or discrete inputs (FC02) from address 0."""
        method = "read_coils" if function == 1 else "read_discrete_inputs"
        response = await self._call(method, slave, 0, count=count)
        bits = list(response.bits)
        if len(bits) < count:
            raise BusResponseError(f"{method}: short response")
        return [bool(bit) for bit in bits[:count]]

    async def read_registers(self, slave: int, address: int, count: int) -> list[int]:
        response = await self._call("read_holding_registers", slave, address, count=count)
        registers: list[int] = list(response.registers)
        if len(registers) < count:
            raise BusResponseError("read_holding_registers: short response")
        return registers[:count]

    async def write_coil(self, slave: int, address: int, value: bool) -> None:
        await self._call("write_coil", slave, address, value)

    async def write_register(self, slave: int, address: int, value: int) -> None:
        await self._call("write_register", slave, address, value)

    async def write_raw_coil(self, slave: int, address: int, value: int) -> None:
        await self._call("execute", slave, RawCoilWriteRequest(address, value, slave))

    def close(self) -> None:
        self.line.discard()


def acquire_bus(hass: HomeAssistant, data: Mapping[str, Any]) -> ModbusBus:
    return ModbusBus(acquire_line(hass, DOMAIN, data, lambda: _make_client(data)))


def release_bus(hass: HomeAssistant, data: Mapping[str, Any]) -> None:
    release_line(hass, DOMAIN, data)
