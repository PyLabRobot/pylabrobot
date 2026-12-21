from dataclasses import dataclass

from pylabrobot.legacy.storage.cytomat.constants import (
  ActionRegister,
  ActionType,
  C10SensorRegister,
  LoadStatusAtProcessor,
  LoadStatusFrontOfGate,
  OverviewRegister,
  SwapStationPosition,
)
from pylabrobot.legacy.storage.cytomat.utils import hex_to_binary


@dataclass(frozen=True)
class OverviewRegisterState:
  transfer_station_occupied: bool
  device_door_open: bool
  automatic_gate_open: bool
  handler_occupied: bool
  error_register_set: bool
  warning_register_set: bool
  ready_bit_set: bool
  busy_bit_set: bool

  @classmethod
  def from_resp(self, resp) -> "OverviewRegisterState":
    binary_value = hex_to_binary(resp)
    return OverviewRegisterState(
      **{member.name.lower(): binary_value[member.value] == "1" for member in OverviewRegister}
    )


@dataclass(frozen=True)
class ActionRegisterState:
  target: ActionType
  action: ActionRegister


@dataclass(frozen=True)
class SwapStationState:
  position: SwapStationPosition
  load_status_front_of_gate: LoadStatusFrontOfGate
  load_status_at_processor: LoadStatusAtProcessor


@dataclass(frozen=True)
class SensorStates:
  INIT_SENSOR_HEIGHT_MOTOR: bool
  INIT_SENSOR_CAROUSEL: bool
  SHOVEL_RETRACTED: bool
  SHOVEL_EXTENDED: bool
  SHOVEL_OCCUPIED: bool
  GATE_OPENED: bool
  GATE_CLOSED: bool
  TRANSFER_STATION_OCCUPIED: bool
  TRANSFER_STATION_POSITION_1: bool
  TRANSFER_STATION_POSITION_2: bool
  INNER_DOOR_OPENED: bool
  CAROUSEL_POSITION: bool
  HANDLER_POSITIONED_TOWARDS_STACKER: bool
  HANDLER_POSITIONED_TOWARDS_GATE: bool
  TRANSFER_STATION_SECOND_PLATE_OCCUPIED: bool


@dataclass(frozen=True)
class C10SensorStates:
  """Cytomat 10 sensor test register (50132654 rev. E, table 79)."""

  HEIGHT_INITIALIZED: bool
  FACING_STACKER: bool
  SHOVEL_RETRACTED: bool
  TURNTABLE_INITIALIZED: bool
  FACING_TRANSFER: bool
  SHOVEL_EXTENDED: bool
  TURNTABLE_POSITIONED: bool
  SHOVEL_OCCUPIED: bool
  STACKER_PLATE_DETECTED: bool
  GATE_OPENED: bool
  GATE_CLOSED: bool
  TRANSFER_POSITION_1: bool
  TRANSFER_POSITION_2: bool
  TRANSFER_1_PLATE_1: bool
  TRANSFER_1_PLATE_2: bool
  TRANSFER_2_PLATE_1: bool
  TRANSFER_2_PLATE_2: bool
  TRANSFER_1_INITIALIZED: bool
  TRANSFER_2_INITIALIZED: bool

  @classmethod
  def from_resp(cls, response: str) -> "C10SensorStates":
    """Decode the C10 bit positions from the hexadecimal sensor register."""
    value = int(response, 16)
    if not 0 <= value <= 0xFFFFFFFF:
      raise ValueError(f"Invalid C10 sensor register: {response!r}")
    return cls(**{member.name: bool(value & (1 << member.value)) for member in C10SensorRegister})
