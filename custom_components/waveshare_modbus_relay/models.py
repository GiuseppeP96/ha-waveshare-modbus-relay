"""Supported Waveshare boards and their register map.

All boards use the same protocol (Waveshare development protocol V3):
outputs are coils 0x0000.. (FC01 read, FC05 write), digital inputs are discrete
inputs 0x0000.. (FC02), the control mode of each output is a holding register
0x1000.. (FC03/FC06), the firmware version is the holding register 0x8000, and
a timed pulse is an FC05 write of the duration (in 100 ms) to 0x0200..
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

FIRMWARE_REGISTER = 0x8000
MODE_REGISTER = 0x1000
PULSE_COIL = 0x0200

# Pulse duration accepted by the board: 1..0x7FFF steps of 100 ms.
PULSE_STEP_S = 0.1
PULSE_MAX_S = 0x7FFF * PULSE_STEP_S


class ControlMode(IntEnum):
    """How an output follows its input (only on boards with inputs)."""

    NORMAL = 0  # controlled by commands only
    LINKAGE = 1  # follows the input; commands are ignored
    TOGGLE = 2  # each input pulse toggles the output; commands work
    EDGE = 3  # each input level change toggles the output; commands work


MODE_OPTIONS = {mode.name.lower(): mode for mode in ControlMode}


@dataclass(frozen=True)
class BoardModel:
    key: str
    name: str
    outputs: int
    inputs: int
    # "relay" or "output": only changes the entity names.
    output_kind: str

    @property
    def has_modes(self) -> bool:
        """Control modes exist only when there are inputs to follow."""
        return self.inputs > 0


MODELS: dict[str, BoardModel] = {
    model.key: model
    for model in (
        BoardModel("relay_d", "Modbus RTU Relay (D)", outputs=8, inputs=8, output_kind="relay"),
        BoardModel("relay", "Modbus RTU Relay", outputs=8, inputs=0, output_kind="relay"),
        BoardModel("io_8ch", "Modbus RTU IO 8CH", outputs=8, inputs=8, output_kind="output"),
    )
}


def model_label(model: BoardModel) -> str:
    outputs = f"{model.outputs} {'relays' if model.output_kind == 'relay' else 'DO'}"
    inputs = f" + {model.inputs} DI" if model.inputs else ""
    return f"{model.name} ({outputs}{inputs})"


def firmware_version(raw: int) -> str:
    """0x0064 = 100 -> "1.00"."""
    return f"{raw // 100}.{raw % 100:02d}"


def pulse_steps(seconds: float) -> int:
    steps = round(seconds / PULSE_STEP_S)
    if not 1 <= steps <= 0x7FFF:
        raise ValueError("Pulse duration out of range")
    return steps
