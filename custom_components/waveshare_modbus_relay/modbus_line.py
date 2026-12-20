"""One physical Modbus line shared by every config entry that uses it.

Modbus RTU has a single master and one request in flight. Config entries that
point to the same serial port, or the same TCP converter, must therefore share
one client and take turns, even when they belong to different integrations
(for example temperature collectors and relay boards on the same RS485 line).
A line holds the client, the lock that serializes single requests and the end
time of the last request (for the idle gap).

Every integration ships its own copy of this module; the lines live in
hass.data under one key, so they are found by all copies. The first entry that
opens a line decides its client (and so its serial parameters).

SYNCED COPY: edit it in ha-shared/ and run ha-shared/sync.sh; do not edit the
copies inside the integrations.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import logging
from typing import Any

_LOGGER = logging.getLogger(__name__)

REGISTRY_KEY = "shared_modbus_lines"


def line_key(data: Mapping[str, Any]) -> tuple[str, str, int]:
    """Identity of the physical line described by a config entry."""
    if data["transport"] == "serial":
        return ("serial", str(data["serial_port"]), 0)
    return (str(data["transport"]), str(data["host"]).lower(), int(data["port"]))


class ModbusLine:
    """Client plus the lock that serializes requests on it."""

    def __init__(self, client: Any) -> None:
        self._factory: Callable[[], Any] | None = client if callable(client) else None
        self.client: Any = None if self._factory else client
        self.lock = asyncio.Lock()
        self.last_end: float | None = None
        self.refs = 0

    def get_client(self) -> Any:
        if self.client is None:
            assert self._factory is not None
            self.client = self._factory()
        return self.client

    def discard(self) -> None:
        """Close the client; the next request builds a fresh one."""
        client = self.client
        if client is None:
            return
        if self._factory is not None:
            self.client = None
        try:
            client.close()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Error closing Modbus client", exc_info=True)


def apply_timeout(client: Any, timeout: float) -> None:
    """Use `timeout` seconds for the next request on a shared client.

    The client is created by the first entry that opens the line, with that
    integration's timeout. pymodbus reads the timeout at every request, so an
    integration needing a different one sets it right before its request, while
    holding the line lock. Clients without these attributes (tests) are left alone.
    """
    params = getattr(getattr(client, "ctx", None), "comm_params", None)
    if params is not None and hasattr(params, "timeout_connect"):
        params.timeout_connect = timeout


def acquire_line(
    hass: Any, owner: str, data: Mapping[str, Any], factory: Callable[[], Any]
) -> ModbusLine:
    """Return the line for this connection, creating it on first use.

    `owner` (the integration domain) is only used for logging: a line is shared
    by every integration that connects to the same port or converter.
    """
    lines: dict[tuple[str, str, int], ModbusLine] = hass.data.setdefault(REGISTRY_KEY, {})
    key = line_key(data)
    if key not in lines:
        _LOGGER.debug("%s opens Modbus line %s", owner, key)
        lines[key] = ModbusLine(factory)
    line = lines[key]
    line.refs += 1
    return line


def release_line(hass: Any, owner: str, data: Mapping[str, Any]) -> None:
    """Drop one reference; the last one, from any integration, closes the client."""
    lines: dict[tuple[str, str, int], ModbusLine] = hass.data.get(REGISTRY_KEY, {})
    key = line_key(data)
    line = lines.get(key)
    if line is None:
        return
    line.refs -= 1
    if line.refs <= 0:
        line.discard()
        del lines[key]
