"""Fixtures: a fake Modbus client and a fake MQTT broker, against a real Home Assistant core."""
from __future__ import annotations

import asyncio
from collections.abc import Generator
import pathlib
import sys
from typing import Any
from unittest.mock import patch

import aiomqtt
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from custom_components.waveshare_modbus_relay import cloud_mqtt  # noqa: E402
from custom_components.waveshare_modbus_relay.const import DOMAIN  # noqa: E402

pytest_plugins = "pytest_homeassistant_custom_component"

TCP = {"host": "192.0.2.1", "port": 502}
DATA = {"name": "Board", "model": "relay_d", "slave": 3, "transport": "tcp", **TCP}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: Any) -> Generator[None]:
    yield


class Response:
    def __init__(self, *, bits: list[bool] | None = None, registers: list[int] | None = None,
                 error: bool = False) -> None:
        self.bits = bits or []
        self.registers = registers or []
        self._error = error

    def isError(self) -> bool:
        return self._error


class FakeModbus:
    """Behaves like a Waveshare board; `mode` selects a failure."""

    def __init__(self) -> None:
        self.coils = [False] * 8
        self.inputs = [True, False, False, False, False, False, False, True]
        self.holding: dict[int, int] = {0x8000: 100, **{0x1000 + i: 0 for i in range(8)}}
        self.mode = "ok"  # ok | refuse | down | raise | none | short
        self.refuse_settings = False
        self.ignore_writes = False
        # Reads that still return the old coil state after a write (slow relay).
        self.lag_reads = 0
        self._pending: tuple[int, bool, int] | None = None
        self.pulses: list[tuple[int, int]] = []
        self._connected = False
        self.calls: list[tuple[str, int, int]] = []
        self.closed = 0

    @property
    def connected(self) -> bool:
        return self._connected and self.mode != "down"

    async def connect(self) -> bool:
        if self.mode == "down":
            return False
        self._connected = True
        return True

    def close(self) -> None:
        self._connected = False
        self.closed += 1

    def _fail(self) -> Response | None:
        if self.mode == "raise":
            raise OSError("line broken")
        if self.mode == "none":
            return None
        if self.mode == "refuse":
            return Response(error=True)
        return Response()

    async def read_coils(self, address: int, *, count: int, device_id: int) -> Response | None:
        self.calls.append(("coils", address, count))
        if self._pending is not None:
            coil, value, left = self._pending
            if left <= 0:
                self.coils[coil] = value
                self._pending = None
            else:
                self._pending = (coil, value, left - 1)
        if self.mode != "ok":
            return self._fail() if self.mode != "short" else Response(bits=self.coils[: count - 1])
        return Response(bits=list(self.coils[:count]))

    async def read_discrete_inputs(self, address: int, *, count: int, device_id: int) -> Response | None:
        self.calls.append(("inputs", address, count))
        if self.mode != "ok":
            return self._fail() if self.mode != "short" else Response(bits=self.inputs[: count - 1])
        return Response(bits=list(self.inputs[:count]))

    async def read_holding_registers(self, address: int, *, count: int, device_id: int) -> Response | None:
        self.calls.append(("holding", address, count))
        if self.refuse_settings:
            return Response(error=True)
        if self.mode == "short":
            return Response(registers=[])
        if self.mode != "ok":
            return self._fail()
        return Response(registers=[self.holding.get(address + i, 0) for i in range(count)])

    async def write_coil(self, address: int, value: bool, *, device_id: int) -> Response | None:
        self.calls.append(("write_coil", address, int(value)))
        if self.mode != "ok":
            return self._fail()
        linked = self.holding.get(0x1000 + address) == 1
        if not self.ignore_writes and not linked:
            if self.lag_reads:
                self._pending = (address, value, self.lag_reads)
            else:
                self.coils[address] = value
        return Response(bits=[value])

    async def write_register(self, address: int, value: int, *, device_id: int) -> Response | None:
        self.calls.append(("write_register", address, value))
        if self.mode != "ok" or self.refuse_settings:
            return self._fail() if self.mode != "ok" else Response(error=True)
        if not self.ignore_writes:
            self.holding[address] = value
        return Response(registers=[value])

    async def execute(self, no_response_expected: bool, request: Any) -> Response | None:
        frame = request.encode()
        address, value = int.from_bytes(frame[:2]), int.from_bytes(frame[2:4])
        self.calls.append(("raw_coil", address, value))
        if self.mode != "ok":
            return self._fail()
        self.pulses.append((address, value))
        self.coils[address - 0x0200] = True
        return Response(bits=[True])


@pytest.fixture
def modbus() -> Generator[FakeModbus]:
    fake = FakeModbus()
    with (
        patch("custom_components.waveshare_modbus_relay.coordinator.CONFIRM_DELAYS", (0, 0, 0, 0, 0)),
        patch("custom_components.waveshare_modbus_relay.bus.AsyncModbusTcpClient", return_value=fake),
        patch("custom_components.waveshare_modbus_relay.bus.AsyncModbusSerialClient", return_value=fake),
    ):
        yield fake


class FakeTopic:
    def __init__(self, value: str) -> None:
        self.value = value


class FakeMessage:
    def __init__(self, topic: str, payload: Any, retain: bool) -> None:
        self.topic = FakeTopic(topic)
        self.payload = payload
        self.retain = retain


class Broker:
    """Shared state of the fake broker."""

    def __init__(self) -> None:
        self.retained: dict[str, Any] = {}
        self.published: list[tuple[str, Any, bool]] = []
        self.subscriptions: list[str] = []
        self.clients: list[FakeMqttClient] = []
        self.refuse = False
        self.down = False
        self.fail_publishes = 0  # acknowledgements that do not arrive in time

    @property
    def last(self) -> FakeMqttClient:
        return self.clients[-1]

    def config(self, topic_part: str) -> list[str]:
        return [t for t in self.retained if t.endswith("/config") and topic_part in t]

    async def send(self, topic: str, payload: Any, retain: bool = False) -> None:
        await self.last.incoming.put(FakeMessage(topic, payload, retain))


class FakeMqttClient:
    broker: Broker

    def __init__(self, hostname: str, port: int, **kwargs: Any) -> None:
        self.hostname, self.port, self.kwargs = hostname, port, kwargs
        self.incoming: asyncio.Queue[FakeMessage | None] = asyncio.Queue()
        self.open = False
        self.broker.clients.append(self)

    async def __aenter__(self) -> FakeMqttClient:
        if self.broker.refuse:
            raise aiomqtt.MqttCodeError(5, "not authorized")
        if self.broker.down:
            raise aiomqtt.MqttError("connection refused")
        self.open = True
        return self

    async def __aexit__(self, *args: Any) -> None:
        self.open = False

    async def publish(self, topic: str, payload: Any = None, qos: int = 0, retain: bool = False,
                      timeout: float | None = None) -> None:
        if not self.open:
            raise aiomqtt.MqttError("not connected")
        if self.broker.fail_publishes:
            self.broker.fail_publishes -= 1
            raise aiomqtt.MqttError("Operation timed out")
        self.broker.published.append((topic, payload, retain))
        if retain:
            if payload in (b"", ""):
                self.broker.retained.pop(topic, None)
            else:
                self.broker.retained[topic] = payload

    async def subscribe(self, topic: str, qos: int = 0) -> None:
        self.broker.subscriptions.append(topic)

    def drop(self) -> None:
        """Simulate a lost connection."""
        self.incoming.put_nowait(None)

    @property
    def messages(self) -> FakeMqttClient:
        return self

    def __aiter__(self) -> FakeMqttClient:
        return self

    async def __anext__(self) -> FakeMessage:
        message = await self.incoming.get()
        if message is None:
            raise aiomqtt.MqttError("connection lost")
        return message


@pytest.fixture
def broker() -> Generator[Broker]:
    state = Broker()
    client = type("BoundFakeMqttClient", (FakeMqttClient,), {"broker": state})
    with (
        patch.object(cloud_mqtt.aiomqtt, "Client", client),
        patch.object(cloud_mqtt, "RECONNECT_DELAY", (0.01, 0.02)),
    ):
        yield state


MQTT_OPTIONS = {"mqtt_enabled": True, "mqtt_host": "broker.example"}


def make_entry(hass: Any, options: dict[str, Any] | None = None, **data: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, title=data.get("name", "Board"), unique_id=f"tcp:192.0.2.1:502:{data.get('slave', 3)}",
        data={**DATA, **data}, options=options or {},
    )
    entry.add_to_hass(hass)
    return entry


async def settle(hass: Any) -> None:
    """Let the MQTT background tasks run."""
    for _ in range(5):
        await asyncio.sleep(0)
        await hass.async_block_till_done()
